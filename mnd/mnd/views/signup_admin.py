import logging

from django import forms
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from rdrf.models.definition.models import Registry
from rdrf.models.workflow_models import SignupWorkflow
from registry.groups.models import WorkingGroup

from mnd.forms.signup import (
    NO_CLINIC_LABEL,
    NO_CLINIC_VALUE,
    PatientDetailsForm,
    cde_choices,
)
from mnd.views.signup import PATIENT_SCHEMA, _consent_version

logger = logging.getLogger("django.security")

PATIENT_FIELDS = (
    ("contact", "given_name", "Given name"),
    ("contact", "surname", "Surname"),
    ("contact", "phone", "Phone"),
    ("details", "dob_day", "Birth day"),
    ("details", "dob_month", "Birth month"),
    ("details", "dob_year", "Birth year"),
    ("details", "postcode", "Postcode"),
    ("details", "sex", "Sex at birth"),
    ("details", "indigenous", "Aboriginal or Torres Strait Islander"),
    ("diagnosis", "diagnosis_day", "Diagnosis day"),
    ("diagnosis", "diagnosis_month", "Diagnosis month"),
    ("diagnosis", "diagnosis_year", "Diagnosis year"),
    ("diagnosis", "diagnosis_type", "Diagnosis / MND type"),
    ("diagnosis", "diagnosis_other", "Diagnosis: other"),
    ("diagnosis", "onset_day", "Symptom onset day"),
    ("diagnosis", "onset_month", "Symptom onset month"),
    ("diagnosis", "onset_year", "Symptom onset year"),
    ("diagnosis", "onset_site", "Symptom onset region"),
    ("diagnosis", "onset_other", "Symptom onset: other"),
    ("clinic", "clinics", "Clinics"),
    ("clinic", "other_option", "Other clinic option"),
    ("clinic", "physician", "Current physician"),
)


class SignupEmailSearchForm(forms.Form):
    email = forms.CharField(
        label="Search by email",
        required=False,
        max_length=254,
        widget=forms.TextInput(
            attrs={
                "id": "searchbar",
                "size": "40",
                "placeholder": "Email address",
                "autocomplete": "off",
            }
        ),
    )


def _audit_access(user, outcome):
    if user.is_authenticated:
        LogEntry.objects.create(
            user_id=user.pk,
            object_id="mnd:in-progress-signups",
            object_repr="MiNDAUS in-progress signups (read-only)",
            action_flag=CHANGE,
            change_message=f"Read-only signup list access: {outcome}",
        )
    else:
        logger.warning("Read-only signup list access denied for anonymous user")


def _answer(value, choices=None):
    if value is None or value == "" or value == []:
        return "Not answered"
    if isinstance(value, list):
        if all(isinstance(item, (str, int)) for item in value):
            return ", ".join(_answer(item, choices) for item in value)
        return "Unsupported value"
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        if choices is not None:
            return choices.get(str(value), f"Unrecognised code: {value}")
        return str(value)
    return "Unsupported value"


def _answer_choices(registry):
    choices = {
        ("details", "sex"): dict(PatientDetailsForm.base_fields["sex"].choices),
        ("details", "indigenous"): dict(
            PatientDetailsForm.base_fields["indigenous"].choices
        ),
    }
    for field, code in (
        ("diagnosis_type", "MNDDiagnosis"),
        ("onset_site", "mndregionbegan"),
    ):
        try:
            choices[("diagnosis", field)] = dict(cde_choices(code))
        except ValidationError:
            choices[("diagnosis", field)] = {}
    choices[("diagnosis", "diagnosis_type")]["__other__"] = "Other"
    groups = {
        str(pk): name
        for pk, name in WorkingGroup.objects.filter(registry=registry)
        .order_by()
        .values_list("pk", "name")
    }
    choices[("clinic", "clinics")] = {**groups, NO_CLINIC_VALUE: NO_CLINIC_LABEL}
    choices[("clinic", "other_option")] = {**groups, "none": "Neither"}
    return {
        field: {str(key): str(value) for key, value in values.items()}
        for field, values in choices.items()
    }


def _consent_summary(payload, sections, version):
    consent = payload.get("consent")
    if consent is None:
        return "Not recorded"
    if not isinstance(consent, dict) or not isinstance(
        consent.get("answers"), dict
    ):
        return "Unsupported consent data"
    answers = consent["answers"]
    expected = {
        section.code: {question.code for question in section.questions.all()}
        for section in sections
    }
    if not sections or not any(expected.values()):
        return "Consent configuration unavailable"
    if any(not isinstance(value, dict) for value in answers.values()):
        return "Unsupported consent data"
    values = [
        value
        for section_answers in answers.values()
        for value in section_answers.values()
    ]
    if any(type(value) is not bool for value in values):
        return "Unsupported consent data"
    affirmative = sum(value is True for value in values)
    missing = sum(
        len(questions - set(answers.get(section, {})))
        for section, questions in expected.items()
    )
    extras = any(
        section not in expected or set(section_answers) - expected[section]
        for section, section_answers in answers.items()
    )
    status = []
    if consent.get("version") != version or extras:
        status.append("definition changed or unsupported choices")
    if missing:
        status.append(f"{missing} missing")
    if not status:
        status.append("choices recorded for current definition")
    return f"{affirmative} affirmative; {', '.join(status)}"


def _signup_row(signup, sections, version, choices):
    row = {"signup": signup, "answers": [], "consent": "Unsupported schema"}
    if signup.payload_schema != PATIENT_SCHEMA or not isinstance(
        signup.payload, dict
    ):
        return row
    payload = signup.payload
    for section, field, label in PATIENT_FIELDS:
        values = payload.get(section, {})
        value = values.get(field) if isinstance(values, dict) else {}
        row["answers"].append(
            (label, _answer(value, choices.get((section, field))))
        )
    allowed = {"consent"}
    for section, field, _ in PATIENT_FIELDS:
        allowed.add(section)
    row["unsupported_data"] = bool(set(payload) - allowed) or any(
        not isinstance(payload.get(section, {}), dict)
        or bool(
            set(payload.get(section, {}))
            - {
                field
                for field_section, field, _ in PATIENT_FIELDS
                if field_section == section
            }
        )
        for section in allowed - {"consent"}
    )
    row["consent"] = _consent_summary(payload, sections, version)
    return row


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
@csrf_protect
@sensitive_post_parameters("email")
def in_progress_signups(request):
    user = request.user
    permitted = (
        user.is_authenticated
        and user.is_active
        and user.is_staff
        and user.is_superuser
    )
    _audit_access(user, "allowed" if permitted else "denied")
    if not permitted:
        return redirect_to_login(reverse("admin:index"), reverse("admin:login"))

    search_form = SignupEmailSearchForm(
        request.POST if request.method == "POST" else None
    )
    if request.method == "POST" and not search_form.is_valid():
        return render(
            request,
            "signup/admin_in_progress.html",
            {"search_form": search_form},
            status=400,
        )
    email = search_form.cleaned_data["email"] if search_form.is_bound else ""

    registry = Registry.objects.filter(code="mnd").first()
    sections = (
        list(
            registry.consent_sections.prefetch_related("questions")
            .all()
            .order_by("code")
        )
        if registry
        else []
    )
    version = _consent_version(sections) if sections else None
    choices = _answer_choices(registry) if registry else {}
    signups = SignupWorkflow.objects.filter(
        registry__code="mnd",
        signup_state__in=(
            SignupWorkflow.SIGNUP_DRAFT,
            SignupWorkflow.SIGNUP_SUBMITTED,
            SignupWorkflow.SIGNUP_FINALISING,
        ),
    ).order_by("-updated_at", "-id")
    if email:
        signups = signups.filter(contact_email__icontains=email)
    page_number = (
        request.POST.get("page")
        if search_form.is_bound
        else request.GET.get("page")
    )
    page = Paginator(signups, 25).get_page(page_number)
    return render(
        request,
        "signup/admin_in_progress.html",
        {
            "page": page,
            "search_form": search_form,
            "rows": [
                _signup_row(signup, sections, version, choices)
                for signup in page
            ],
        },
    )
