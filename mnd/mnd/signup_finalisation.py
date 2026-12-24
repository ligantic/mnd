from datetime import date

from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from rdrf.events.events import EventType
from rdrf.models.definition.models import (
    ClinicalData,
    ContextFormGroup,
    RDRFContext,
)
from rdrf.models.workflow_models import SignupWorkflow
from rdrf.services.io.notifications.email_notification import (
    process_notification,
)
from rdrf.services.signup import transition_signup
from registry.groups import GROUPS
from registry.groups.models import WorkingGroup
from registry.patients.models import AddressType, Patient, PatientAddress
from registry.patients.patient_stage_flows import get_registry_stage_flow

from mnd.forms.signup import (
    NO_CLINIC_LABEL,
    NO_CLINIC_VALUE,
    SIGNUP_SEX_ANOTHER_TERM,
    SIGNUP_SEX_LEGACY_INDETERMINATE,
    MNDDetailsForm,
    PatientDetailsForm,
)

REPORT_CONTEXT = "SignupResponsesCFG"
REPORT_FORM = "mndSignupResponsesForm"
REPORT_SECTION = "mndSignupResponsesSection"
REPORT_FORM_GROUP = "Signup Responses Superuser Only"
REPORT_CDES = (
    "mndSignupGivenName",
    "mndSignupSurname",
    "mndSignupEmail",
    "mndSignupPhone",
    "mndSignupDateOfBirth",
    "mndSignupSex",
    "mndSignupPostcode",
    "mndSignupIndigenous",
    "mndSignupDiagnosisDay",
    "mndSignupDiagnosisMonth",
    "mndSignupDiagnosisYear",
    "mndSignupDiagnosisType",
    "mndSignupDiagnosisOther",
    "mndSignupOnsetDay",
    "mndSignupOnsetMonth",
    "mndSignupOnsetYear",
    "mndSignupOnsetSite",
    "mndSignupOnsetOther",
    "mndSignupClinics",
    "mndSignupOtherOption",
    "mndSignupPhysician",
    "mndSignupRevision",
    "mndSignupEmailVerified",
)


def create_patient_records(signup, account):
    """Create patient records for a validated, newly created account."""
    if Patient.objects.really_all().filter(user=account).exists():
        raise ValidationError("This account already has a patient record.")

    registry = signup.registry
    contact = signup.payload["contact"]
    details = signup.payload["details"]
    clinic = signup.payload.get("clinic", {})
    consent = signup.payload["consent"]["answers"]

    patient_group = Group.objects.get(name__iexact=GROUPS.PATIENT)
    unallocated = WorkingGroup.objects.get_unallocated(registry)
    account.registry.add(registry)
    account.groups.add(patient_group)
    account.working_groups.set([unallocated])

    patient = Patient.objects.create(
        consent=True,
        given_names=contact["given_name"],
        family_name=contact["surname"],
        email=signup.contact_email,
        date_of_birth=date(
            details["dob_year"], details["dob_month"], details["dob_day"]
        ),
        sex=(
            SIGNUP_SEX_LEGACY_INDETERMINATE
            if details["sex"] == SIGNUP_SEX_ANOTHER_TERM
            else details["sex"]
        ),
        user=account,
    )
    patient.rdrf_registry.add(registry)
    patient.working_groups.add(unallocated)
    group_ids = [
        group_id
        for group_id in clinic.get("clinics", [])
        if group_id != NO_CLINIC_VALUE
    ]
    other_option = clinic.get("other_option")
    if other_option and other_option != "none":
        group_ids.append(other_option)
    if group_ids:
        groups = list(
            WorkingGroup.objects.filter(registry=registry, pk__in=group_ids)
        )
        if len(groups) != len(set(group_ids)):
            raise ValidationError("Signup working groups are unavailable.")
        patient.working_groups.add(*groups)
    if details["postcode"]:
        PatientAddress.objects.create(
            patient=patient,
            address_type=AddressType.objects.get(type="Home"),
            address="",
            suburb="",
            country="AU",
            state="",
            postcode=details["postcode"],
        )

    for section in registry.consent_sections.prefetch_related("questions").all():
        section_answers = consent[section.code]
        for question in section.questions.all():
            patient.set_consent(question, section_answers[question.code])
    get_registry_stage_flow(registry).handle(patient)
    patient.save()
    context_group = ContextFormGroup.objects.get(
        registry=registry, code=REPORT_CONTEXT, context_type="F"
    )
    forms = context_group.forms
    if len(forms) != 1 or forms[0].name != REPORT_FORM:
        raise ValidationError("Signup reporting form configuration is invalid.")
    if (
        set(forms[0].groups_allowed.values_list("name", flat=True))
        != {REPORT_FORM_GROUP}
        or Group.objects.get(name=REPORT_FORM_GROUP).user_set.exists()
    ):
        raise ValidationError("Signup reporting form access is misconfigured.")
    sections = forms[0].section_models
    if (
        len(sections) != 1
        or sections[0].code != REPORT_SECTION
        or tuple(cde.code for cde in sections[0].cde_models) != REPORT_CDES
    ):
        raise ValidationError("Signup reporting field configuration is invalid.")
    RDRFContext.objects.get_or_create(
        registry=registry,
        content_type=ContentType.objects.get_for_model(patient),
        object_id=patient.pk,
        context_form_group=context_group,
        defaults={"display_name": context_group.name},
    )
    transaction.on_commit(
        lambda: process_notification(
            registry.code,
            EventType.NEW_PATIENT_USER_REGISTERED,
            {"patient": patient},
            excluded_recipients=(patient.user.email,),
        )
    )
    return patient


def _choice_label(value, choices):
    if value in ("", None):
        return ""
    labels = {str(code): str(label) for code, label in choices}
    if str(value) not in labels:
        raise ValidationError("Signup reporting choice is unavailable.")
    return labels[str(value)]


def _report_data(signup):
    contact = signup.payload["contact"]
    details = signup.payload["details"]
    diagnosis = signup.payload["diagnosis"]
    clinic = signup.payload.get("clinic", {})
    diagnosis_form = MNDDetailsForm()
    clinic_ids = clinic.get("clinics") or []
    other_id = clinic.get("other_option", "")
    group_ids = [
        group_id for group_id in clinic_ids if group_id != NO_CLINIC_VALUE
    ]
    if other_id and other_id != "none":
        group_ids.append(other_id)
    groups = {
        str(group.pk): group.display_name
        for group in WorkingGroup.objects.filter(
            registry=signup.registry, pk__in=group_ids
        )
    }
    if set(group_ids) != set(groups):
        raise ValidationError("Signup reporting working groups are unavailable.")
    other_label = (
        "Neither" if other_id == "none" else groups[other_id] if other_id else ""
    )
    return {
        "mndSignupGivenName": contact["given_name"],
        "mndSignupSurname": contact["surname"],
        "mndSignupEmail": signup.contact_email,
        "mndSignupPhone": contact.get("phone", ""),
        "mndSignupDateOfBirth": date(
            details["dob_year"], details["dob_month"], details["dob_day"]
        ).isoformat(),
        "mndSignupSex": _choice_label(
            details["sex"], PatientDetailsForm.base_fields["sex"].choices
        ),
        "mndSignupPostcode": details.get("postcode", ""),
        "mndSignupIndigenous": _choice_label(
            details["indigenous"],
            PatientDetailsForm.base_fields["indigenous"].choices,
        ),
        "mndSignupDiagnosisDay": diagnosis.get("diagnosis_day"),
        "mndSignupDiagnosisMonth": diagnosis.get("diagnosis_month"),
        "mndSignupDiagnosisYear": diagnosis.get("diagnosis_year"),
        "mndSignupDiagnosisType": _choice_label(
            diagnosis.get("diagnosis_type"),
            diagnosis_form.fields["diagnosis_type"].choices,
        ),
        "mndSignupDiagnosisOther": diagnosis.get("diagnosis_other", ""),
        "mndSignupOnsetDay": diagnosis.get("onset_day"),
        "mndSignupOnsetMonth": diagnosis.get("onset_month"),
        "mndSignupOnsetYear": diagnosis.get("onset_year"),
        "mndSignupOnsetSite": _choice_label(
            diagnosis.get("onset_site"),
            diagnosis_form.fields["onset_site"].choices,
        ),
        "mndSignupOnsetOther": diagnosis.get("onset_other", ""),
        "mndSignupClinics": "; ".join(
            str(NO_CLINIC_LABEL)
            if group_id == NO_CLINIC_VALUE
            else groups[group_id]
            for group_id in clinic_ids
        ),
        "mndSignupOtherOption": other_label,
        "mndSignupPhysician": clinic.get("physician", ""),
        "mndSignupRevision": signup.accepted_revision,
        "mndSignupEmailVerified": (
            signup.email_state == SignupWorkflow.EMAIL_VERIFIED
        ),
    }


def finish_signup_reporting(signup_id):
    with transaction.atomic(using="default"):
        signup = (
            SignupWorkflow.objects.select_for_update()
            .select_related("registry")
            .get(pk=signup_id)
        )
        if (
            signup.registry.code != "mnd"
            or signup.initiating_role != SignupWorkflow.ROLE_PATIENT
            or signup.payload_schema != "mnd.patient.v1"
            or signup.signup_state not in (
                SignupWorkflow.SIGNUP_FINALISING,
                SignupWorkflow.SIGNUP_COMPLETE,
            )
            or signup.email_state != SignupWorkflow.EMAIL_VERIFIED
            or signup.accepted_revision != signup.revision
            or not signup.patient_user_id
            or signup.patient_user_id != signup.initiating_user_id
        ):
            raise ValidationError("Signup is not ready for reporting.")
        completed = signup.signup_state == SignupWorkflow.SIGNUP_COMPLETE
        if completed and signup.finalisation_state != SignupWorkflow.FINALISATION_COMPLETE:
            raise ValidationError("Signup completion state is invalid.")
        patient = Patient.objects.get(user=signup.patient_user)
        context = RDRFContext.objects.get_for_patient(patient, signup.registry).get(
            context_form_group__code=REPORT_CONTEXT
        )
        values = _report_data(signup)
        forms = [{
            "name": REPORT_FORM,
            "sections": [{
                "code": REPORT_SECTION,
                "allow_multiple": False,
                "cdes": [
                    {"code": code, "value": value}
                    for code, value in values.items()
                ],
            }],
        }]
        with transaction.atomic(using="clinical"):
            records = list(
                ClinicalData.objects.select_for_update().filter(
                    registry_code=signup.registry.code,
                    collection="cdes",
                    django_model="Patient",
                    django_id=patient.pk,
                    context_id=context.pk,
                )[:2]
            )
            if len(records) > 1:
                raise ValidationError("Duplicate signup reporting records found.")
            record = records[0] if records else None
            if record:
                if record.data.get("forms") != forms:
                    raise ValidationError("Signup reporting data conflicts.")
                histories = list(
                    ClinicalData.objects.filter(
                        registry_code=signup.registry.code,
                        collection="history",
                        django_model="Patient",
                        django_id=patient.pk,
                        context_id=context.pk,
                        data__form_name=REPORT_FORM,
                    )[:2]
                )
                if len(histories) != 1 or histories[0].data.get("record") != record.data:
                    raise ValidationError("Signup reporting history is unavailable.")
            else:
                if completed:
                    raise ValidationError("Completed signup reporting data is unavailable.")
                record = ClinicalData.create(
                    patient,
                    registry_code=signup.registry.code,
                    context_id=context.pk,
                    collection="cdes",
                    data={
                        "context_id": context.pk,
                        "forms": forms,
                    },
                )
                record.save()
                history = ClinicalData.create(
                    patient,
                    registry_code=signup.registry.code,
                    context_id=context.pk,
                    collection="history",
                    data={
                        "context_id": context.pk,
                        "registry_code": signup.registry.code,
                        "record_type": "snapshot",
                        "username": None,
                        "timestamp": str(timezone.now()),
                        "form_user": None,
                        "form_name": REPORT_FORM,
                        "record": record.data,
                    },
                )
                history.save()
        if completed:
            return
        signup.finalisation_state = SignupWorkflow.FINALISATION_COMPLETE
        signup.finalisation_error = ""
        signup.save(update_fields=["finalisation_state", "finalisation_error", "updated_at"])
        transition_signup(signup, SignupWorkflow.SIGNUP_COMPLETE, actor=signup.patient_user)
