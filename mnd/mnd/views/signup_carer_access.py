import logging
import smtplib
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods
from rdrf.models.workflow_models import (
    SignupAuditEvent,
    SignupReviewDraft,
    SignupWorkflow,
)
from rdrf.services.signup import (
    can_access_draft,
    create_signup,
    normalize_email,
    request_resume,
)
from registry.groups import GROUPS
from registry.groups.models import WorkingGroup
from registry.patients.models import Patient

from mnd.models import CarerRegistration, PrimaryCarer, PrimaryCarerRelationship

logger = logging.getLogger(__name__)
ACCESS_SCHEMA = "mnd.carer_access.v1"


@transaction.atomic
def _access_draft(patient_signup_id, actor):
    link = SignupReviewDraft.objects.select_related("source").get(
        draft_id=patient_signup_id
    )
    source = SignupWorkflow.objects.select_for_update().get(pk=link.source_id)
    patient_signup = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=patient_signup_id)
    )
    if (
        not actor.is_authenticated
        or not actor.is_active
        or actor.is_locked
        or (
            actor.require_2_fact_auth
            and not getattr(actor, "is_verified", lambda: False)()
        )
        or source.patient_user_id != actor.pk
        or patient_signup.initiating_user_id != actor.pk
        or patient_signup.patient_user_id != actor.pk
        or patient_signup.signup_state != SignupWorkflow.SIGNUP_COMPLETE
        or patient_signup.finalisation_state
        != SignupWorkflow.FINALISATION_COMPLETE
        or source.patient_review_state != SignupWorkflow.REVIEW_APPROVED
        or source.accepted_revision != source.revision
        or source.revision != link.source_revision
        or source.carer_access_state != SignupWorkflow.ACCESS_PENDING
    ):
        raise PermissionDenied
    existing = (
        SignupReviewDraft.objects.filter(source=patient_signup)
        .select_related("draft")
        .first()
    )
    if existing:
        if (
            existing.source_revision != patient_signup.revision
            or existing.draft.payload_schema != ACCESS_SCHEMA
            or normalize_email(existing.draft.contact_email)
            != source.contact_email
        ):
            raise ValidationError(
                "The carer invitation conflicts with this registration."
            )
        return existing.draft
    draft = create_signup(
        patient_signup.registry,
        SignupWorkflow.ROLE_CARER,
        source.contact_email,
        source.contact_surname,
        ACCESS_SCHEMA,
        payload={},
    )
    SignupReviewDraft.objects.create(
        source=patient_signup,
        draft=draft,
        source_revision=patient_signup.revision,
    )
    SignupAuditEvent.objects.create(
        signup=source,
        actor=actor,
        action="carer_access_invited",
        metadata={"revision": source.revision, "invitation": str(draft.pk)},
    )
    return draft


def send_access_invitation(request, patient_signup):
    draft = _access_draft(patient_signup.pk, request.user)
    try:
        return request_resume(
            draft.registry,
            draft.initiating_role,
            draft.contact_email,
            draft.contact_surname,
            request.META.get("REMOTE_ADDR", ""),
            signup_id=draft.pk,
            email_purpose="carer_access_invitation",
        )
    except (smtplib.SMTPException, OSError) as exc:
        logger.error("Could not send carer invitation (%s)", type(exc).__name__)
        return False


@never_cache
@csrf_protect
@require_http_methods(["GET", "POST"])
def resend(request, signup_id):
    if not settings.SIGNUP_ACCESS_GATE_ENABLED:
        raise Http404
    signup = get_object_or_404(SignupWorkflow, pk=signup_id)
    if request.method == "GET":
        link = get_object_or_404(SignupReviewDraft, draft=signup)
        if (
            not request.user.is_authenticated
            or not request.user.is_active
            or request.user.is_locked
            or (
                request.user.require_2_fact_auth
                and not getattr(request.user, "is_verified", lambda: False)()
            )
            or signup.patient_user_id != request.user.pk
            or signup.initiating_user_id != request.user.pk
            or signup.signup_state != SignupWorkflow.SIGNUP_COMPLETE
            or signup.finalisation_state != SignupWorkflow.FINALISATION_COMPLETE
            or link.source.carer_access_state != SignupWorkflow.ACCESS_PENDING
        ):
            raise PermissionDenied
        return render(
            request,
            "signup/review_complete.html",
            {"signup": signup, "carer_requested": True, "sent": False},
            status=503,
        )
    try:
        sent = send_access_invitation(request, signup)
    except ValidationError:
        logger.warning("Carer access invitation was unavailable")
        sent = False
    return render(
        request,
        "signup/review_complete.html",
        {
            "signup": signup,
            "carer_requested": True,
            "sent": sent,
        },
        status=200 if sent else 503,
    )


@transaction.atomic
def _accept(draft_id, expected_revision, user, session_key):
    access_link = SignupReviewDraft.objects.get(draft_id=draft_id)
    proposal_link = SignupReviewDraft.objects.get(
        draft_id=access_link.source_id
    )
    source = SignupWorkflow.objects.select_for_update().get(
        pk=proposal_link.source_id
    )
    patient_signup = SignupWorkflow.objects.select_for_update().get(
        pk=access_link.source_id
    )
    draft = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=draft_id)
    )
    if (
        not user.is_authenticated
        or not user.is_active
        or user.is_locked
        or (
            user.require_2_fact_auth
            and not getattr(user, "is_verified", lambda: False)()
        )
        or not can_access_draft(draft, session_key, user)
        or draft.initiating_user_id != user.pk
        or draft.email_state != SignupWorkflow.EMAIL_VERIFIED
        or draft.signup_state != SignupWorkflow.SIGNUP_DRAFT
        or draft.payload_schema != ACCESS_SCHEMA
        or draft.revision != expected_revision
        or draft.contact_email != source.contact_email
        or patient_signup.signup_state != SignupWorkflow.SIGNUP_COMPLETE
        or patient_signup.finalisation_state
        != SignupWorkflow.FINALISATION_COMPLETE
        or patient_signup.revision != access_link.source_revision
        or patient_signup.patient_user_id != source.patient_user_id
        or source.patient_review_state != SignupWorkflow.REVIEW_APPROVED
        or source.accepted_revision != source.revision
        or source.revision != proposal_link.source_revision
        or source.carer_access_state != SignupWorkflow.ACCESS_PENDING
    ):
        raise PermissionDenied
    patient = Patient.objects.select_for_update().get(
        user_id=source.patient_user_id
    )
    if (
        patient.carer_id
        or PrimaryCarerRelationship.objects.filter(patient=patient).exists()
    ):
        raise ValidationError(
            "This participant already has a carer relationship."
        )
    if draft.restrict_initiator_access:
        if (
            user.is_staff
            or user.is_superuser
            or user.registry.exists()
            or user.groups.exists()
        ):
            raise ValidationError("This account requires support.")
        contact = source.payload["contact"]
        user.first_name = contact["given_name"]
        user.last_name = contact["surname"]
        user.save(update_fields=["first_name", "last_name"])
        user.registry.add(draft.registry)
        user.groups.add(Group.objects.get(name__iexact=GROUPS.CARER))
        user.working_groups.add(
            WorkingGroup.objects.get_unallocated(draft.registry)
        )
    elif (
        not user.is_carer
        or not user.registry.filter(pk=draft.registry_id).exists()
    ):
        raise ValidationError("This account requires support.")
    contact = source.payload["contact"]
    carer = PrimaryCarer.objects.create(
        first_name=contact["given_name"],
        last_name=contact["surname"],
        email=source.contact_email,
        mobile_phone=contact["phone"],
    )
    PrimaryCarerRelationship.objects.create(carer=carer, patient=patient)
    CarerRegistration.objects.create(
        carer=carer,
        patient=patient,
        carer_email=source.contact_email,
        token=uuid.uuid4(),
        status=CarerRegistration.REGISTERED,
        expires_on=timezone.now() + timedelta(days=30),
        registration_ts=timezone.now(),
    )
    patient.carer = user
    patient.save(update_fields=["carer"])
    source.carer_access_state = SignupWorkflow.ACCESS_APPROVED
    source.save(update_fields=["carer_access_state", "updated_at"])
    draft.signup_state = SignupWorkflow.SIGNUP_COMPLETE
    draft.finalisation_state = SignupWorkflow.FINALISATION_COMPLETE
    draft.save(
        update_fields=["signup_state", "finalisation_state", "updated_at"]
    )
    SignupAuditEvent.objects.create(
        signup=source,
        actor=user,
        action="carer_access_activated",
        metadata={"revision": source.revision},
    )
    SignupAuditEvent.objects.create(
        signup=draft,
        actor=user,
        action="access_invitation_completed",
    )


def accept(request, draft):
    if not request.user.is_authenticated:
        raise PermissionDenied
    if (
        not request.user.is_active
        or request.user.is_locked
        or (
            request.user.require_2_fact_auth
            and not getattr(request.user, "is_verified", lambda: False)()
        )
        or not can_access_draft(
            draft, request.session.session_key, request.user
        )
    ):
        raise PermissionDenied
    if request.method == "POST":
        try:
            revision = int(request.POST.get("revision", ""))
            _accept(
                draft.pk, revision, request.user, request.session.session_key
            )
        except (ValueError, IntegrityError, ValidationError, PermissionDenied):
            logger.warning("Carer access activation was unavailable")
            return HttpResponse(
                _("Access could not be activated. Contact support."), status=409
            )
        from django.shortcuts import redirect

        return redirect("login_router")
    access_link = get_object_or_404(
        SignupReviewDraft.objects.select_related("source"), draft=draft
    )
    patient_signup = access_link.source
    proposal_link = get_object_or_404(
        SignupReviewDraft.objects.select_related("source"), draft=patient_signup
    )
    source = proposal_link.source
    if (
        draft.initiating_user_id != request.user.pk
        or draft.email_state != SignupWorkflow.EMAIL_VERIFIED
        or draft.contact_email != source.contact_email
        or patient_signup.signup_state != SignupWorkflow.SIGNUP_COMPLETE
        or patient_signup.finalisation_state
        != SignupWorkflow.FINALISATION_COMPLETE
        or patient_signup.revision != access_link.source_revision
        or patient_signup.patient_user_id != source.patient_user_id
        or source.patient_review_state != SignupWorkflow.REVIEW_APPROVED
        or source.accepted_revision != source.revision
        or source.revision != proposal_link.source_revision
        or source.carer_access_state != SignupWorkflow.ACCESS_PENDING
    ):
        return HttpResponse(_("This invitation is unavailable."), status=409)
    return render(
        request,
        "signup/carer_access_accept.html",
        {
            "signup": draft,
            "participant": patient_signup.payload["contact"],
        },
    )
