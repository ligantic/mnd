from csp.decorators import csp_update
from django import forms
from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods, require_safe
from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.definition.models import Registry
from rdrf.models.workflow_models import SignupWorkflow
from rdrf.services.signup import create_signup
from rdrf.views.registration_rdrf import (
    EmbeddedRegistrationView,
    RdrfRegistrationView,
    registration_csp_connect_src,
    registration_csp_frame_src,
    registration_csp_script_src,
    validate_recaptcha,
)

PATIENT_SCHEMA = "mnd.patient.v1"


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
        label=_("Phone number (optional)"),
        max_length=30,
        required=False,
        widget=forms.TextInput(attrs={"type": "tel", "autocomplete": "tel"}),
    )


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
    form = PatientContactForm(request.POST or None)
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


@require_safe
def continue_signup(request, signup):
    if (
        signup.registry.code != "mnd"
        or signup.initiating_role != SignupWorkflow.ROLE_PATIENT
        or signup.payload_schema != PATIENT_SCHEMA
        or signup.signup_state != SignupWorkflow.SIGNUP_DRAFT
    ):
        return HttpResponse(
            _("Registration is not yet available. Please contact support."),
            status=503,
        )
    return render(
        request,
        "signup/patient_continue.html",
        {"signup": signup, "registry_code": signup.registry.code},
    )
