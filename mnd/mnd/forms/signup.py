import calendar
import re
from datetime import date

from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from rdrf.models.definition.models import CommonDataElement
from rdrf.services.signup import normalize_email
from registry.groups.models import WorkingGroup
from registry.patients.models import Patient

SIGNUP_SEX_ANOTHER_TERM = "another_term"
SIGNUP_SEX_LEGACY_INDETERMINATE = "3"
SIGNUP_SEX_CHOICES = (
    *Patient.SEX_CHOICES,
    (SIGNUP_SEX_ANOTHER_TERM, _("Another term")),
)


class DraftForm(forms.Form):
    def __init__(self, *args, partial=False, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.signup_optional = not field.required
            if partial:
                field.required = False
            if not isinstance(
                field.widget, (forms.RadioSelect, forms.CheckboxSelectMultiple)
            ):
                field.widget.attrs["class"] = "form-control mnd-large-control"

    def clean_date_parts(self, prefix, required=False):
        year = self.cleaned_data.get(prefix + "_year")
        month = self.cleaned_data.get(prefix + "_month")
        day = self.cleaned_data.get(prefix + "_day")
        raw_year = self.data.get(prefix + "_year") if self.is_bound else None
        if raw_year and not re.fullmatch(r"[0-9]{4}", str(raw_year)):
            self.add_error(prefix + "_year", _("Enter a four-digit year."))
            year = None
        if required and any(value is None for value in (year, month, day)):
            self.add_error(None, _("Enter a complete date of birth."))
        if day and month and day > calendar.monthrange(year or 2000, month)[1]:
            self.add_error(
                prefix + "_day", _("Enter a valid day for this month.")
            )
        if year and month and day:
            try:
                return date(year, month, day)
            except ValueError:
                self.add_error(None, _("Enter a valid date."))


def year_field(label, required=False):
    return forms.IntegerField(
        label=label,
        min_value=1000,
        max_value=9999,
        required=required,
        widget=forms.NumberInput(attrs={"inputmode": "numeric"}),
    )


def month_field(label):
    return forms.IntegerField(
        label=label,
        min_value=1,
        max_value=12,
        required=False,
        widget=forms.NumberInput(attrs={"inputmode": "numeric"}),
    )


def day_field(label):
    return forms.IntegerField(
        label=label,
        min_value=1,
        max_value=31,
        required=False,
        widget=forms.NumberInput(attrs={"inputmode": "numeric"}),
    )


class PatientDetailsForm(DraftForm):
    dob_day = day_field(_("Day"))
    dob_month = month_field(_("Month"))
    dob_year = year_field(_("Year"))
    postcode = forms.CharField(
        label=_("Postcode"),
        max_length=20,
        widget=forms.TextInput(attrs={"autocomplete": "postal-code"}),
    )
    sex = forms.ChoiceField(
        label=_("Sex at birth"),
        choices=SIGNUP_SEX_CHOICES,
        widget=forms.RadioSelect,
    )
    indigenous = forms.ChoiceField(
        label=_("Are you Aboriginal or Torres Strait Islander?"),
        choices=(
            ("yes", _("Yes")),
            ("no", _("No")),
            ("prefer_not", _("Prefer not to answer")),
        ),
        widget=forms.RadioSelect,
    )

    def __init__(self, *args, partial=False, **kwargs):
        super().__init__(*args, partial=partial, **kwargs)
        self.partial = partial
        selected_sex = (
            self.data.get(self.add_prefix("sex"))
            if self.is_bound
            else self.initial.get("sex")
        )
        # Retain saved legacy answers without offering them on new drafts.
        if selected_sex != SIGNUP_SEX_LEGACY_INDETERMINATE:
            self.fields["sex"].widget.choices = [
                (value, label)
                for value, label in SIGNUP_SEX_CHOICES
                if value != SIGNUP_SEX_LEGACY_INDETERMINATE
            ]
        for name in ("dob_day", "dob_month", "dob_year"):
            self.fields[name].signup_optional = False

    def clean(self):
        cleaned = super().clean()
        dob = self.clean_date_parts("dob", required=not self.partial)
        if dob and dob >= timezone.localdate():
            self.add_error(None, _("Date of birth must be before today."))
        return cleaned


class CarerPatientDetailsForm(PatientDetailsForm):
    given_name = forms.CharField(label=_("Participant given name"), max_length=30)
    surname = forms.CharField(label=_("Participant surname"), max_length=30)
    email = forms.EmailField(label=_("Participant email address"))
    field_order = (
        "given_name",
        "surname",
        "email",
        "dob_day",
        "dob_month",
        "dob_year",
        "postcode",
        "sex",
        "indigenous",
    )

    def __init__(self, *args, carer_email, **kwargs):
        self.carer_email = normalize_email(carer_email)
        super().__init__(*args, **kwargs)

    def clean_email(self):
        email = self.cleaned_data.get("email", "")
        if email and normalize_email(email) == self.carer_email:
            raise ValidationError(
                _("The participant must have a different email address.")
            )
        return normalize_email(email)


def cde_choices(code):
    cde = (
        CommonDataElement.objects.select_related("pv_group")
        .filter(code=code)
        .first()
    )
    if not cde or not cde.pv_group:
        raise ValidationError(
            _("Registration options are unavailable. Please contact support.")
        )
    choices = [(item["code"], item["text"]) for item in cde.pv_group.options]
    if not choices:
        raise ValidationError(
            _("Registration options are unavailable. Please contact support.")
        )
    return choices


class MNDDetailsForm(DraftForm):
    diagnosis_day = day_field(_("Day"))
    diagnosis_month = month_field(_("Month"))
    diagnosis_year = year_field(_("Year"), required=True)
    diagnosis_type = forms.ChoiceField(
        label=_("Diagnosis / MND type"),
        required=False,
        widget=forms.RadioSelect,
    )
    diagnosis_other = forms.CharField(
        label=_("Please specify"),
        max_length=250,
        required=False,
    )
    onset_day = day_field(_("Day"))
    onset_month = month_field(_("Month"))
    onset_year = year_field(_("Year"))
    onset_site = forms.ChoiceField(
        label=_("Region where symptoms began"),
        required=False,
        widget=forms.RadioSelect,
    )
    onset_other = forms.CharField(
        label=_("Please specify"),
        max_length=250,
        required=False,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        diagnosis = cde_choices("MNDDiagnosis")
        if not any(str(label).casefold() == "other" for _, label in diagnosis):
            diagnosis.append(("__other__", _("Other")))
        self.fields["diagnosis_type"].choices = diagnosis
        region_labels = {
            "1Bulbar": _("Bulbar (speech and swallow)"),
            "2Cervical": _("Cervical (hands)"),
            "4Lumbar": _("Lumbar (legs)"),
        }
        self.fields["onset_site"].choices = [
            (code, region_labels.get(code, label))
            for code, label in cde_choices("mndregionbegan")
        ]
        for name in ("diagnosis_type", "onset_site"):
            field = self.fields[name]
            field.signup_other_values = {
                str(code)
                for code, label in field.choices
                if code == "__other__" or str(label).casefold() == "other"
            }

    def clean(self):
        cleaned = super().clean()
        self.clean_date_parts("diagnosis")
        self.clean_date_parts("onset")
        for field, other in (
            ("diagnosis_type", "diagnosis_other"),
            ("onset_site", "onset_other"),
        ):
            if cleaned.get(other):
                if (
                    cleaned.get(field)
                    not in self.fields[field].signup_other_values
                ):
                    self.add_error(
                        other, _("Select Other before specifying a value.")
                    )
        return cleaned


NO_CLINIC_VALUE = "not_attending"
NO_CLINIC_LABEL = _("I do not attend one of these clinics")


class ExclusiveCheckboxSelect(forms.RadioSelect):
    input_type = "checkbox"


class ClinicForm(DraftForm):
    clinics = forms.MultipleChoiceField(
        label=_("MND Clinic"),
        required=True,
        widget=forms.CheckboxSelectMultiple,
        help_text=mark_safe(
            _(
                "<strong>Please select a clinic that you attend or will attend</strong> "
                "AND <strong>Selecting a clinic means that your clinic can view "
                "and collect your clinical information</strong>"
            )
        ),
    )
    other_option = forms.ChoiceField(
        label=_("Other options"),
        required=False,
        widget=ExclusiveCheckboxSelect,
        help_text=_(
            "Select at most one. Uncheck it to choose neither; clinic selections are separate."
        ),
    )
    physician = forms.CharField(
        label=_("Current Specialist"),
        max_length=250,
        required=False,
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
    )

    def __init__(self, *args, registry, **kwargs):
        partial = kwargs.get("partial", False)
        super().__init__(*args, **kwargs)
        self.no_clinic_value = NO_CLINIC_VALUE
        groups = WorkingGroup.objects.filter(registry=registry)
        self.fields["clinics"].choices = [
            (str(group.pk), group.display_name)
            for group in groups.filter(type__name="MND Clinic").order_by("name")
        ]
        if not self.fields["clinics"].choices:
            raise ValidationError(
                _("Clinic options are unavailable. Please contact support.")
            )
        self.fields["clinics"].choices = [
            *self.fields["clinics"].choices,
            (NO_CLINIC_VALUE, NO_CLINIC_LABEL),
        ]
        other_choices = [
            (str(group.pk), group.display_name)
            for group in groups.filter(type__name="Other").order_by("name")
        ]
        other_choices.sort(
            key=lambda choice: choice[1].casefold()
            != "i see an external neurologist"
        )
        self.external_neurologist_value = next(
            (
                value
                for value, label in other_choices
                if label.casefold() == "i see an external neurologist"
            ),
            None,
        )
        selected_other_option = (
            self.data.get("other_option")
            if self.is_bound
            else self.initial.get("other_option")
        )
        self.external_neurologist_selected = (
            self.external_neurologist_value is not None
            and str(selected_other_option) == self.external_neurologist_value
        )
        self.fields["physician"].signup_optional = False
        self.fields["physician"].required = (
            self.external_neurologist_selected and not partial
        )
        self.fields["other_option"].choices = [
            ("none", _("Neither")),
            *other_choices,
        ]
        if len(self.fields["other_option"].choices) == 1:
            raise ValidationError(
                _("Clinic options are unavailable. Please contact support.")
            )

    def clean_clinics(self):
        clinics = self.cleaned_data["clinics"]
        if NO_CLINIC_VALUE in clinics and len(clinics) > 1:
            raise ValidationError(
                _(
                    "Select clinics or indicate that you do not attend one, not both."
                )
            )
        return clinics


class ConsentSelectionForm(forms.Form):
    CONSENT_ALL = "all"
    CONSENT_INDIVIDUAL = "individual"

    mode = forms.ChoiceField(
        label=_("How would you like to decide?"),
        choices=(
            (CONSENT_ALL, _("Consent to all")),
            (CONSENT_INDIVIDUAL, _("Choose individual consents")),
        ),
        required=False,
        widget=forms.RadioSelect,
    )

    def __init__(
        self, *args, sections, initial=None, require_valid=False, **kwargs
    ):
        self.sections = list(sections)
        self.require_valid = require_valid
        super().__init__(*args, initial=initial, **kwargs)
        for section in self.sections:
            for question in section.questions.all().order_by("position"):
                name = self.question_field_name(section.code, question.code)
                self.fields[name] = forms.BooleanField(
                    label=question.question_label,
                    required=False,
                )

    @staticmethod
    def question_field_name(section_code, question_code):
        return f"consent_{section_code}_{question_code}"

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get("mode")
        if self.require_valid and not mode:
            self.add_error("mode", _("Choose a consent option to continue."))
        if mode == self.CONSENT_ALL:
            for section in self.sections:
                for question in section.questions.all():
                    name = self.question_field_name(
                        section.code, question.code
                    )
                    cleaned[name] = True
        if mode and self.require_valid:
            for section in self.sections:
                answers = {
                    question.code: cleaned.get(
                        self.question_field_name(section.code, question.code),
                        False,
                    )
                    for question in section.questions.all()
                }
                if not section.is_valid(answers):
                    self.add_error(
                        None,
                        _(
                            "Review the required choices in %(section)s."
                        )
                        % {"section": section.section_label},
                    )
        return cleaned

    def to_payload(self, version):
        mode = self.cleaned_data.get("mode")
        if not mode:
            return None
        answers = {}
        for section in self.sections:
            answers[section.code] = {
                question.code: bool(
                    self.cleaned_data.get(
                        self.question_field_name(section.code, question.code),
                        False,
                    )
                )
                for question in section.questions.all()
            }
        return {"version": version, "mode": mode, "answers": answers}
