import hashlib
import json
import logging
import smtplib
from contextlib import nullcontext

from csp.decorators import csp_update
from django import forms
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login
from django.contrib.auth.forms import SetPasswordForm
from django.core.exceptions import (
    ObjectDoesNotExist,
    PermissionDenied,
    ValidationError,
)
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import (
    sensitive_post_parameters,
    sensitive_variables,
)
from django.views.decorators.http import require_http_methods, require_safe
from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.definition.models import Registry
from rdrf.models.workflow_models import SignupWorkflow
from rdrf.services.signup import (
    can_access_draft,
    create_signup,
    create_verified_signup_account,
    normalize_email,
    reopen_signup_for_edit,
    request_resume,
    transition_signup,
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
from registry.groups.models import CustomUser
from two_factor.utils import default_device

from mnd.forms.signup import (
    ClinicForm,
    ConsentSelectionForm,
    MNDDetailsForm,
    PatientDetailsForm,
)
from mnd.signup_finalisation import (
    create_patient_records,
    finish_signup_reporting,
)

logger = logging.getLogger(__name__)

PATIENT_SCHEMA = "mnd.patient.v1"
STEP_FORMS = {
    "details": PatientDetailsForm,
    "diagnosis": MNDDetailsForm,
    "clinic": ClinicForm,
}
STEPS = (
    "contact",
    "details",
    "diagnosis",
    "clinic",
    "consent",
    "review",
    "pending",
    "verified",
)


class SignupReviewRequired(ValidationError):
    pass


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
        and signup.signup_state
        in (
            SignupWorkflow.SIGNUP_DRAFT,
            SignupWorkflow.SIGNUP_SUBMITTED,
        )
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


@transaction.non_atomic_requests(using="clinical")
@transaction.non_atomic_requests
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
    if signup.signup_state != SignupWorkflow.SIGNUP_SUBMITTED:
        if request.method == "GET":
            return redirect("signup_continue", signup_id=signup_id)
        return HttpResponse(
            _("Review and submit your answers before account setup."),
            status=409,
        )
    candidate = get_user_model()(
        username=signup.contact_email, email=signup.contact_email
    )
    form = SetPasswordForm(candidate, request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            revision = int(request.POST.get("revision", ""))
        except ValueError:
            return HttpResponse(_("Invalid draft revision."), status=400)
        try:
            account = _create_patient_account(
                signup.pk,
                revision,
                request.session.session_key,
                request.user,
                form.cleaned_data["new_password1"],
            )
        except SignupReviewRequired:
            return render(
                request,
                "signup/patient_account_setup.html",
                {"signup": signup, "form": form, "signup_changed": True},
                status=409,
            )
        except (IntegrityError, PermissionDenied, ValidationError):
            logger.warning("Signup account creation was unavailable")
            return render(
                request, "signup/patient_account_setup_unavailable.html", status=409
            )
        except ObjectDoesNotExist:
            logger.error("Signup account creation configuration is unavailable")
            return render(
                request, "signup/patient_account_setup_unavailable.html", status=503
            )
        except DatabaseError:
            logger.error("Signup account creation database is unavailable")
            return render(
                request, "signup/patient_account_setup_unavailable.html", status=503
            )
        request.session.cycle_key()
        needs_two_factor = False
        try:
            authenticated = authenticate(
                request,
                username=account.get_username(),
                password=form.cleaned_data["new_password1"],
            )
            if (
                isinstance(authenticated, CustomUser)
                and authenticated.pk == account.pk
                and authenticated.is_active
                and not authenticated.is_locked
            ):
                needs_two_factor = bool(
                    authenticated.require_2_fact_auth
                    or default_device(authenticated)
                )
            else:
                authenticated = None
        except DatabaseError:
            logger.error("Automatic sign-in after signup database is unavailable")
        else:
            if authenticated is not None:
                if needs_two_factor:
                    return redirect("two_factor:login")
                login(request, authenticated)
                return redirect("login_router")
            logger.warning("Automatic sign-in after signup was unavailable")
        return render(
            request, "signup/patient_account_signin_required.html", status=503
        )
    return render(
        request,
        "signup/patient_account_setup.html",
        {"signup": signup, "form": form},
    )


@sensitive_variables("password")
def _create_patient_account(signup_id, revision, session_key, user, password):
    account = _prepare_patient_account(
        signup_id, revision, session_key, user, password
    )
    try:
        finish_signup_reporting(signup_id)
    except (DatabaseError, ValidationError, ObjectDoesNotExist):
        SignupWorkflow.objects.filter(
            pk=signup_id, signup_state=SignupWorkflow.SIGNUP_FINALISING
        ).update(
            finalisation_state=SignupWorkflow.FINALISATION_FAILED,
            finalisation_error="Signup reporting copy failed; retry required.",
        )
        raise
    return account


@transaction.atomic
@sensitive_variables("password")
def _prepare_patient_account(signup_id, revision, session_key, user, password):
    signup = (
        SignupWorkflow.objects.select_for_update()
        .select_related("registry")
        .get(pk=signup_id)
    )
    if (
        not _supported_signup(signup)
        or signup.signup_state != SignupWorkflow.SIGNUP_SUBMITTED
        or signup.email_state != SignupWorkflow.EMAIL_VERIFIED
        or signup.initiating_user_id is not None
        or not can_access_draft(signup, session_key, user)
    ):
        raise PermissionDenied("Account setup is not available.")
    if signup.revision != revision:
        raise SignupReviewRequired("Signup draft changed; reload before saving.")
    try:
        _validate_payload(signup, signup.payload)
        needs_review = _first_incomplete_step(
            signup, signup.payload
        ) or not _consent_is_current(signup, signup.payload)
    except ValidationError as error:
        raise SignupReviewRequired("Signup answers require review.") from error
    if needs_review:
        raise SignupReviewRequired("Signup answers require review.")
    account = create_verified_signup_account(signup, session_key, user, password)
    create_patient_records(signup, account)
    signup.refresh_from_db()
    transition_signup(signup, SignupWorkflow.SIGNUP_FINALISING, actor=account)
    signup.patient_user = account
    signup.accepted_revision = signup.revision
    signup.finalisation_state = SignupWorkflow.FINALISATION_IN_PROGRESS
    signup.save(
        update_fields=[
            "patient_user",
            "accepted_revision",
            "finalisation_state",
            "updated_at",
        ]
    )
    return account


def _step_form(step, signup, data=None, partial=False, initial=None):
    kwargs = {"partial": partial}
    if step == "clinic":
        kwargs["registry"] = signup.registry
    return STEP_FORMS[step](data=data, initial=initial, **kwargs)


def _consent_sections(signup):
    return list(
        signup.registry.consent_sections.prefetch_related("questions")
        .all()
        .order_by("code")
    )


def _consent_version(sections):
    definition = [
        {
            "code": section.code,
            "label": section.section_label,
            "information_link": section.information_link,
            "information_text": section.information_text,
            "information_media": section.information_media,
            "validation_rule": section.validation_rule,
            "questions": [
                {
                    "code": question.code,
                    "label": question.question_label,
                    "position": question.position,
                }
                for question in section.questions.all().order_by("position")
            ],
        }
        for section in sections
    ]
    serialized = json.dumps(
        definition, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _consent_form(signup, data=None, require_valid=False):
    sections = _consent_sections(signup)
    if not sections or not any(
        section.questions.exists() for section in sections
    ):
        raise ValidationError(
            _("Consent information is unavailable. Please contact support.")
        )
    saved = signup.payload.get("consent", {})
    initial = {}
    if isinstance(saved, dict):
        initial["mode"] = saved.get("mode", "")
        answers = saved.get("answers", {})
        if isinstance(answers, dict):
            for section in sections:
                section_answers = answers.get(section.code, {})
                if isinstance(section_answers, dict):
                    for question in section.questions.all():
                        name = ConsentSelectionForm.question_field_name(
                            section.code, question.code
                        )
                        if question.code in section_answers:
                            initial[name] = section_answers[question.code]
    return (
        ConsentSelectionForm(
            data=data,
            sections=sections,
            initial=initial,
            require_valid=require_valid,
        ),
        sections,
        _consent_version(sections),
    )


def _consent_is_current(signup, payload):
    consent = payload.get("consent")
    if not isinstance(consent, dict):
        return False
    _, sections, version = _consent_form(signup)
    if consent.get("version") != version:
        return False
    answers = consent.get("answers")
    if not isinstance(answers, dict) or set(answers) != {
        section.code for section in sections
    }:
        return False
    for section in sections:
        section_answers = answers.get(section.code)
        questions = list(section.questions.all())
        if (
            not isinstance(section_answers, dict)
            or set(section_answers) != {question.code for question in questions}
            or any(
                type(section_answers[question.code]) is not bool
                for question in questions
            )
        ):
            return False
        if not section.is_valid(section_answers):
            return False
    mode = consent.get("mode")
    if mode == ConsentSelectionForm.CONSENT_ALL and any(
        not answer
        for section_answers in answers.values()
        for answer in section_answers.values()
    ):
        return False
    return mode in (
        ConsentSelectionForm.CONSENT_ALL,
        ConsentSelectionForm.CONSENT_INDIVIDUAL,
    )


def _partial_date(values, prefix):
    parts = (
        values.get(prefix + "_day"),
        values.get(prefix + "_month"),
        values.get(prefix + "_year"),
    )
    if not any(value is not None and value != "" for value in parts):
        return _("Not answered")
    formatted = []
    for index, value in enumerate(parts):
        if value is None or value == "":
            formatted.append(("DD", "MM", "YYYY")[index])
        elif index < 2:
            formatted.append(f"{int(value):02d}")
        else:
            formatted.append(str(value))
    return "/".join(formatted)


def _choice_label(field, value):
    if not value:
        return _("Not answered")
    return dict((str(key), label) for key, label in field.choices).get(
        str(value), _("Not answered")
    )


def _review_groups(signup):
    payload = signup.payload
    contact = payload.get("contact", {})
    details = payload.get("details", {})
    diagnosis = payload.get("diagnosis", {})
    clinic = payload.get("clinic", {})
    details_form = _step_form("details", signup, initial=details, partial=True)
    diagnosis_form = _step_form(
        "diagnosis", signup, initial=diagnosis, partial=True
    )
    clinic_form = _step_form("clinic", signup, initial=clinic, partial=True)

    def item(label, value):
        return {"label": label, "value": value or _("Not answered")}

    def selected_labels(field, values):
        labels = dict((str(key), label) for key, label in field.choices)
        selected = [
            labels[str(value)]
            for value in values
            if str(value) in labels
        ]
        return ", ".join(selected) or _("Not answered")

    groups = [
        {
            "title": _("Contact information"),
            "step": "contact",
            "items": [
                item(_("Given name"), contact.get("given_name")),
                item(_("Surname"), contact.get("surname")),
                item(_("Email address"), signup.contact_email),
                item(_("Phone number"), contact.get("phone")),
            ],
        },
        {
            "title": _("Participant details"),
            "step": "details",
            "items": [
                item(_("Date of birth"), _partial_date(details, "dob")),
                item(_("Postcode"), details.get("postcode")),
                item(
                    details_form.fields["sex"].label,
                    _choice_label(
                        details_form.fields["sex"], details.get("sex")
                    ),
                ),
                item(
                    details_form.fields["indigenous"].label,
                    _choice_label(
                        details_form.fields["indigenous"],
                        details.get("indigenous"),
                    ),
                ),
            ],
        },
        {
            "title": _("MND details"),
            "step": "diagnosis",
            "items": [
                item(
                    _("Date MND confirmed"),
                    _partial_date(diagnosis, "diagnosis"),
                ),
                item(
                    diagnosis_form.fields["diagnosis_type"].label,
                    _choice_label(
                        diagnosis_form.fields["diagnosis_type"],
                        diagnosis.get("diagnosis_type"),
                    )
                    + (
                        f" — {diagnosis['diagnosis_other']}"
                        if diagnosis.get("diagnosis_other")
                        else ""
                    ),
                ),
                item(
                    _("Date of symptom onset"),
                    _partial_date(diagnosis, "onset"),
                ),
                item(
                    diagnosis_form.fields["onset_site"].label,
                    _choice_label(
                        diagnosis_form.fields["onset_site"],
                        diagnosis.get("onset_site"),
                    )
                    + (
                        f" — {diagnosis['onset_other']}"
                        if diagnosis.get("onset_other")
                        else ""
                    ),
                ),
            ],
        },
        {
            "title": _("Clinic"),
            "step": "clinic",
            "items": [
                item(
                    clinic_form.fields["clinics"].label,
                    selected_labels(
                        clinic_form.fields["clinics"],
                        clinic.get("clinics", []),
                    ),
                ),
                item(
                    clinic_form.fields["other_option"].label,
                    _choice_label(
                        clinic_form.fields["other_option"],
                        clinic.get("other_option"),
                    ),
                ),
                item(
                    clinic_form.fields["physician"].label,
                    clinic.get("physician"),
                ),
            ],
        },
    ]
    consent = payload.get("consent", {})
    consent_answers = consent.get("answers", {})
    for section in _consent_sections(signup):
        section_answers = consent_answers.get(section.code, {})
        groups.append(
            {
                "title": section.section_label,
                "step": "consent",
                "items": [
                    item(
                        question.question_label,
                        _("Agree")
                        if section_answers.get(question.code) is True
                        else _("Do not agree"),
                    )
                    for question in section.questions.all().order_by(
                        "position"
                    )
                ],
            }
        )
    return groups


def _validate_payload(signup, payload):
    if not isinstance(payload, dict) or set(payload) - {
        "contact",
        *STEP_FORMS,
        "consent",
    }:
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
    consent = payload.get("consent")
    if consent is not None:
        if (
            not isinstance(consent, dict)
            or set(consent) != {"version", "mode", "answers"}
            or not isinstance(consent.get("version"), str)
            or len(consent["version"]) != 64
            or consent.get("mode")
            not in (
                ConsentSelectionForm.CONSENT_ALL,
                ConsentSelectionForm.CONSENT_INDIVIDUAL,
            )
            or not isinstance(consent.get("answers"), dict)
        ):
            raise ValidationError(
                _("Saved consent choices are invalid. Please review them.")
            )
        for section_code, section_answers in consent["answers"].items():
            if (
                not isinstance(section_code, str)
                or not isinstance(section_answers, dict)
                or any(
                    not isinstance(code, str) or type(answer) is not bool
                    for code, answer in section_answers.items()
                )
            ):
                raise ValidationError(
                    _("Saved consent choices are invalid. Please review them.")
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
    if (
        signup.signup_state == SignupWorkflow.SIGNUP_SUBMITTED
        and signup.email_state == SignupWorkflow.EMAIL_VERIFIED
        and signup.initiating_user_id is not None
    ):
        return HttpResponse(
            _("This registration is locked after email verification."),
            status=409,
        )
    step = request.POST.get("step")
    action = request.POST.get("action")
    if (step == "review" and action == "submit") or (
        step == "pending" and action == "resend"
    ):
        try:
            revision = int(request.POST.get("revision", ""))
        except ValueError:
            return HttpResponse(_("Invalid draft revision."), status=400)
        if step == "pending":
            if (
                signup.signup_state != SignupWorkflow.SIGNUP_SUBMITTED
                or signup.revision != revision
            ):
                return HttpResponse(
                    _("Reload the saved registration before retrying."),
                    status=409,
                )
            if signup.email_state == SignupWorkflow.EMAIL_VERIFIED:
                sent = False
                email_already_verified = True
            else:
                sent = _send_verification_email(request, signup)
                email_already_verified = False
            return _render_step(
                request,
                signup,
                "pending",
                email_sent=sent,
                email_already_verified=email_already_verified,
                email_delivery_error=not sent,
                status=503 if not sent and not email_already_verified else 200,
            )
        return _submit_signup(request, signup, revision)
    if step not in (*STEP_FORMS, "contact", "consent") or action not in (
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
    sections = []
    consent_version = None
    try:
        if not isinstance(signup.payload, dict):
            raise ValidationError(
                _(
                    "This draft has an unsupported format. Please contact support."
                )
            )
        _validate_payload(signup, signup.payload)
        if step == "contact":
            form = PatientContactForm(
                request.POST,
                check_existing=True,
                existing_email=signup.contact_email,
            )
        elif step == "consent":
            form, sections, consent_version = _consent_form(
                signup,
                request.POST,
                require_valid=action == "continue",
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
            if step == "consent":
                if (
                    not isinstance(form, ConsentSelectionForm)
                    or consent_version is None
                ):
                    raise ValidationError(
                        _("Consent information is unavailable.")
                    )
                payload = dict(signup.payload)
                consent = form.to_payload(consent_version)
                if consent is not None:
                    payload["consent"] = consent
            else:
                payload = {**signup.payload, step: values}
            _validate_payload(signup, payload)
            if action == "continue" and step in ("clinic", "consent"):
                incomplete = _first_incomplete_step(signup, payload)
                if incomplete:
                    form.add_error(
                        None,
                        _(
                            "Complete the required fields in the %(step)s step before continuing."
                        )
                        % {"step": incomplete},
                    )
            if (
                action == "continue"
                and step == "consent"
                and (
                    consent_version is None
                    or
                    not isinstance(payload.get("consent"), dict)
                    or payload["consent"].get("version") != consent_version
                )
            ):
                form.add_error(
                    None,
                    _("Please review and save the current consent choices."),
                )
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
                edit_transaction = (
                    transaction.atomic()
                    if signup.signup_state == SignupWorkflow.SIGNUP_SUBMITTED
                    else nullcontext()
                )
                with edit_transaction:
                    if signup.signup_state == SignupWorkflow.SIGNUP_SUBMITTED:
                        reopen_signup_for_edit(
                            signup,
                            revision,
                            session_key=request.session.session_key,
                            actor=kwargs["actor"],
                            allow_verified=True,
                        )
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
                        update_signup_payload(
                            signup, revision, payload, **kwargs
                        )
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
    return _render_step(
        request,
        signup,
        step,
        form=form,
        consent_sections=sections if step == "consent" else None,
        consent_changed=(
            step == "consent"
            and isinstance(signup.payload.get("consent"), dict)
            and signup.payload["consent"].get("version") != consent_version
        ),
    )


def _first_incomplete_step(signup, payload):
    contact = PatientContactForm(
        {**payload.get("contact", {}), "email": signup.contact_email}
    )
    if not contact.is_valid():
        return "contact"
    for step in ("details", "diagnosis"):
        form = _step_form(step, signup, payload.get(step, {}))
        if not form.is_valid():
            return step
    return None


def _send_verification_email(request, signup):
    try:
        return request_resume(
            signup.registry,
            signup.initiating_role,
            signup.contact_email,
            signup.contact_surname,
            request.META.get("REMOTE_ADDR", ""),
            signup_id=signup.pk,
        )
    except (smtplib.SMTPException, OSError) as exc:
        logger.error(
            "Could not send signup verification email (%s)",
            type(exc).__name__,
        )
        return False


def _submit_signup(request, signup, revision):
    if signup.signup_state != SignupWorkflow.SIGNUP_DRAFT:
        return HttpResponse(
            _("Edit the answers before submitting them again."), status=409
        )
    try:
        _validate_payload(signup, signup.payload)
        incomplete = _first_incomplete_step(signup, signup.payload)
        if incomplete:
            return redirect(
                f"{reverse('signup_continue', args=[signup.pk])}"
                f"?step={incomplete}"
            )
        if not _consent_is_current(signup, signup.payload):
            return redirect(
                f"{reverse('signup_continue', args=[signup.pk])}?step=consent"
            )
        with transaction.atomic():
            updated = update_signup_payload(
                signup,
                revision,
                signup.payload,
                current_step="pending",
                actor=request.user if request.user.is_authenticated else None,
                session_key=request.session.session_key,
            )
            transition_signup(
                updated,
                SignupWorkflow.SIGNUP_SUBMITTED,
                actor=request.user if request.user.is_authenticated else None,
                submitted=True,
            )
    except ValidationError as exc:
        return render(
            request,
            "signup/patient_continue.html",
            {
                "signup": signup,
                "registry_code": signup.registry.code,
                "step": "review",
                "fatal_errors": exc.messages,
            },
            status=409,
        )
    if updated.email_state == SignupWorkflow.EMAIL_VERIFIED:
        sent = False
        email_already_verified = True
    else:
        sent = _send_verification_email(request, updated)
        email_already_verified = False
    return _render_step(
        request,
        updated,
        "pending",
        email_sent=sent,
        email_already_verified=email_already_verified,
        email_delivery_error=not sent and not email_already_verified,
        status=503 if not sent and not email_already_verified else 200,
    )


def _render_step(
    request,
    signup,
    step,
    form=None,
    consent_sections=None,
    consent_changed=False,
    email_sent=False,
    email_already_verified=False,
    email_delivery_error=False,
    status=200,
):
    if step not in STEPS:
        return HttpResponse(_("Invalid registration step."), status=400)
    if step == "pending" and signup.signup_state != SignupWorkflow.SIGNUP_SUBMITTED:
        return redirect(
            f"{reverse('signup_continue', args=[signup.pk])}?step=consent"
        )
    if step == "verified" and not (
        signup.signup_state == SignupWorkflow.SIGNUP_SUBMITTED
        and signup.email_state == SignupWorkflow.EMAIL_VERIFIED
    ):
        return redirect(
            f"{reverse('signup_continue', args=[signup.pk])}?step=pending"
        )
    if step == "review":
        try:
            consent_current = _consent_is_current(
                signup, signup.payload
            )
            incomplete = _first_incomplete_step(signup, signup.payload)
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
                status=503,
            )
        if not consent_current:
            return redirect(
                f"{reverse('signup_continue', args=[signup.pk])}?step=consent"
            )
        if incomplete:
            return redirect(
                f"{reverse('signup_continue', args=[signup.pk])}?step={incomplete}"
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
    if form is None and step == "consent":
        try:
            form, consent_sections, version = _consent_form(signup)
            consent_changed = (
                isinstance(signup.payload.get("consent"), dict)
                and signup.payload["consent"].get("version") != version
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
                status=503,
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
    try:
        review_groups = _review_groups(signup) if step == "review" else []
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
            status=503,
        )
    if step == "consent":
        if (
            not isinstance(form, ConsentSelectionForm)
            or consent_sections is None
        ):
            raise ValidationError(_("Consent information is unavailable."))
        consent_field_groups = [
            {
                "section": section,
                "fields": [
                    (
                        question,
                        form[
                            ConsentSelectionForm.question_field_name(
                                section.code, question.code
                            )
                        ],
                    )
                    for question in section.questions.all().order_by(
                        "position"
                    )
                ],
            }
            for section in consent_sections
        ]
    else:
        consent_field_groups = []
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
            "consent_sections": consent_sections,
            "consent_field_groups": consent_field_groups,
            "consent_changed": consent_changed,
            "review_groups": review_groups,
            "email_sent": email_sent or request.GET.get("sent") == "1",
            "email_already_verified": email_already_verified,
            "email_delivery_error": email_delivery_error,
        },
        status=status,
    )


@require_safe
def continue_signup(request, signup):
    if not _supported_signup(signup):
        return HttpResponse(
            _("Registration is not yet available. Please contact support."),
            status=503,
        )
    if (
        signup.signup_state == SignupWorkflow.SIGNUP_SUBMITTED
        and signup.email_state == SignupWorkflow.EMAIL_VERIFIED
        and (
            signup.initiating_user_id is not None
            or request.GET.get("step")
            not in (*STEP_FORMS, "contact", "consent", "review")
        )
    ):
        return _render_step(request, signup, "verified")
    step = request.GET.get("step")
    if not step:
        if signup.signup_state == SignupWorkflow.SIGNUP_SUBMITTED:
            step = "pending"
        elif signup.current_step == "pending":
            step = "consent"
        else:
            step = signup.current_step or "details"
    return _render_step(request, signup, step)
