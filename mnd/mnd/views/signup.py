from csp.decorators import csp_update
from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_safe
from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.definition.models import Registry
from rdrf.models.workflow_models import SignupWorkflow
from rdrf.services.signup import (
    can_access_draft,
    create_signup,
    normalize_email,
    update_signup_contact,
    update_signup_payload,
)
from rdrf.views.registration_rdrf import (
    EmbeddedRegistrationView,
    RdrfRegistrationView,
    registration_csp_connect_src,
    registration_csp_frame_src,
    registration_csp_script_src,
    validate_recaptcha,
)
from rdrf.views.signup import account_setup as core_account_setup
from rdrf.views.signup import continue_signup as core_continue_signup
from rdrf.views.signup import resume_link as core_resume_link

from mnd.forms.signup import ClinicForm, MNDDetailsForm, PatientDetailsForm

PATIENT_SCHEMA = "mnd.patient.v1"
STEP_FORMS = {
    "details": PatientDetailsForm,
    "diagnosis": MNDDetailsForm,
    "clinic": ClinicForm,
}
STEPS = ("contact", "details", "diagnosis", "clinic", "pending")


class PatientContactForm(forms.Form):
    given_name = forms.CharField(
        label=_("Given name"),
        max_length=30,
        widget=forms.TextInput(attrs={"autocomplete": "given-name"}),
    )
    surname = forms.CharField(
        label=_("Surname"),
        max_length=30,
        widget=forms.TextInput(attrs={"autocomplete": "family-name"}),
    )
    email = forms.EmailField(
        label=_("Email address"),
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )
    phone = forms.CharField(
        label=_("Phone number"),
        max_length=30,
        required=False,
        widget=forms.TextInput(attrs={"type": "tel", "autocomplete": "tel"}),
    )

    def __init__(
        self, *args, check_existing=False, existing_email=None, **kwargs
    ):
        super().__init__(*args, **kwargs)
        self.check_existing = check_existing
        self.existing_email = existing_email
        for field in self.fields.values():
            field.signup_optional = not field.required
            field.widget.attrs["class"] = "form-control mnd-large-control"

    def clean_email(self):
        email = self.cleaned_data["email"]
        if self.check_existing:
            email = normalize_email(email)
            if email != normalize_email(self.existing_email):
                user_model = get_user_model()
                username_match = {f"{user_model.USERNAME_FIELD}__iexact": email}
                if user_model.objects.filter(
                    Q(**username_match) | Q(email__iexact=email)
                ).exists():
                    raise ValidationError(
                        _("User with this email already exists")
                    )
        return email


def _new_signup_enabled(registry_code):
    if registry_code != "mnd" or not settings.SIGNUP_ACCESS_GATE_ENABLED:
        return False
    registry = get_object_or_404(Registry, code=registry_code)
    return registry.has_feature(RegistryFeatures.SIGNUP)


def registration(request, registry_code):
    if _new_signup_enabled(registry_code):
        return patient_start(request, registry_code)
    return RdrfRegistrationView.as_view()(request, registry_code=registry_code)


def embedded_registration(request, registry_code):
    if _new_signup_enabled(registry_code):
        return redirect("registration_register", registry_code=registry_code)
    return EmbeddedRegistrationView.as_view()(
        request, registry_code=registry_code
    )


@never_cache
@csrf_protect
@require_http_methods(["GET", "POST"])
@csp_update(
    SCRIPT_SRC=registration_csp_script_src,
    FRAME_SRC=registration_csp_frame_src,
    CONNECT_SRC=registration_csp_connect_src,
)
def patient_start(request, registry_code):
    registry = get_object_or_404(Registry, code=registry_code)
    form = PatientContactForm(request.POST or None, check_existing=True)
    if request.method == "POST" and form.is_valid():
        captcha = request.POST.get("g-recaptcha-response")
        if not captcha or not validate_recaptcha(captcha).get("success", False):
            form.add_error(
                None,
                _("Please complete the reCAPTCHA verification and try again."),
            )
        else:
            if not request.session.session_key:
                request.session.save()
                request.session.modified = True
            signup = create_signup(
                registry,
                SignupWorkflow.ROLE_PATIENT,
                form.cleaned_data["email"],
                form.cleaned_data["surname"],
                PATIENT_SCHEMA,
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
                return redirect(
                    "signup_resume_request",
                    registry_code=registry_code,
                    role=SignupWorkflow.ROLE_PATIENT,
                )
            return redirect("signup_continue", signup_id=signup.pk)
    return render(
        request,
        "signup/patient_start.html",
        {
            "form": form,
            "show_contact": request.method == "POST" or "start" in request.GET,
            "registry_code": registry_code,
        },
    )


def _supported_signup(signup):
    return (
        signup.registry.code == "mnd"
        and signup.initiating_role == SignupWorkflow.ROLE_PATIENT
        and signup.payload_schema == PATIENT_SCHEMA
        and signup.signup_state == SignupWorkflow.SIGNUP_DRAFT
    )


def patient_resume_link(request, signup_id):
    response = core_resume_link(request, signup_id)
    if response.status_code == 302 and response.get("Location") == reverse(
        "signup_account_setup", args=[signup_id]
    ):
        signup = get_object_or_404(
            SignupWorkflow.objects.select_related("registry"), pk=signup_id
        )
        if _supported_signup(signup):
            response["Location"] = reverse("signup_continue", args=[signup_id])
    return response


@never_cache
@csrf_protect
@sensitive_post_parameters("new_password1", "new_password2")
@require_http_methods(["GET", "POST"])
def patient_account_setup(request, signup_id):
    signup = get_object_or_404(
        SignupWorkflow.objects.select_related("registry"), pk=signup_id
    )
    if not _supported_signup(signup):
        return core_account_setup(request, signup_id)
    if (
        request.user.is_authenticated
        or signup.initiating_user_id is not None
        or signup.email_state != SignupWorkflow.EMAIL_VERIFIED
        or not can_access_draft(
            signup, request.session.session_key, request.user
        )
    ):
        raise PermissionDenied
    if request.method == "POST":
        return HttpResponse(
            _("Account setup is not yet available."), status=409
        )
    return redirect("signup_continue", signup_id=signup_id)


def _step_form(step, signup, data=None, partial=False, initial=None):
    kwargs = {"partial": partial}
    if step == "clinic":
        kwargs["registry"] = signup.registry
    return STEP_FORMS[step](data=data, initial=initial, **kwargs)


def _validate_payload(signup, payload):
    if not isinstance(payload, dict) or set(payload) - {"contact", *STEP_FORMS}:
        raise ValidationError(
            _("This draft has an unsupported format. Please contact support.")
        )
    contact = payload.get("contact")
    if not isinstance(contact, dict) or set(contact) != {
        "given_name",
        "surname",
        "phone",
    }:
        raise ValidationError(
            _("This draft has an unsupported format. Please contact support.")
        )
    contact_form = PatientContactForm(
        {**contact, "email": signup.contact_email}
    )
    if not contact_form.is_valid():
        raise ValidationError(
            _(
                "This draft has invalid contact information. Please contact support."
            )
        )
    for step in STEP_FORMS:
        if step not in payload:
            continue
        values = payload[step]
        if not isinstance(values, dict):
            raise ValidationError(
                _(
                    "This draft has an unsupported format. Please contact support."
                )
            )
        form = _step_form(step, signup, values, partial=True)
        if set(values) - set(form.fields) or not form.is_valid():
            raise ValidationError(
                _(
                    "Saved answers are invalid or their options have changed. Please contact support."
                )
            )


@never_cache
@csrf_protect
@sensitive_post_parameters()
@require_http_methods(["GET", "POST"])
def patient_continue_endpoint(request, signup_id):
    if request.method == "GET":
        return core_continue_signup(request, signup_id)
    signup = get_object_or_404(
        SignupWorkflow.objects.select_related("registry"), pk=signup_id
    )
    if not can_access_draft(signup, request.session.session_key, request.user):
        raise PermissionDenied
    if not _supported_signup(signup):
        return HttpResponse(
            _("Registration is not yet available. Please contact support."),
            status=503,
        )
    step = request.POST.get("step")
    action = request.POST.get("action")
    if step not in (*STEP_FORMS, "contact") or action not in (
        "continue",
        "save",
    ):
        return HttpResponse(_("Invalid registration step."), status=400)
    if len(request.POST.getlist("other_option")) > 1:
        return HttpResponse(_("Select at most one other option."), status=400)
    if step == "clinic" and request.POST.get(
        "other_option_touched", "0"
    ) not in (
        "0",
        "1",
    ):
        return HttpResponse(_("Invalid other option state."), status=400)
    try:
        revision = int(request.POST.get("revision", ""))
    except ValueError:
        return HttpResponse(_("Invalid draft revision."), status=400)
    try:
        if not isinstance(signup.payload, dict):
            raise ValidationError(
                _(
                    "This draft has an unsupported format. Please contact support."
                )
            )
        if step == "contact":
            form = PatientContactForm(
                request.POST,
                check_existing=True,
                existing_email=signup.contact_email,
            )
        else:
            form = _step_form(
                step, signup, request.POST, partial=action == "save"
            )
        if form.is_valid():
            values = form.cleaned_data
            if step == "clinic" and not values["other_option"]:
                previous = signup.payload.get("clinic", {})
                if request.POST.get("other_option_touched") == "1" or (
                    isinstance(previous, dict) and previous.get("other_option")
                ):
                    values["other_option"] = "none"
            if step == "contact":
                values = {
                    "given_name": values["given_name"],
                    "surname": values["surname"],
                    "phone": values["phone"],
                }
            payload = {**signup.payload, step: values}
            _validate_payload(signup, payload)
            if action == "continue" and step == "clinic":
                for prior in ("details", "diagnosis"):
                    prior_form = _step_form(
                        prior, signup, payload.get(prior, {})
                    )
                    if not prior_form.is_valid():
                        form.add_error(
                            None,
                            _(
                                "Complete the required fields in the earlier steps before continuing."
                            ),
                        )
                        break
            if not form.errors:
                next_step = (
                    STEPS[STEPS.index(step) + 1]
                    if action == "continue"
                    else step
                )
                kwargs = {
                    "current_step": next_step,
                    "actor": request.user
                    if request.user.is_authenticated
                    else None,
                    "session_key": request.session.session_key,
                }
                if step == "contact":
                    update_signup_contact(
                        signup,
                        revision,
                        form.cleaned_data["email"],
                        form.cleaned_data["surname"],
                        payload,
                        **kwargs,
                    )
                else:
                    update_signup_payload(signup, revision, payload, **kwargs)
                url = reverse("signup_continue", args=[signup.pk])
                return redirect(
                    f"{url}?step={next_step}"
                    + ("&saved=1" if action == "save" else "")
                )
    except ValidationError as exc:
        return render(
            request,
            "signup/patient_continue.html",
            {
                "signup": signup,
                "registry_code": signup.registry.code,
                "step": step,
                "fatal_errors": exc.messages,
            },
            status=409,
        )
    return _render_step(request, signup, step, form=form)


def _render_step(request, signup, step, form=None):
    if step not in STEPS:
        return HttpResponse(_("Invalid registration step."), status=400)
    if step == "pending" and signup.current_step != "pending":
        return redirect(
            f"{reverse('signup_continue', args=[signup.pk])}?step=details"
        )
    if form is None and step == "contact" and not signup.initiating_user_id:
        form = PatientContactForm(
            initial={
                **signup.payload.get("contact", {}),
                "email": signup.contact_email,
            },
            check_existing=True,
            existing_email=signup.contact_email,
        )
    if form is None and step in STEP_FORMS:
        try:
            form = _step_form(
                step, signup, initial=signup.payload.get(step, {})
            )
        except ValidationError as exc:
            return render(
                request,
                "signup/patient_continue.html",
                {"signup": signup, "step": step, "fatal_errors": exc.messages},
                status=503,
            )
    index = STEPS.index(step)
    return render(
        request,
        "signup/patient_continue.html",
        {
            "signup": signup,
            "registry_code": signup.registry.code,
            "step": step,
            "form": form,
            "steps": STEPS,
            "previous_step": STEPS[index - 1] if index else None,
            "saved": request.GET.get("saved") == "1",
        },
    )


@require_safe
def continue_signup(request, signup):
    if not _supported_signup(signup):
        return HttpResponse(
            _("Registration is not yet available. Please contact support."),
            status=503,
        )
    step = request.GET.get("step") or signup.current_step or "details"
    return _render_step(request, signup, step)
