from datetime import date
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.test import (
    Client,
    RequestFactory,
    SimpleTestCase,
    TestCase,
    override_settings,
)
from django.urls import reverse
from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.definition.models import (
    CDEPermittedValue,
    CDEPermittedValueGroup,
    CommonDataElement,
    Registry,
)
from rdrf.models.workflow_models import SignupWorkflow
from rdrf.services.signup import (
    create_signup,
    create_verified_signup_account,
    find_resume_signup,
    issue_resume_token,
)
from registry.groups.models import WorkingGroup, WorkingGroupType

from mnd.forms.signup import ClinicForm, MNDDetailsForm, PatientDetailsForm
from mnd.views.signup import (
    PATIENT_SCHEMA,
    PatientContactForm,
    patient_continue_endpoint,
)


@override_settings(
    SIGNUP_ACCESS_GATE_ENABLED=True,
    ALLOWED_HOSTS=["testserver"],
    RECAPTCHA_SITE_KEY="test-site-key",
    CSRF_FAILURE_VIEW="django.views.csrf.csrf_failure",
)
class PatientSignupTests(TestCase):
    def setUp(self):
        self.registry = Registry.objects.create(code="mnd")
        self.registry.add_feature(RegistryFeatures.SIGNUP)
        self.registry.save()
        self.url = reverse("registration_register", args=["mnd"])
        self.data = {
            "given_name": "Test",
            "surname": "Signup",
            "email": "test@example.com",
            "phone": "",
            "g-recaptcha-response": "test-captcha",
        }

    @patch(
        "mnd.views.signup.validate_recaptcha", return_value={"success": True}
    )
    def test_create_and_resume_patient_draft(self, verify):
        response = self.client.get(self.url)
        self.assertContains(response, "Continue as a participant")
        self.assertContains(response, "Continue as a carer")
        self.assertContains(
            response, "Carer registration is not yet available."
        )
        self.assertContains(
            response, "Submitting answers does not give a carer"
        )
        self.assertContains(response, "mindaus@mndaustralia.org.au")
        self.assertNotContains(response, "Development demonstration only")
        self.assertNotContains(response, "Development only:")
        response = self.client.get(self.url + "?start=1")
        self.assertContains(response, 'data-sitekey="test-site-key"')
        self.assertContains(response, "Phone number (optional)")

        response = self.client.post(self.url, self.data)
        signup = SignupWorkflow.objects.get()
        self.assertRedirects(
            response,
            reverse("signup_continue", args=[signup.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(signup.payload_schema, PATIENT_SCHEMA)
        self.assertEqual(signup.payload["contact"]["given_name"], "Test")
        self.assertEqual(signup.contact_email, "test@example.com")
        self.assertEqual(signup.signup_state, SignupWorkflow.SIGNUP_DRAFT)
        self.assertIsNone(signup.initiating_user)
        self.assertContains(
            self.client.get(response.url), "Participant Details"
        )
        self.assertEqual(Client().get(response.url).status_code, 403)
        verify.assert_called_once_with("test-captcha")

        other = Client()
        token = issue_resume_token(signup)
        link = reverse("signup_resume_link", args=[signup.pk])
        response = other.post(link, {"token": token})
        self.assertRedirects(
            response,
            reverse("signup_continue", args=[signup.pk]),
            fetch_redirect_response=False,
        )
        self.assertContains(
            other.get(reverse("signup_continue", args=[signup.pk])),
            "Participant Details",
        )
        setup = reverse("signup_account_setup", args=[signup.pk])
        self.assertRedirects(
            other.get(setup),
            reverse("signup_continue", args=[signup.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(Client().get(setup).status_code, 403)
        password = "Purple!Door52"
        response = other.post(
            setup, {"new_password1": password, "new_password2": password}
        )
        self.assertEqual(response.status_code, 409)
        signup.refresh_from_db()
        self.assertIsNone(signup.initiating_user)
        self.assertEqual(signup.signup_state, SignupWorkflow.SIGNUP_DRAFT)
        self.assertContains(
            other.post(link, {"token": token}), "could not be used"
        )

    @patch(
        "mnd.views.signup.validate_recaptcha", return_value={"success": False}
    )
    def test_invalid_contact_and_captcha_do_not_create_drafts(self, verify):
        response = self.client.post(self.url, {**self.data, "given_name": ""})
        self.assertContains(response, "This field is required.")
        verify.assert_not_called()
        response = self.client.post(self.url, self.data)
        self.assertContains(response, "reCAPTCHA verification")
        self.assertFalse(SignupWorkflow.objects.exists())

    @patch("mnd.views.signup.validate_recaptcha")
    def test_existing_account_email_cannot_start_a_new_draft(self, verify):
        user = get_user_model().objects.create_user(
            username="existing",
            email="test@example.com",
            password="Test!Pass42",
            is_active=True,
        )
        user.registry.add(self.registry)
        self.client.force_login(user)
        response = self.client.post(
            self.url, {**self.data, "email": "TEST@example.com"}
        )
        self.assertContains(response, "User with this email already exists")
        self.assertFalse(SignupWorkflow.objects.exists())
        verify.assert_not_called()

    @patch(
        "mnd.views.signup.validate_recaptcha", return_value={"success": True}
    )
    def test_existing_user_must_verify_an_earlier_draft_before_linking(
        self, verify
    ):
        self.client.post(self.url, self.data)
        signup = SignupWorkflow.objects.get()
        user = get_user_model().objects.create_user(
            username="existing",
            email="test@example.com",
            password="Test!Pass42",
            is_active=True,
        )
        user.registry.add(self.registry)
        self.client.force_login(user)
        continuation = reverse("signup_continue", args=[signup.pk])
        self.assertEqual(self.client.get(continuation).status_code, 403)
        token = issue_resume_token(signup)
        response = self.client.post(
            reverse("signup_resume_link", args=[signup.pk]), {"token": token}
        )
        self.assertRedirects(
            response, continuation, fetch_redirect_response=False
        )
        signup.refresh_from_db()
        self.assertEqual(signup.initiating_user, user)
        self.assertFalse(signup.restrict_initiator_access)

    def test_embedded_registration_redirects_when_enabled(self):
        response = self.client.get(
            reverse("embedded_registration_register", args=["mnd"])
        )
        self.assertRedirects(response, self.url, fetch_redirect_response=False)

    @patch("mnd.views.signup.EmbeddedRegistrationView.as_view")
    def test_disabled_feature_keeps_legacy_embedded_registration(self, legacy):
        legacy.return_value.return_value = HttpResponse("legacy embedded")
        with override_settings(SIGNUP_ACCESS_GATE_ENABLED=False):
            response = self.client.get(
                reverse("embedded_registration_register", args=["mnd"])
            )
        self.assertContains(response, "legacy embedded")

    @patch("mnd.views.signup.RdrfRegistrationView.as_view")
    def test_disabled_feature_keeps_legacy_registration(self, legacy):
        legacy.return_value.return_value = HttpResponse("legacy")
        with override_settings(SIGNUP_ACCESS_GATE_ENABLED=False):
            self.assertContains(self.client.get(self.url), "legacy")
        self.registry.remove_feature(RegistryFeatures.SIGNUP)
        self.registry.save()
        self.assertContains(self.client.get(self.url), "legacy")
        other = Registry.objects.create(code="other")
        other.add_feature(RegistryFeatures.SIGNUP)
        other.save()
        self.assertContains(
            self.client.get(reverse("registration_register", args=["other"])),
            "legacy",
        )

    def test_start_requires_csrf(self):
        response = Client(enforce_csrf_checks=True).post(self.url, self.data)
        self.assertEqual(response.status_code, 403)

    def test_other_registry_resume_keeps_existing_setup_behavior(self):
        registry = Registry.objects.create(code="other")
        registry.add_feature(RegistryFeatures.SIGNUP)
        registry.save()
        signup = create_signup(
            registry,
            "patient",
            "other@example.com",
            "Example",
            "other.v1",
            original_session_key="original-session",
        )
        response = self.client.post(
            reverse("signup_resume_link", args=[signup.pk]),
            {"token": issue_resume_token(signup)},
        )
        self.assertRedirects(
            response,
            reverse("signup_account_setup", args=[signup.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(
            self.client.get(
                reverse("signup_account_setup", args=[signup.pk])
            ).status_code,
            200,
        )

    @override_settings(SHOW_BANNER=True)
    @patch(
        "mnd.views.signup.validate_recaptcha", return_value={"success": True}
    )
    def test_signup_uses_existing_test_environment_banner(self, verify):
        notice = "This registry is for testing purposes only."
        self.assertContains(self.client.get(self.url), notice, count=1)
        self.assertContains(
            self.client.get(self.url + "?start=1"), notice, count=1
        )
        self.client.post(self.url, self.data)
        signup = SignupWorkflow.objects.get()
        response = self.client.get(reverse("signup_continue", args=[signup.pk]))
        self.assertContains(response, notice, count=1)
        self.assertNotContains(response, "Development only:")

    @patch(
        "mnd.views.signup.validate_recaptcha", return_value={"success": True}
    )
    def test_edit_contact_updates_resume_identity_and_rejects_stale_saves(
        self, verify
    ):
        self.client.post(self.url, self.data)
        signup = SignupWorkflow.objects.get()
        url = reverse("signup_continue", args=[signup.pk])
        self.assertContains(
            self.client.get(url + "?step=contact"), 'value="test@example.com"'
        )
        data = {
            "step": "contact",
            "action": "continue",
            "revision": signup.revision,
            "given_name": "Synthetic",
            "surname": "Changed",
            "email": "new@example.com",
            "phone": "12345",
        }
        self.assertEqual(Client().post(url, data).status_code, 403)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        signup.refresh_from_db()
        self.assertEqual(signup.contact_email, "new@example.com")
        self.assertEqual(signup.contact_surname, "changed")
        self.assertEqual(signup.payload["contact"]["given_name"], "Synthetic")
        self.assertEqual(signup.payload["contact"]["phone"], "12345")
        self.assertEqual(signup.current_step, "details")
        self.assertIsNone(
            find_resume_signup(
                self.registry, "patient", "test@example.com", "Signup"
            )
        )
        self.assertEqual(
            find_resume_signup(
                self.registry, "patient", "new@example.com", "Changed"
            ).pk,
            signup.pk,
        )
        response = self.client.post(url, {**data, "email": "stale@example.com"})
        self.assertEqual(response.status_code, 409)
        signup.refresh_from_db()
        self.assertEqual(signup.contact_email, "new@example.com")

    @patch(
        "mnd.views.signup.validate_recaptcha", return_value={"success": True}
    )
    def test_verified_unlinked_email_change_requires_reverification(
        self, verify
    ):
        self.client.post(self.url, self.data)
        signup = SignupWorkflow.objects.get()
        link = reverse("signup_resume_link", args=[signup.pk])
        resumed = Client()
        resumed.post(link, {"token": issue_resume_token(signup)})
        signup.refresh_from_db()
        self.assertEqual(signup.email_state, SignupWorkflow.EMAIL_VERIFIED)
        old_token = issue_resume_token(signup)
        url = reverse("signup_continue", args=[signup.pk])
        response = resumed.post(
            url,
            {
                "step": "contact",
                "action": "save",
                "revision": signup.revision,
                "given_name": "Test",
                "surname": "Signup",
                "email": "new@example.com",
                "phone": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        signup.refresh_from_db()
        self.assertEqual(signup.email_state, SignupWorkflow.EMAIL_UNVERIFIED)
        self.assertEqual(signup.contact_email, "new@example.com")
        self.assertContains(
            Client().post(link, {"token": old_token}),
            "This link could not be used.",
        )
        self.assertEqual(
            resumed.get(
                reverse("signup_account_setup", args=[signup.pk])
            ).status_code,
            403,
        )

    @patch(
        "mnd.views.signup.validate_recaptcha", return_value={"success": True}
    )
    def test_surname_change_revokes_existing_resume_links(self, verify):
        self.client.post(self.url, self.data)
        signup = SignupWorkflow.objects.get()
        token = issue_resume_token(signup)
        url = reverse("signup_continue", args=[signup.pk])
        response = self.client.post(
            url,
            {
                "step": "contact",
                "action": "save",
                "revision": signup.revision,
                "given_name": "Test",
                "surname": "Changed",
                "email": "test@example.com",
                "phone": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        link = reverse("signup_resume_link", args=[signup.pk])
        self.assertContains(
            Client().post(link, {"token": token}),
            "This link could not be used.",
        )
        signup.refresh_from_db()
        self.assertEqual(signup.contact_surname, "changed")
        self.assertIsNone(
            find_resume_signup(
                self.registry, "patient", "test@example.com", "Signup"
            )
        )
        self.assertEqual(
            find_resume_signup(
                self.registry, "patient", "test@example.com", "Changed"
            ).pk,
            signup.pk,
        )

    @patch(
        "mnd.views.signup.validate_recaptcha", return_value={"success": True}
    )
    def test_linked_contact_is_locked_and_duplicate_email_is_rejected(
        self, verify
    ):
        self.client.post(self.url, self.data)
        signup = SignupWorkflow.objects.get()
        url = reverse("signup_continue", args=[signup.pk])
        get_user_model().objects.create_user(
            username="existing",
            email="used@example.com",
            password="Test!Pass42",
        )
        data = {
            "step": "contact",
            "action": "continue",
            "revision": signup.revision,
            "given_name": "Test",
            "surname": "Signup",
            "email": "USED@example.com",
            "phone": "",
        }
        self.assertContains(
            self.client.post(url, data), "User with this email already exists"
        )
        signup.refresh_from_db()
        self.assertEqual(signup.contact_email, "test@example.com")
        resumed = Client()
        resumed.post(
            reverse("signup_resume_link", args=[signup.pk]),
            {"token": issue_resume_token(signup)},
        )
        create_verified_signup_account(
            signup,
            resumed.session.session_key,
            AnonymousUser(),
            "Purple!Door52",
        )
        signup.refresh_from_db()
        self.assertTrue(
            resumed.login(username="test@example.com", password="Purple!Door52")
        )
        self.assertContains(
            resumed.get(url + "?step=contact"), "Contact information is locked"
        )
        response = resumed.post(url, {**data, "email": "new@example.com"})
        self.assertEqual(response.status_code, 409)
        signup.refresh_from_db()
        self.assertEqual(signup.contact_email, "test@example.com")

    @patch(
        "mnd.views.signup.validate_recaptcha", return_value={"success": True}
    )
    def test_patient_steps_verified_resume_and_conflict(self, verify):
        for code, option in (
            ("MNDDiagnosis", "Synthetic diagnosis"),
            ("mndregionbegan", "Synthetic region"),
        ):
            group = CDEPermittedValueGroup.objects.create(code=code)
            CDEPermittedValue.objects.create(
                pv_group=group, code="synthetic", value=option, position=1
            )
            CommonDataElement.objects.create(
                code=code, name=code, abbreviated_name=code, pv_group=group
            )
        clinic_type = WorkingGroupType.objects.create(name="MND Clinic")
        other_type = WorkingGroupType.objects.create(name="Other")
        clinic = WorkingGroup.objects.create(
            name="Synthetic clinic", type=clinic_type, registry=self.registry
        )
        other = WorkingGroup.objects.create(
            name="Synthetic other", type=other_type, registry=self.registry
        )
        self.client.post(self.url, self.data)
        signup = SignupWorkflow.objects.get()
        url = reverse("signup_continue", args=[signup.pk])
        self.assertContains(self.client.get(url), "Participant Details")
        response = self.client.post(
            url,
            {
                "step": "details",
                "action": "continue",
                "revision": signup.revision,
                "dob_day": "29",
                "dob_month": "2",
                "dob_year": "2000",
                "sex": "2",
                "postcode": "4000",
                "indigenous": "prefer_not",
            },
        )
        self.assertEqual(response.status_code, 302)
        signup.refresh_from_db()
        self.assertContains(
            self.client.get(url + "?step=diagnosis"), "Synthetic diagnosis"
        )
        response = self.client.post(
            url,
            {
                "step": "diagnosis",
                "action": "continue",
                "revision": signup.revision,
                "diagnosis_year": "2020",
                "diagnosis_type": "synthetic",
            },
        )
        self.assertEqual(response.status_code, 302)
        signup.refresh_from_db()
        self.assertIsNone(signup.payload["diagnosis"]["diagnosis_month"])
        revision = signup.revision
        self.assertContains(
            self.client.get(url + "?step=clinic"), "Synthetic clinic"
        )
        clinic_data = {
            "step": "clinic",
            "action": "continue",
            "revision": revision,
            "clinics": [str(clinic.pk)],
            "other_option": str(other.pk),
            "physician": "Synthetic physician",
        }
        stranger = Client()
        self.assertEqual(stranger.post(url, clinic_data).status_code, 403)
        token = issue_resume_token(signup)
        response = stranger.post(
            reverse("signup_resume_link", args=[signup.pk]), {"token": token}
        )
        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.assertContains(stranger.get(url), "Synthetic clinic")
        self.assertEqual(self.client.post(url, clinic_data).status_code, 403)
        invalid = stranger.post(url, {**clinic_data, "clinics": ["999999"]})
        self.assertContains(invalid, "Select a valid choice")
        signup.refresh_from_db()
        self.assertEqual(signup.revision, revision)
        self.assertEqual(stranger.post(url, clinic_data).status_code, 302)
        signup.refresh_from_db()
        self.assertEqual(signup.payload["clinic"]["clinics"], [str(clinic.pk)])
        self.assertEqual(
            signup.payload["clinic"]["other_option"], str(other.pk)
        )
        self.assertEqual(signup.current_step, "pending")
        self.assertEqual(signup.signup_state, SignupWorkflow.SIGNUP_DRAFT)
        self.assertContains(
            stranger.get(url), "no clinical record has been created"
        )
        self.assertEqual(stranger.post(url, clinic_data).status_code, 409)


class PatientDraftValidationTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.signup = SimpleNamespace(
            pk=uuid4(),
            registry=SimpleNamespace(code="mnd"),
            initiating_role=SignupWorkflow.ROLE_PATIENT,
            payload_schema=PATIENT_SCHEMA,
            signup_state=SignupWorkflow.SIGNUP_DRAFT,
            payload={
                "contact": {
                    "given_name": "Test",
                    "surname": "Person",
                    "phone": "",
                }
            },
            contact_email="test@example.com",
            revision=1,
            current_step="",
        )

    def request(self, data):
        request = self.factory.post("/signup/continue/", data)
        request._dont_enforce_csrf_checks = True
        request.user = AnonymousUser()
        request.session = SimpleNamespace(session_key="synthetic-session")
        return request

    @override_settings(
        TEMPLATES=[
            {
                "BACKEND": "django.template.backends.django.DjangoTemplates",
                "OPTIONS": {
                    "loaders": [
                        (
                            "django.template.loaders.locmem.Loader",
                            {
                                "signup/patient_base.html": (
                                    "{% block extrahead %}{% endblock %}"
                                    "{% block signup_content %}{% endblock %}"
                                )
                            },
                        ),
                        "django.template.loaders.app_directories.Loader",
                    ]
                },
            }
        ]
    )
    @patch("mnd.forms.signup.WorkingGroup.objects")
    @patch("mnd.forms.signup.cde_choices")
    def test_optional_labels_remain_accurate_on_partial_save_errors(
        self, choices, groups
    ):
        choices.return_value = [
            ("synthetic", "Synthetic option"),
            ("registry_other", "Other"),
        ]
        groups.filter.return_value.filter.return_value.order_by.return_value = [
            SimpleNamespace(pk=11, display_name="Synthetic option")
        ]
        for step, form in (
            ("details", PatientDetailsForm({"dob_day": "99"}, partial=True)),
            (
                "diagnosis",
                MNDDetailsForm({"diagnosis_year": "12"}, partial=True),
            ),
            ("clinic", ClinicForm({}, registry=self.signup.registry)),
            ("contact", PatientContactForm()),
        ):
            with self.subTest(step=step):
                if step in ("details", "diagnosis"):
                    self.assertFalse(form.is_valid())
                html = render_to_string(
                    "signup/patient_continue.html",
                    {
                        "signup": self.signup,
                        "registry_code": "mnd",
                        "step": step,
                        "form": form,
                    },
                    request=self.request({}),
                )
                if step == "details":
                    self.assertIn(">Date of Birth</legend>", html)
                    self.assertIn(">Postcode</label>", html)
                    self.assertNotIn(">Day (optional)</label>", html)
                    self.assertIn('class="mnd-demographic-fields"', html)
                    self.assertIn('class="mnd-postcode-field"', html)
                elif step == "diagnosis":
                    self.assertIn(">Day (optional)</label>", html)
                    self.assertIn(">Year</label>", html)
                    self.assertIn("Diagnosis / MND type (optional)", html)
                    self.assertNotIn("(optional) (optional)", html)
                    self.assertEqual(html.count(" data-signup-other>"), 2)
                    self.assertIn(
                        'data-signup-other-for="diagnosis_type"', html
                    )
                    self.assertIn('data-signup-other-for="onset_site"', html)
                    self.assertIn("js/signup-patient-details.js", html)
                elif step == "clinic":
                    self.assertIn("MND Clinic (optional)", html)
                    self.assertIn("Other options (optional)", html)
                    self.assertIn("Current Physician (optional)", html)
                    self.assertIn('type="checkbox" name="other_option"', html)
                    self.assertNotIn(">Not answered</span>", html)
                    self.assertNotIn(">Neither</span>", html)
                    self.assertIn("js/signup-clinic.js", html)
                    self.assertIn("mnd-clinic-options", html)
                else:
                    self.assertIn(">Given name</label>", html)
                    self.assertIn(">Phone number (optional)</label>", html)
                    self.assertIn('class="mnd-contact-fields"', html)
        html = render_to_string(
            "signup/patient_continue.html",
            {
                "signup": self.signup,
                "registry_code": "mnd",
                "step": "clinic",
                "form": ClinicForm(
                    initial={"other_option": "none"},
                    registry=self.signup.registry,
                ),
            },
            request=self.request({}),
        )
        self.assertNotIn('value="none"', html)
        self.assertNotIn(" checked", html)
        html = render_to_string(
            "signup/patient_continue.html",
            {
                "signup": self.signup,
                "registry_code": "mnd",
                "step": "clinic",
                "form": ClinicForm(
                    initial={"other_option": "11"},
                    registry=self.signup.registry,
                ),
            },
            request=self.request({}),
        )
        self.assertRegex(
            html,
            r'<input type="checkbox" name="other_option" value="11"[^>]* checked',
        )
        html = render_to_string(
            "signup/patient_start.html",
            {
                "form": PatientContactForm(),
                "show_contact": True,
                "registry_code": "mnd",
            },
            request=self.request({}),
        )
        self.assertIn(">Given name</label>", html)
        self.assertIn(">Phone number (optional)</label>", html)
        self.assertIn('class="mnd-contact-fields"', html)

    @patch("mnd.views.signup.get_user_model")
    def test_duplicate_email_is_checked_only_for_new_drafts(self, get_user):
        user_model = get_user.return_value
        user_model.USERNAME_FIELD = "username"
        user_model.objects.filter.return_value.exists.return_value = True
        data = {
            "given_name": "Test",
            "surname": "Person",
            "email": "TEST@example.com",
            "phone": "",
        }
        form = PatientContactForm(data, check_existing=True)
        self.assertFalse(form.is_valid())
        self.assertIn("email", form.errors)
        user_model.objects.filter.reset_mock()
        form = PatientContactForm(data)
        self.assertTrue(form.is_valid(), form.errors)
        user_model.objects.filter.assert_not_called()

    def test_details_require_complete_valid_birth_date_and_sex(self):
        form = PatientDetailsForm(
            {"dob_day": "29", "dob_month": "2", "dob_year": "2001"}
        )
        self.assertFalse(form.is_valid())
        self.assertIn("dob_day", form.errors)
        self.assertIn("sex", form.errors)
        form = PatientDetailsForm(
            {
                "dob_day": "29",
                "dob_month": "2",
                "dob_year": "2000",
                "sex": "3",
                "postcode": "4000",
                "indigenous": "prefer_not",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["indigenous"], "prefer_not")
        self.assertFalse(PatientDetailsForm({"sex": "Another term"}).is_valid())

    def test_postcode_and_indigenous_choice_required_to_continue(self):
        data = {
            "dob_day": "1",
            "dob_month": "1",
            "dob_year": "2000",
            "sex": "2",
        }
        form = PatientDetailsForm(data)
        self.assertFalse(form.is_valid())
        self.assertIn("postcode", form.errors)
        self.assertIn("indigenous", form.errors)
        partial = PatientDetailsForm(data, partial=True)
        self.assertTrue(partial.is_valid(), partial.errors)
        self.assertEqual(partial.cleaned_data["postcode"], "")
        self.assertEqual(partial.cleaned_data["indigenous"], "")
        for value in ("yes", "no", "prefer_not"):
            with self.subTest(value=value):
                answered = PatientDetailsForm(
                    {**data, "postcode": "4000", "indigenous": value}
                )
                self.assertTrue(answered.is_valid(), answered.errors)
        self.assertEqual(
            [option.choice_label for option in form["indigenous"]],
            ["Yes", "No", "Prefer not to answer"],
        )

    @patch("django.utils.timezone.localdate", return_value=date(2025, 1, 1))
    def test_birth_date_must_be_before_today_including_partial_saves(
        self, today
    ):
        for day, month, year, valid in (
            (31, 12, 2024, True),
            (1, 1, 2025, False),
            (2, 1, 2025, False),
        ):
            for partial in (False, True):
                with self.subTest(
                    day=day, month=month, year=year, partial=partial
                ):
                    form = PatientDetailsForm(
                        {
                            "dob_day": day,
                            "dob_month": month,
                            "dob_year": year,
                            "sex": "2",
                            "postcode": "4000",
                            "indigenous": "no",
                        },
                        partial=partial,
                    )
                    self.assertEqual(form.is_valid(), valid, form.errors)
                    if not valid:
                        self.assertIn(
                            "Date of birth must be before today.",
                            form.non_field_errors(),
                        )
        self.assertTrue(
            PatientDetailsForm({"dob_year": 2025}, partial=True).is_valid()
        )

    @patch("mnd.forms.signup.cde_choices")
    def test_diagnosis_and_region_choices_use_registry_values_and_mockup_text(
        self, choices
    ):
        choices.side_effect = lambda code: {
            "MNDDiagnosis": [("dx1", "Registry diagnosis")],
            "mndregionbegan": [
                ("1Bulbar", "Bulbar"),
                ("2Cervical", "Cervical"),
                ("3ChestAb", "Chest/ Abdomen"),
                ("4Lumbar", "Lumbar"),
                ("5Other", "Other"),
                ("new", "New registry option"),
            ],
        }[code]
        form = MNDDetailsForm(initial={"diagnosis_type": "", "onset_site": ""})
        self.assertEqual(
            list(form.fields["diagnosis_type"].choices),
            [("dx1", "Registry diagnosis"), ("__other__", "Other")],
        )
        self.assertEqual(
            list(form.fields["onset_site"].choices),
            [
                ("1Bulbar", "Bulbar (speech and swallow)"),
                ("2Cervical", "Cervical (hands)"),
                ("3ChestAb", "Chest/ Abdomen"),
                ("4Lumbar", "Lumbar (legs)"),
                ("5Other", "Other"),
                ("new", "New registry option"),
            ],
        )
        for field in ("diagnosis_type", "onset_site"):
            self.assertFalse(
                any(option.data["selected"] for option in form[field])
            )
        self.assertEqual(
            form.fields["diagnosis_type"].signup_other_values, {"__other__"}
        )
        self.assertEqual(
            form.fields["onset_site"].signup_other_values, {"5Other"}
        )
        for values in (
            {"diagnosis_type": "", "onset_site": ""},
            {"diagnosis_type": "dx1", "onset_site": "1Bulbar"},
            {
                "diagnosis_type": "__other__",
                "diagnosis_other": "Synthetic detail",
            },
            {"onset_site": "5Other", "onset_other": "Synthetic detail"},
        ):
            with self.subTest(values=values):
                bound = MNDDetailsForm({"diagnosis_year": "2020", **values})
                self.assertTrue(bound.is_valid(), bound.errors)
                self.assertEqual(
                    bound.cleaned_data["onset_site"],
                    values.get("onset_site", ""),
                )
        invalid = MNDDetailsForm(
            {
                "diagnosis_year": "2020",
                "diagnosis_type": "dx1",
                "diagnosis_other": "Synthetic detail",
                "onset_site": "1Bulbar",
                "onset_other": "Synthetic detail",
            }
        )
        self.assertFalse(invalid.is_valid())
        self.assertIn("diagnosis_other", invalid.errors)
        self.assertIn("onset_other", invalid.errors)

    @patch("mnd.forms.signup.cde_choices")
    def test_partial_diagnosis_dates_and_dynamic_choices(self, choices):
        choices.side_effect = lambda code: {
            "MNDDiagnosis": [("dx1", "Registry diagnosis")],
            "mndregionbegan": [
                ("site1", "Registry region"),
                ("other", "Other"),
            ],
        }[code]
        form = MNDDetailsForm(
            {"diagnosis_year": "2020", "diagnosis_type": "dx1"}
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNone(form.cleaned_data["diagnosis_month"])
        self.assertIsNone(form.cleaned_data["diagnosis_day"])
        self.assertEqual(form.cleaned_data["diagnosis_type"], "dx1")
        form = MNDDetailsForm(
            {
                "diagnosis_year": "2021",
                "diagnosis_month": "2",
                "diagnosis_day": "29",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("diagnosis_day", form.errors)
        self.assertFalse(
            MNDDetailsForm(
                {"diagnosis_year": "2020", "diagnosis_type": "forged"}
            ).is_valid()
        )
        self.assertFalse(MNDDetailsForm({}).is_valid())
        self.assertTrue(MNDDetailsForm({}, partial=True).is_valid())
        form = MNDDetailsForm({"diagnosis_year": "2020", "diagnosis_day": "31"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["diagnosis_day"], 31)
        self.assertIsNone(form.cleaned_data["diagnosis_month"])

    @patch("mnd.forms.signup.WorkingGroup.objects")
    def test_clinics_and_other_are_registry_scoped_and_independent(
        self, groups
    ):
        manager = groups.filter.return_value
        clinic = SimpleNamespace(pk=11, display_name="Synthetic clinic")
        other = SimpleNamespace(pk=12, display_name="Synthetic other")
        manager.filter.side_effect = lambda **kwargs: SimpleNamespace(
            order_by=lambda field: (
                [clinic] if kwargs["type__name"] == "MND Clinic" else [other]
            )
        )
        registry = object()
        form = ClinicForm(
            {"clinics": ["11"], "other_option": "12"}, registry=registry
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["clinics"], ["11"])
        self.assertEqual(form.cleaned_data["other_option"], "12")
        groups.filter.assert_called_with(registry=registry)
        form = ClinicForm({"clinics": ["999"]}, registry=registry)
        self.assertFalse(form.is_valid())
        unanswered = ClinicForm({}, registry=registry)
        neither = ClinicForm({"other_option": "none"}, registry=registry)
        self.assertTrue(unanswered.is_valid())
        self.assertTrue(neither.is_valid())
        self.assertNotEqual(
            unanswered.cleaned_data["other_option"],
            neither.cleaned_data["other_option"],
        )

    @patch("mnd.forms.signup.WorkingGroup.objects")
    def test_external_neurologist_option_is_listed_first(self, groups):
        manager = groups.filter.return_value
        clinic = SimpleNamespace(pk=11, display_name="Synthetic clinic")
        others = [
            SimpleNamespace(pk=12, display_name="I do not see a Neurologist"),
            SimpleNamespace(
                pk=13, display_name="I see an External Neurologist"
            ),
        ]
        manager.filter.side_effect = lambda **kwargs: SimpleNamespace(
            order_by=lambda field: (
                [clinic] if kwargs["type__name"] == "MND Clinic" else others
            )
        )
        form = ClinicForm(registry=object())
        self.assertEqual(
            list(form.fields["other_option"].choices)[1:],
            [
                ("13", "I see an External Neurologist"),
                ("12", "I do not see a Neurologist"),
            ],
        )

    @patch("mnd.forms.signup.WorkingGroup.objects")
    @patch("mnd.views.signup.update_signup_payload")
    @patch("mnd.views.signup.can_access_draft", return_value=True)
    @patch("mnd.views.signup.get_object_or_404")
    def test_clinic_checkbox_saves_preserve_unanswered_and_neither(
        self, get_signup, access, save, groups
    ):
        get_signup.return_value = self.signup
        group = SimpleNamespace(pk=11, display_name="Synthetic option")
        groups.filter.return_value.filter.return_value.order_by.return_value = [
            group
        ]
        for previous, touched, selection, expected in (
            ("", "0", "", ""),
            ("", "1", "", "none"),
            ("none", "0", "", "none"),
            ("11", "0", "", "none"),
            ("none", "1", "11", "11"),
        ):
            with self.subTest(
                previous=previous, touched=touched, selection=selection
            ):
                self.signup.payload["clinic"] = {"other_option": previous}
                response = patient_continue_endpoint(
                    self.request(
                        {
                            "step": "clinic",
                            "action": "save",
                            "revision": "1",
                            "other_option_touched": touched,
                            "other_option": selection,
                            "clinics": ["11"],
                        }
                    ),
                    self.signup.pk,
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(
                    save.call_args.args[2]["clinic"]["other_option"], expected
                )
                self.assertEqual(
                    save.call_args.args[2]["clinic"]["clinics"], ["11"]
                )

    @override_settings(CSRF_FAILURE_VIEW="django.views.csrf.csrf_failure")
    @patch("mnd.views.signup.get_object_or_404")
    def test_save_requires_csrf(self, get_signup):
        request = self.request({"step": "details"})
        request._dont_enforce_csrf_checks = False
        response = patient_continue_endpoint(request, self.signup.pk)
        self.assertEqual(response.status_code, 403)
        get_signup.assert_not_called()

    @patch("mnd.views.signup.update_signup_payload")
    @patch("mnd.views.signup.can_access_draft", return_value=True)
    @patch("mnd.views.signup.get_object_or_404")
    def test_other_roles_and_schemas_cannot_save(
        self, get_signup, access, save
    ):
        get_signup.return_value = self.signup
        for field, value in (
            ("initiating_role", SignupWorkflow.ROLE_CARER),
            ("payload_schema", "another.schema"),
        ):
            original = getattr(self.signup, field)
            setattr(self.signup, field, value)
            response = patient_continue_endpoint(
                self.request({"step": "details"}), self.signup.pk
            )
            self.assertEqual(response.status_code, 503)
            setattr(self.signup, field, original)
        save.assert_not_called()

    @patch("mnd.views.signup.update_signup_payload")
    @patch("mnd.views.signup.can_access_draft", return_value=False)
    @patch("mnd.views.signup.get_object_or_404")
    def test_unauthorized_post_cannot_save(self, get_signup, access, save):
        get_signup.return_value = self.signup
        with self.assertRaises(PermissionDenied):
            patient_continue_endpoint(
                self.request({"step": "details"}), self.signup.pk
            )
        save.assert_not_called()

    @patch("mnd.views.signup.update_signup_payload")
    @patch("mnd.views.signup.can_access_draft", return_value=True)
    @patch("mnd.views.signup.get_object_or_404")
    def test_partial_save_uses_core_revision_and_authorization(
        self, get_signup, access, save
    ):
        get_signup.return_value = self.signup
        request = self.request(
            {
                "step": "details",
                "action": "save",
                "revision": "1",
                "dob_year": "2000",
                "indigenous": "prefer_not",
            }
        )
        response = patient_continue_endpoint(request, self.signup.pk)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(save.call_args.args[1], 1)
        payload = save.call_args.args[2]
        self.assertEqual(payload["details"]["dob_year"], 2000)
        self.assertIsNone(payload["details"]["dob_month"])
        self.assertEqual(payload["details"]["indigenous"], "prefer_not")
        self.assertEqual(
            save.call_args.kwargs["session_key"], "synthetic-session"
        )
        request = self.request(
            {"step": "details", "action": "save", "revision": "1"}
        )
        self.assertEqual(
            patient_continue_endpoint(request, self.signup.pk).status_code, 302
        )
        values = save.call_args.args[2]["details"]
        self.assertEqual(values["postcode"], "")
        self.assertEqual(values["indigenous"], "")

    @patch("mnd.views.signup._render_step")
    @patch("mnd.views.signup.update_signup_payload")
    @patch("mnd.views.signup.can_access_draft", return_value=True)
    @patch("mnd.views.signup.get_object_or_404")
    def test_missing_required_details_do_not_advance(
        self, get_signup, access, save, render_step
    ):
        get_signup.return_value = self.signup
        render_step.return_value = HttpResponse()
        request = self.request(
            {
                "step": "details",
                "action": "continue",
                "revision": "1",
                "dob_day": "1",
                "dob_month": "1",
                "dob_year": "2000",
                "sex": "2",
            }
        )
        patient_continue_endpoint(request, self.signup.pk)
        form = render_step.call_args.kwargs["form"]
        self.assertIn("postcode", form.errors)
        self.assertIn("indigenous", form.errors)
        save.assert_not_called()

    @patch(
        "mnd.views.signup.update_signup_payload",
        side_effect=ValidationError(
            "Signup draft changed; reload before saving."
        ),
    )
    @patch("mnd.views.signup.can_access_draft", return_value=True)
    @patch("mnd.views.signup.get_object_or_404")
    @patch("mnd.views.signup.render")
    def test_stale_revision_returns_conflict(
        self, render, get_signup, access, save
    ):
        render.return_value = HttpResponse(status=409)
        get_signup.return_value = self.signup
        response = patient_continue_endpoint(
            self.request(
                {
                    "step": "details",
                    "action": "save",
                    "revision": "1",
                }
            ),
            self.signup.pk,
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(render.call_args.kwargs["status"], 409)

    @patch("mnd.views.signup.update_signup_payload")
    @patch("mnd.views.signup.can_access_draft", return_value=True)
    @patch("mnd.views.signup.get_object_or_404")
    def test_forged_multiple_other_options_cannot_save(
        self, get_signup, access, save
    ):
        get_signup.return_value = self.signup
        response = patient_continue_endpoint(
            self.request(
                {
                    "step": "clinic",
                    "action": "save",
                    "revision": "1",
                    "other_option": ["11", "12"],
                }
            ),
            self.signup.pk,
        )
        self.assertEqual(response.status_code, 400)
        save.assert_not_called()
