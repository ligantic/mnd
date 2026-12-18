from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.models.definition.models import Registry
from rdrf.models.workflow_models import SignupWorkflow
from rdrf.services.signup import issue_resume_token

from mnd.views.signup import PATIENT_SCHEMA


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
        self.assertContains(response, "remaining registration steps")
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
            self.client.get(response.url), "contact information is saved"
        )
        self.assertEqual(Client().get(response.url).status_code, 403)
        verify.assert_called_once_with("test-captcha")

        other = Client()
        token = issue_resume_token(signup)
        link = reverse("signup_resume_link", args=[signup.pk])
        response = other.post(link, {"token": token})
        self.assertRedirects(
            response,
            reverse("signup_account_setup", args=[signup.pk]),
            fetch_redirect_response=False,
        )
        self.assertContains(
            other.get(reverse("signup_continue", args=[signup.pk])),
            "contact information is saved",
        )
        setup = reverse("signup_account_setup", args=[signup.pk])
        password = "Purple!Door52"
        response = other.post(
            setup, {"new_password1": password, "new_password2": password}
        )
        self.assertRedirects(
            response, reverse("two_factor:login"), fetch_redirect_response=False
        )
        signup.refresh_from_db()
        self.assertEqual(signup.initiating_user.registry.count(), 0)
        self.assertEqual(signup.signup_state, SignupWorkflow.SIGNUP_DRAFT)
        self.assertTrue(
            other.login(username="test@example.com", password=password)
        )
        self.assertContains(
            other.get(reverse("signup_continue", args=[signup.pk])),
            "contact information is saved",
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

    @patch(
        "mnd.views.signup.validate_recaptcha", return_value={"success": True}
    )
    def test_existing_signed_in_user_must_verify_draft_before_linking(
        self, verify
    ):
        user = get_user_model().objects.create_user(
            username="existing",
            email="test@example.com",
            password="Test!Pass42",
            is_active=True,
        )
        user.registry.add(self.registry)
        self.client.force_login(user)
        response = self.client.post(self.url, self.data)
        signup = SignupWorkflow.objects.get()
        self.assertRedirects(
            response,
            reverse("signup_resume_request", args=["mnd", "patient"]),
            fetch_redirect_response=False,
        )
        self.assertIsNone(signup.initiating_user)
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
