import logging

from django.contrib.auth import authenticate, get_user_model, login
from django.contrib.auth.forms import SetPasswordForm
from django.core.exceptions import (
    ObjectDoesNotExist,
    PermissionDenied,
    ValidationError,
)
from django.db import DatabaseError, IntegrityError, transaction
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.translation import gettext_lazy as _
from rdrf.models.workflow_models import (
    SignupAuditEvent,
    SignupReviewDraft,
    SignupWorkflow,
)
from rdrf.services.signup import (
    can_access_draft,
    can_review_draft,
    create_review_patient_account,
    normalize_email,
    review_signup,
    transition_signup,
    update_review_replacement_contact,
    update_signup_payload,
)
from two_factor.utils import default_device

from mnd.forms.signup import PatientDetailsForm

logger = logging.getLogger(__name__)


def _link_for_draft(draft):
    return (
        SignupReviewDraft.objects.select_related("source", "source__registry")
        .filter(draft=draft)
        .first()
    )


def _authorize(request, draft, source):
    if not can_review_draft(
        source, draft, request.user, request.session.session_key
    ):
        raise PermissionDenied


def _revisions(request):
    try:
        return int(request.POST.get("revision", "")), int(
            request.POST.get("source_revision", "")
        )
    except ValueError as exc:
        raise ValidationError(_("Invalid registration revision.")) from exc


def review(request, draft, link):
    from mnd.views.carer_signup import _validate_payload
    from mnd.views.signup import _review_groups

    source = link.source
    _authorize(request, draft, source)
    if (
        source.patient_review_state != SignupWorkflow.REVIEW_PENDING
        or source.revision != link.source_revision
    ):
        return HttpResponse(
            _("This review is no longer available."), status=409
        )
    try:
        _validate_payload(source, require_complete=True)
        if request.method == "POST":
            revision, source_revision = _revisions(request)
            decision = request.POST.get("decision")
            with transaction.atomic():
                reviewed = review_signup(
                    source, source_revision, decision, request.user,
                    draft=draft, session_key=request.session.session_key,
                )
                if reviewed.revision != link.source_revision:
                    raise ValidationError(_("The proposal has changed."))
                if decision == SignupWorkflow.REVIEW_APPROVED:
                    details = reviewed.payload["details"]
                    payload = {
                        "contact": {
                            "given_name": details["given_name"],
                            "surname": details["surname"],
                            "phone": "",
                        },
                        "details": {
                            key: value
                            for key, value in details.items()
                            if key in PatientDetailsForm.base_fields
                        },
                        "diagnosis": reviewed.payload["diagnosis"],
                        "clinic": reviewed.payload["clinic"],
                    }
                    step = "carer_access"
                else:
                    payload = {}
                    step = "replacement_contact"
                update_signup_payload(
                    draft,
                    revision,
                    payload,
                    current_step=step,
                    actor=request.user if request.user.is_authenticated else None,
                    session_key=request.session.session_key,
                )
            from django.shortcuts import redirect

            return redirect("signup_continue", signup_id=draft.pk)
        groups = _review_groups(source)[1:4]
        details = source.payload["details"]
        groups[0]["items"][:0] = [
            {"label": _("Given name"), "value": details["given_name"]},
            {"label": _("Surname"), "value": details["surname"]},
            {"label": _("Email address"), "value": details["email"]},
        ]
    except ValidationError as exc:
        return render(
            request,
            "signup/review_invitation.html",
            {
                "draft": draft,
                "fatal_errors": exc.messages,
            },
            status=409,
        )
    return render(
        request,
        "signup/review_invitation.html",
        {
            "draft": draft,
            "source": source,
            "groups": groups,
        },
    )


def replacement_contact(request, draft, link):
    from django.shortcuts import redirect

    from mnd.views.signup import PatientContactForm

    _authorize(request, draft, link.source)
    if link.source.patient_review_state != SignupWorkflow.REVIEW_REJECTED:
        raise PermissionDenied
    form = PatientContactForm(
        request.POST or None,
        initial={"email": draft.contact_email},
    )
    if request.method == "POST" and form.is_valid():
        if normalize_email(form.cleaned_data["email"]) != draft.contact_email:
            form.add_error("email", _("Use the email address you verified."))
        else:
            try:
                revision = int(request.POST.get("revision", ""))
                update_review_replacement_contact(
                    draft,
                    revision,
                    form.cleaned_data["surname"],
                    {
                        "contact": {
                            "given_name": form.cleaned_data["given_name"],
                            "surname": form.cleaned_data["surname"],
                            "phone": form.cleaned_data["phone"],
                        }
                    },
                    actor=request.user,
                    session_key=request.session.session_key,
                )
            except (ValueError, ValidationError) as exc:
                return HttpResponse(str(exc), status=409)
            return redirect("signup_continue", signup_id=draft.pk)
    return render(
        request,
        "signup/replacement_contact.html",
        {
            "draft": draft,
            "form": form,
        },
    )


def carer_access(request, draft, link):
    from django.shortcuts import redirect

    source = link.source
    _authorize(request, draft, source)
    if (
        source.patient_review_state != SignupWorkflow.REVIEW_APPROVED
        or source.accepted_revision != source.revision
        or source.revision != link.source_revision
    ):
        raise PermissionDenied
    if request.method == "POST":
        try:
            revision, source_revision = _revisions(request)
            choice = request.POST.get("access")
            if choice not in ("yes", "no"):
                raise ValidationError(
                    _("Choose whether to allow carer access.")
                )
            with transaction.atomic():
                locked = SignupWorkflow.objects.select_for_update().get(
                    pk=source.pk
                )
                if (
                    not can_review_draft(
                        locked, draft, request.user, request.session.session_key
                    )
                    or locked.revision != source_revision
                    or locked.revision != link.source_revision
                    or locked.patient_review_state
                    != SignupWorkflow.REVIEW_APPROVED
                    or locked.accepted_revision != locked.revision
                    or draft.current_step != "carer_access"
                ):
                    raise ValidationError(_("Reload your registration."))
                locked.carer_access_state = (
                    SignupWorkflow.ACCESS_PENDING
                    if choice == "yes"
                    else SignupWorkflow.ACCESS_NOT_REQUESTED
                )
                locked.save(update_fields=["carer_access_state", "updated_at"])
                SignupAuditEvent.objects.create(
                    signup=locked,
                    actor=request.user if request.user.is_authenticated else None,
                    action="carer_access_selected",
                    to_state=locked.carer_access_state,
                    metadata={"revision": locked.revision},
                )
                update_signup_payload(
                    draft,
                    revision,
                    draft.payload,
                    current_step="consent",
                    actor=request.user if request.user.is_authenticated else None,
                    session_key=request.session.session_key,
                )
        except ValidationError as exc:
            return HttpResponse("; ".join(exc.messages), status=409)
        return redirect("signup_continue", signup_id=draft.pk)
    return render(
        request,
        "signup/carer_access_choice.html",
        {
            "draft": draft,
            "source": source,
        },
    )


def account_setup(request, draft, link):
    if (
        request.user.is_authenticated
        or draft.initiating_user_id is not None
        or draft.email_state != SignupWorkflow.EMAIL_VERIFIED
        or not can_access_draft(
            draft, request.session.session_key, request.user
        )
    ):
        raise PermissionDenied
    _authorize(request, draft, link.source)
    if draft.signup_state != SignupWorkflow.SIGNUP_SUBMITTED:
        if request.method == "GET":
            from django.shortcuts import redirect

            return redirect("signup_continue", signup_id=draft.pk)
        return HttpResponse(_("Complete your answers and consent first."), status=409)
    candidate = get_user_model()(
        username=draft.contact_email, email=draft.contact_email
    )
    form = SetPasswordForm(candidate, request.POST or None)
    if request.method == "POST" and form.is_valid():
        from mnd.signup_finalisation import finish_signup_reporting

        prepared = False
        try:
            revision = int(request.POST.get("revision", ""))
            with transaction.atomic():
                account = create_review_patient_account(
                    draft,
                    request.session.session_key,
                    request.user,
                    form.cleaned_data["new_password1"],
                    revision,
                )
                _prepare_patient(
                    draft.pk, revision, account, request.session.session_key
                )
            prepared = True
            finish_signup_reporting(draft.pk)
        except (
            ValueError, IntegrityError, PermissionDenied, ValidationError,
            ObjectDoesNotExist, DatabaseError,
        ) as exc:
            if prepared:
                SignupWorkflow.objects.filter(
                    pk=draft.pk, signup_state=SignupWorkflow.SIGNUP_FINALISING
                ).update(
                    finalisation_state=SignupWorkflow.FINALISATION_FAILED,
                    finalisation_error="Signup reporting copy failed; retry required.",
                )
            logger.warning("Review account creation was unavailable")
            return render(
                request,
                "signup/patient_account_setup_unavailable.html",
                status=503 if isinstance(exc, (DatabaseError, ObjectDoesNotExist)) else 409,
            )
        request.session.cycle_key()
        authenticated = authenticate(
            request,
            username=account.get_username(),
            password=form.cleaned_data["new_password1"],
        )
        if authenticated is not None and authenticated.pk == account.pk:
            if authenticated.require_2_fact_auth or default_device(
                authenticated
            ):
                from django.shortcuts import redirect

                return redirect("two_factor:login")
            login(request, authenticated)
            response = _complete_patient(request, draft, link)
            if response.status_code == 503:
                from django.shortcuts import redirect

                return redirect("mnd_carer_access_resend", signup_id=draft.pk)
            return response
        logger.warning("Automatic sign-in after review account creation failed")
        return render(
            request, "signup/patient_account_signin_required.html", status=503
        )
    return render(
        request,
        "signup/patient_account_setup.html",
        {
            "signup": draft,
            "form": form,
        },
    )


@transaction.atomic
def _prepare_patient(draft_id, expected_revision, user, session_key):
    from mnd.signup_finalisation import create_patient_records
    from mnd.views.signup import (
        _consent_is_current,
        _first_incomplete_step,
        _validate_payload,
    )

    link = SignupReviewDraft.objects.select_related("source").get(
        draft_id=draft_id
    )
    source = SignupWorkflow.objects.select_for_update().get(pk=link.source_id)
    draft = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=draft_id)
    )
    if (
        not user.is_authenticated
        or not user.is_active
        or user.is_locked
        or source.patient_user_id != user.pk
        or draft.initiating_user_id != user.pk
        or not can_access_draft(draft, session_key, user)
        or draft.signup_state != SignupWorkflow.SIGNUP_SUBMITTED
        or draft.email_state != SignupWorkflow.EMAIL_VERIFIED
        or source.revision != link.source_revision
        or source.patient_review_state
        not in (
            SignupWorkflow.REVIEW_APPROVED,
            SignupWorkflow.REVIEW_REJECTED,
        )
        or (
            source.patient_review_state == SignupWorkflow.REVIEW_APPROVED
            and source.accepted_revision != source.revision
        )
        or draft.revision != expected_revision
    ):
        raise PermissionDenied
    _validate_payload(draft, draft.payload)
    if _first_incomplete_step(draft, draft.payload) or not _consent_is_current(
        draft, draft.payload
    ):
        raise ValidationError(_("Review your answers and consent choices."))
    create_patient_records(draft, user)
    transition_signup(draft, SignupWorkflow.SIGNUP_FINALISING, actor=user)
    draft.patient_user = user
    draft.accepted_revision = draft.revision
    draft.finalisation_state = SignupWorkflow.FINALISATION_IN_PROGRESS
    draft.save(
        update_fields=[
            "patient_user",
            "accepted_revision",
            "finalisation_state",
            "updated_at",
        ]
    )


def finalise_patient(request, draft, link):
    from mnd.signup_finalisation import finish_signup_reporting

    _authorize(request, draft, link.source)
    prepared = False
    try:
        revision = int(request.POST.get("revision", ""))
        _prepare_patient(
            draft.pk, revision, request.user, request.session.session_key
        )
        prepared = True
        finish_signup_reporting(draft.pk)
    except (
        ValueError,
        PermissionDenied,
        ValidationError,
        IntegrityError,
        ObjectDoesNotExist,
        DatabaseError,
    ) as exc:
        if prepared:
            SignupWorkflow.objects.filter(
                pk=draft.pk, signup_state=SignupWorkflow.SIGNUP_FINALISING
            ).update(
                finalisation_state=SignupWorkflow.FINALISATION_FAILED,
                finalisation_error="Signup reporting copy failed; retry required.",
            )
        logger.warning(
            "Review registration finalisation was unavailable (%s)",
            type(exc).__name__,
        )
        return HttpResponse(
            _("Registration could not be completed. Contact support."),
            status=503 if isinstance(exc, DatabaseError) else 409,
        )
    return _complete_patient(request, draft, link)


def _complete_patient(request, draft, link):
    from django.shortcuts import redirect

    link.source.refresh_from_db()
    if link.source.carer_access_state == SignupWorkflow.ACCESS_PENDING:
        from mnd.views.signup_carer_access import send_access_invitation

        try:
            sent = send_access_invitation(request, draft)
        except (ValidationError, DatabaseError):
            logger.error("Carer access invitation was unavailable")
            sent = False
        return render(
            request,
            "signup/review_complete.html",
            {
                "signup": draft,
                "carer_requested": True,
                "sent": sent,
            },
            status=200 if sent else 503,
        )
    return redirect("login_router")
