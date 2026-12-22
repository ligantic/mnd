import logging
import smtplib

from csp.decorators import csp_update
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods
from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.definition.models import Registry
from rdrf.models.workflow_models import SignupReviewDraft, SignupWorkflow
from rdrf.services.signup import (
    can_access_draft,
    create_review_draft,
    create_signup,
    normalize_email,
    reopen_signup_for_edit,
    request_resume,
    transition_signup,
    update_signup_contact,
    update_signup_payload,
)
from rdrf.views.registration_rdrf import (
    registration_csp_connect_src,
    registration_csp_frame_src,
    registration_csp_script_src,
    validate_recaptcha,
)

from mnd.forms.signup import CarerPatientDetailsForm, ClinicForm, MNDDetailsForm

logger = logging.getLogger(__name__)
CARER_SCHEMA = "mnd.carer.v1"
PATIENT_SCHEMA = "mnd.patient.v1"
STEPS = ("contact", "details", "diagnosis", "clinic", "review")


def _form(step, signup, data=None, partial=False, initial=None):
    kwargs = {"partial": partial}
    if step == "details":
        kwargs["carer_email"] = signup.contact_email
        form_class = CarerPatientDetailsForm
    elif step == "diagnosis":
        form_class = MNDDetailsForm
    elif step == "clinic":
        form_class = ClinicForm
        kwargs["registry"] = signup.registry
    else:
        raise ValidationError(_("Invalid registration step."))
    return form_class(data=data, initial=initial, **kwargs)


def _validate_payload(signup, require_complete=False):
    from mnd.views.signup import PatientContactForm

    payload = signup.payload
    if not isinstance(payload, dict) or set(payload) - {
        "contact",
        "details",
        "diagnosis",
        "clinic",
    }:
        raise ValidationError(_("This registration has an unsupported format."))
    contact = payload.get("contact")
    if not isinstance(contact, dict) or set(contact) != {
        "given_name",
        "surname",
        "phone",
    }:
        raise ValidationError(_("Contact information is unavailable."))
    if not PatientContactForm(
        {**contact, "email": signup.contact_email}
    ).is_valid():
        raise ValidationError(_("Contact information is invalid."))
    for step in ("details", "diagnosis", "clinic"):
        values = payload.get(step)
        if values is None and not require_complete:
            continue
        if not isinstance(values, dict):
            raise ValidationError(_("Complete all registration steps."))
        form = _form(step, signup, values, partial=not require_complete)
        if set(values) - set(form.fields) or not form.is_valid():
            raise ValidationError(_("Review the information in each step."))


@never_cache
@csrf_protect
@require_http_methods(["GET", "POST"])
@csp_update(
    SCRIPT_SRC=registration_csp_script_src,
    FRAME_SRC=registration_csp_frame_src,
    CONNECT_SRC=registration_csp_connect_src,
)
def start(request, registry_code):
    from mnd.views.signup import PatientContactForm

    registry = get_object_or_404(Registry, code=registry_code)
    if (
        registry_code != "mnd"
        or not settings.MND_CARER_SIGNUP_ENABLED
        or not settings.SIGNUP_ACCESS_GATE_ENABLED
        or not registry.has_feature(RegistryFeatures.SIGNUP)
    ):
        raise Http404
    form = PatientContactForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        captcha = request.POST.get("g-recaptcha-response")
        if not captcha or not validate_recaptcha(captcha).get("success", False):
            form.add_error(
                None, _("Please complete the reCAPTCHA verification.")
            )
        else:
            if not request.session.session_key:
                request.session.save()
            signup = create_signup(
                registry,
                SignupWorkflow.ROLE_CARER,
                form.cleaned_data["email"],
                form.cleaned_data["surname"],
                CARER_SCHEMA,
                payload={
                    "contact": {
                        "given_name": form.cleaned_data["given_name"],
                        "surname": form.cleaned_data["surname"],
                        "phone": form.cleaned_data["phone"],
                    }
                },
                original_session_key=request.session.session_key,
            )
            if request.user.is_authenticated:
                return redirect("mnd_signup_resume_help")
            return redirect("signup_continue", signup_id=signup.pk)
    return render(
        request,
        "signup/carer_start.html",
        {
            "form": form,
            "registry_code": registry_code,
        },
    )


def _send_invitation(request, signup):
    if signup.patient_review_state == SignupWorkflow.REVIEW_NOT_REQUIRED:
        _validate_payload(signup, require_complete=True)
        details = signup.payload["details"]
        draft = create_review_draft(
            signup,
            signup.revision,
            details["email"],
            details["surname"],
            PATIENT_SCHEMA,
            session_key=request.session.session_key,
            actor=request.user,
        )
    else:
        link = (
            SignupReviewDraft.objects.filter(source=signup)
            .select_related("draft")
            .first()
        )
        draft = link.draft if link else None
        if draft is None:
            raise ValidationError(_("The invitation is unavailable."))
    link = SignupReviewDraft.objects.get(source=signup, draft=draft)
    if link.invitation_sent_at is not None:
        return True
    try:
        sent = request_resume(
            draft.registry,
            draft.initiating_role,
            draft.contact_email,
            draft.contact_surname,
            request.META.get("REMOTE_ADDR", ""),
            signup_id=draft.pk,
            email_purpose="review_invitation",
        )
    except (smtplib.SMTPException, OSError) as exc:
        logger.error(
            "Could not send review invitation (%s)", type(exc).__name__
        )
        return False
    if sent:
        link.invitation_sent_at = timezone.now()
        link.save(update_fields=["invitation_sent_at"])
    return sent


def continue_carer(request, signup):
    if (
        signup.registry.code != "mnd"
        or signup.initiating_role != SignupWorkflow.ROLE_CARER
        or signup.payload_schema != CARER_SCHEMA
        or not can_access_draft(
            signup, request.session.session_key, request.user
        )
    ):
        raise PermissionDenied
    requested_step = (
        request.POST.get("step")
        if request.method == "POST"
        else request.GET.get("step")
    )
    can_edit_submission = (
        signup.signup_state == SignupWorkflow.SIGNUP_SUBMITTED
        and signup.patient_review_state == SignupWorkflow.REVIEW_NOT_REQUIRED
        and signup.initiating_user_id is None
        and requested_step in STEPS
    )
    if (
        signup.signup_state == SignupWorkflow.SIGNUP_SUBMITTED
        and not can_edit_submission
    ):
        sent = False if request.GET.get("email_error") == "1" else None
        invitation_sent = SignupReviewDraft.objects.filter(
            source=signup, invitation_sent_at__isnull=False
        ).exists()
        if request.method == "POST":
            if request.POST.get("action") != "send":
                return HttpResponse(_("Invalid action."), status=400)
            try:
                revision = int(request.POST.get("revision", ""))
            except ValueError:
                return HttpResponse(_("Invalid draft revision."), status=400)
            if revision != signup.revision:
                return HttpResponse(_("Reload your registration."), status=409)
            if signup.email_state == SignupWorkflow.EMAIL_VERIFIED:
                sent = _send_invitation(request, signup)
            else:
                from mnd.views.signup import _send_verification_email

                sent = _send_verification_email(request, signup)
        return render(
            request,
            "signup/carer_continue.html",
            {
                "signup": signup,
                "step": "submitted",
                "sent": sent,
                "invitation_sent": invitation_sent,
                "can_edit_submission": (
                    signup.patient_review_state
                    == SignupWorkflow.REVIEW_NOT_REQUIRED
                    and signup.initiating_user_id is None
                ),
            },
            status=503 if sent is False else 200,
        )

    step = (
        request.POST.get("step")
        if request.method == "POST"
        else request.GET.get("step", signup.current_step or "details")
    )
    if step not in STEPS:
        return HttpResponse(_("Invalid registration step."), status=400)
    form = None
    try:
        _validate_payload(signup)
        if request.method == "POST":
            try:
                revision = int(request.POST.get("revision", ""))
            except ValueError:
                return HttpResponse(_("Invalid draft revision."), status=400)
            action = request.POST.get("action")
            if step == "review" and action == "submit":
                _validate_payload(signup, require_complete=True)
                with transaction.atomic():
                    updated = update_signup_payload(
                        signup,
                        revision,
                        signup.payload,
                        current_step="submitted",
                        actor=request.user
                        if request.user.is_authenticated
                        else None,
                        session_key=request.session.session_key,
                    )
                    transition_signup(
                        updated,
                        SignupWorkflow.SIGNUP_SUBMITTED,
                        actor=request.user
                        if request.user.is_authenticated
                        else None,
                        submitted=True,
                    )
                if updated.email_state == SignupWorkflow.EMAIL_VERIFIED:
                    sent = _send_invitation(request, updated)
                else:
                    from mnd.views.signup import _send_verification_email

                    sent = _send_verification_email(request, updated)
                return render(
                    request,
                    "signup/carer_continue.html",
                    {
                        "signup": updated,
                        "step": "submitted",
                        "sent": sent,
                        "invitation_sent": (
                            sent
                            and updated.email_state
                            == SignupWorkflow.EMAIL_VERIFIED
                        ),
                        "can_edit_submission": (
                            updated.patient_review_state
                            == SignupWorkflow.REVIEW_NOT_REQUIRED
                            and updated.initiating_user_id is None
                        ),
                    },
                    status=200 if sent else 503,
                )
            if step == "review" or action not in ("save", "continue"):
                return HttpResponse(_("Invalid action."), status=400)
            if (
                step == "clinic"
                and len(request.POST.getlist("other_option")) > 1
            ):
                return HttpResponse(
                    _("Select at most one other option."), status=400
                )
            if step == "contact":
                from mnd.views.signup import PatientContactForm

                form = PatientContactForm(request.POST)
            else:
                form = _form(
                    step, signup, request.POST, partial=action == "save"
                )
            if form.is_valid():
                if step == "contact" and normalize_email(
                    form.cleaned_data["email"]
                ) == signup.payload.get("details", {}).get("email"):
                    form.add_error(
                        "email",
                        _(
                            "The participant must have a different email address."
                        ),
                    )
                    return render(
                        request,
                        "signup/carer_continue.html",
                        {
                            "signup": signup,
                            "step": step,
                            "form": form,
                        },
                    )
                values = form.cleaned_data
                if step == "contact":
                    values = {
                        "given_name": values["given_name"],
                        "surname": values["surname"],
                        "phone": values["phone"],
                    }
                payload = {**signup.payload, step: values}
                next_step = (
                    STEPS[STEPS.index(step) + 1]
                    if action == "continue"
                    else step
                )
                actor = request.user if request.user.is_authenticated else None
                with transaction.atomic():
                    if signup.signup_state == SignupWorkflow.SIGNUP_SUBMITTED:
                        reopen_signup_for_edit(
                            signup,
                            revision,
                            actor=actor,
                            session_key=request.session.session_key,
                            allow_verified=True,
                        )
                    if step == "contact":
                        update_signup_contact(
                            signup,
                            revision,
                            form.cleaned_data["email"],
                            form.cleaned_data["surname"],
                            payload,
                            current_step=next_step,
                            actor=actor,
                            session_key=request.session.session_key,
                        )
                    else:
                        update_signup_payload(
                            signup,
                            revision,
                            payload,
                            current_step=next_step,
                            actor=actor,
                            session_key=request.session.session_key,
                        )
                return redirect(
                    f"{reverse('signup_continue', args=[signup.pk])}?step={next_step}"
                )
        if step != "review" and form is None:
            if step == "contact":
                from mnd.views.signup import PatientContactForm

                form = PatientContactForm(
                    initial={
                        **signup.payload["contact"],
                        "email": signup.contact_email,
                    }
                )
            else:
                form = _form(step, signup, initial=signup.payload.get(step, {}))
        groups = []
        if step == "review":
            _validate_payload(signup, require_complete=True)
            from mnd.views.signup import _review_groups

            groups = _review_groups(signup)[:4]
            details = signup.payload["details"]
            groups[1]["items"][:0] = [
                {"label": _("Given name"), "value": details["given_name"]},
                {"label": _("Surname"), "value": details["surname"]},
                {"label": _("Email address"), "value": details["email"]},
            ]
    except ValidationError as exc:
        return render(
            request,
            "signup/carer_continue.html",
            {
                "signup": signup,
                "step": step,
                "fatal_errors": exc.messages,
            },
            status=409,
        )
    return render(
        request,
        "signup/carer_continue.html",
        {
            "signup": signup,
            "step": step,
            "form": form,
            "groups": groups,
            "previous_step": STEPS[STEPS.index(step) - 1]
            if step != "contact"
            else None,
        },
    )
