import csv
import io
import os
import re
import runpy
import smtplib
from contextlib import nullcontext
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import yaml
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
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
from django_otp.plugins.otp_totp.models import TOTPDevice
from graphene.test import Client as GraphQLClient
from rdrf.events.events import EventType
from rdrf.helpers.registry_features import RegistryFeatures
from rdrf.helpers.utils import mongo_key
from rdrf.models.definition.models import (
    CDEPermittedValue,
    CDEPermittedValueGroup,
    ClinicalData,
    CommonDataElement,
    ConsentQuestion,
    ConsentSection,
    ContextFormGroup,
    ContextFormGroupItem,
    EmailNotification,
    EmailTemplate,
    Registry,
    RegistryForm,
    Section,
)
from rdrf.models.workflow_models import SignupReviewDraft, SignupWorkflow
from rdrf.services.signup import (
    create_signup,
    create_verified_signup_account,
    find_resume_signup,
    issue_resume_token,
    reopen_signup_for_edit,
    request_resume,
    signup_requiring_onboarding,
    transition_signup,
)
from registry.groups.models import WorkingGroup, WorkingGroupType
from registry.patients.admin_forms import PatientAddressForm
from registry.patients.models import AddressType, ConsentValue, Patient
from report.models import ReportCdeHeadingFormat, ReportDesign
from report.report_builder import ReportBuilder
from report.schema import create_dynamic_schema

from mnd.forms.signup import (
    CarerPatientDetailsForm,
    ClinicForm,
    ConsentSelectionForm,
    MNDDetailsForm,
    NO_CLINIC_LABEL,
    NO_CLINIC_VALUE,
    PatientDetailsForm,
)
from mnd.signup_finalisation import (
    REPORT_CDES,
    REPORT_CONTEXT,
    REPORT_FORM,
    REPORT_SECTION,
)
from mnd.views import carer_signup, signup_admin, signup_carer_access
from mnd.views import signup as signup_views
from mnd.views.signup import (
    PATIENT_SCHEMA,
    PatientContactForm,
    _consent_version,
    _submit_signup,
    continue_signup,
    patient_continue_endpoint,
)


class SignupGateSettingsTests(SimpleTestCase):
    def test_gate_defaults_to_enabled_but_respects_environment_override(self):
        settings_path = Path(__file__).resolve().parents[1] / "settings.py"
        for value, expected in ((None, True), ("true", True), ("false", False)):
            with self.subTest(value=value), patch.dict(os.environ):
                if value is None:
                    os.environ.pop("SIGNUP_ACCESS_GATE_ENABLED", None)
                else:
                    os.environ["SIGNUP_ACCESS_GATE_ENABLED"] = value
                loaded = runpy.run_path(str(settings_path))
                self.assertIs(loaded["SIGNUP_ACCESS_GATE_ENABLED"], expected)


class SignupDraftLayoutTests(SimpleTestCase):
    def test_patient_signup_always_links_to_carer_signup(self):
        html = render_to_string(
            "signup/patient_start.html",
            {"registry_code": "mnd", "show_contact": False},
        )
        self.assertIn(
            f'href="{reverse("mnd_carer_signup_start", args=["mnd"])}"',
            html,
        )

    def test_details_use_shared_date_and_demographic_layout(self):
        for is_carer, form in (
            (False, PatientDetailsForm()),
            (True, CarerPatientDetailsForm(carer_email="carer@example.test")),
        ):
            with self.subTest(is_carer=is_carer):
                html = render_to_string(
                    "signup/draft_fields.html",
                    {"step": "details", "form": form, "is_carer": is_carer},
                )
                self.assertIn('<legend class="mnd-question-label">Date of Birth</legend>', html)
                self.assertIn('class="mnd-date-fields"', html)
                self.assertIn('class="mnd-demographic-fields"', html)
                self.assertEqual(html.count('class="mnd-choice"'), 6)
                self.assertIn(">Another term</span>", html)
                self.assertNotIn(">Indeterminate</span>", html)
                if is_carer:
                    self.assertIn('class="mnd-contact-fields"', html)
                    self.assertIn('name="email"', html)

    def test_existing_indeterminate_answers_remain_visible_and_valid(self):
        for form_class, kwargs in (
            (PatientDetailsForm, {}),
            (CarerPatientDetailsForm, {"carer_email": "carer@example.test"}),
        ):
            for form in (
                form_class(initial={"sex": "3"}, **kwargs),
                form_class(data={"sex": "3"}, partial=True, **kwargs),
            ):
                with self.subTest(form=form):
                    self.assertIn("Indeterminate", str(form["sex"]))
                    self.assertRegex(str(form["sex"]), r'value="3"[^>]* checked')
                    if form.is_bound:
                        self.assertTrue(form.is_valid(), form.errors)
                        self.assertEqual(form.cleaned_data["sex"], "3")

    @patch("rdrf.templatetags.get_most_relevant_registry.Registry.objects.all")
    def test_carer_steps_include_navigation_and_field_scripts(self, registries):
        registries.return_value.count.return_value = 0
        signup = SimpleNamespace(pk=uuid4(), revision=1, initiating_user_id=None)
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        for step, script in (
            ("details", None),
            ("diagnosis", "js/signup-patient-details.js"),
            ("clinic", "js/signup-clinic.js?v=3"),
        ):
            with self.subTest(step=step):
                html = render_to_string(
                    "signup/carer_continue.html",
                    {"step": step, "signup": signup, "form": []},
                    request=request,
                )
                self.assertIn('aria-label="Registration steps"', html)
                self.assertIn(f'href="?step={step}" aria-current="step"', html)
                self.assertIn('5. Review', html)
                self.assertNotIn('5. Consent', html)
                if script:
                    self.assertIn(script, html)
                if step == "clinic":
                    self.assertIn('name="other_option_touched"', html)


class PatientCompletionPageTests(SimpleTestCase):
    def setUp(self):
        self.request = RequestFactory().post(
            "/", {"revision": "1", "new_password1": "Purple!Door52"}
        )
        self.request._dont_enforce_csrf_checks = True
        self.request.user = AnonymousUser()
        self.request.session = Mock(session_key="session")
        self.registries = patch(
            "rdrf.templatetags.get_most_relevant_registry.Registry.objects.all"
        )
        self.registries.start().return_value.count.return_value = 0
        self.addCleanup(self.registries.stop)

    def test_patient_password_setup_displays_completion(self):
        signup = SimpleNamespace(
            pk=uuid4(),
            contact_email="patient@example.test",
            initiating_user_id=None,
            email_state=SignupWorkflow.EMAIL_VERIFIED,
            signup_state=SignupWorkflow.SIGNUP_SUBMITTED,
        )
        account = get_user_model()(
            pk=1, username=signup.contact_email, is_active=True
        )
        form = Mock()
        form.is_valid.return_value = True
        form.cleaned_data = {"new_password1": "Purple!Door52"}
        with (
            patch("mnd.views.signup.get_object_or_404", return_value=signup),
            patch("mnd.views.signup_review._link_for_draft", return_value=None),
            patch("mnd.views.signup._supported_signup", return_value=True),
            patch("mnd.views.signup.can_access_draft", return_value=True),
            patch("mnd.views.signup.SetPasswordForm", return_value=form),
            patch("mnd.views.signup._create_patient_account", return_value=account),
            patch("mnd.views.signup.authenticate", return_value=account),
            patch("mnd.views.signup.default_device", return_value=None),
            patch("mnd.views.signup.login") as login,
        ):
            response = signup_views.patient_account_setup(self.request, signup.pk)
        login.assert_called_once_with(self.request, account)
        self.assertContains(response, "Thank you for registering")
        self.assertContains(response, 'href="/patients/mnd/patient"')

    def test_carer_assisted_completion_preserves_invitation_feedback(self):
        from mnd.views.signup_review import _complete_patient

        draft = SimpleNamespace(pk=uuid4())
        source = Mock(carer_access_state=SignupWorkflow.ACCESS_NOT_REQUESTED)
        link = SimpleNamespace(source=source)
        response = _complete_patient(self.request, draft, link)
        self.assertContains(response, "Thank you for registering")
        self.assertContains(response, 'href="/patients/mnd/patient"')
        self.assertNotContains(response, "An invitation has been sent")

        source.carer_access_state = SignupWorkflow.ACCESS_PENDING
        with patch(
            "mnd.views.signup_carer_access.send_access_invitation", return_value=True
        ) as send:
            response = _complete_patient(self.request, draft, link)
        send.assert_called_once_with(self.request, draft)
        self.assertContains(response, "Thank you for registering")
        self.assertContains(response, 'href="/patients/mnd/patient"')
        self.assertContains(response, "An invitation has been sent")


@override_settings(
    SIGNUP_ACCESS_GATE_ENABLED=True,
    CSRF_FAILURE_VIEW="mnd.views.signup.signup_csrf_failure",
    MND_SIGNUP_CSRF_FALLBACK_VIEW="django.views.csrf.csrf_failure",
)
class SignupSessionRecoveryTests(SimpleTestCase):
    def setUp(self):
        self.signup_id = uuid4()
        self.factory = RequestFactory()

    def request(self, method, session_key=None, authenticated=False):
        path = reverse("signup_continue", args=[self.signup_id])
        request = getattr(self.factory, method)(path)
        request.user = SimpleNamespace(is_authenticated=authenticated)
        request.session = SimpleNamespace(session_key=session_key)
        request.resolver_match = SimpleNamespace(
            func=patient_continue_endpoint,
            kwargs={"signup_id": str(self.signup_id)},
        )
        return request

    @patch("mnd.views.signup._is_mnd_signup", return_value=True)
    @patch("mnd.views.signup.core_continue_signup", side_effect=PermissionDenied)
    def test_anonymous_get_redirects_but_other_denials_remain_forbidden(
        self, continuation, is_mnd
    ):
        response = patient_continue_endpoint(self.request("get"), self.signup_id)
        self.assertRedirects(
            response, reverse("mnd_signup_resume_help"),
            fetch_redirect_response=False,
        )
        response = patient_continue_endpoint(
            self.request("get", session_key="another-session"), self.signup_id
        )
        self.assertRedirects(
            response, reverse("mnd_signup_resume_help"),
            fetch_redirect_response=False,
        )
        with self.assertRaises(PermissionDenied):
            patient_continue_endpoint(self.request("get", authenticated=True), self.signup_id)
        is_mnd.return_value = False
        with self.assertRaises(PermissionDenied):
            patient_continue_endpoint(self.request("get"), self.signup_id)

    @patch("mnd.views.signup.update_signup_payload")
    @patch("mnd.views.signup.can_access_draft", return_value=False)
    @patch("mnd.views.signup.get_object_or_404")
    def test_lost_session_post_does_not_save(self, get_signup, access, save):
        get_signup.return_value = SimpleNamespace(
            registry=SimpleNamespace(code="mnd")
        )
        request = self.request("post")
        request._dont_enforce_csrf_checks = True
        response = patient_continue_endpoint(request, self.signup_id)
        self.assertRedirects(
            response, reverse("mnd_signup_resume_help"),
            fetch_redirect_response=False,
        )
        save.assert_not_called()
        get_signup.return_value.registry.code = "other"
        with self.assertRaises(PermissionDenied):
            patient_continue_endpoint(request, self.signup_id)

    @patch("mnd.views.signup.can_access_draft", return_value=False)
    @patch("mnd.views.signup.get_object_or_404")
    def test_expired_session_is_loaded_before_authorization(
        self, get_signup, access
    ):
        get_signup.return_value = SimpleNamespace(
            registry=SimpleNamespace(code="mnd")
        )
        request = self.request("post", session_key="expired")
        request._dont_enforce_csrf_checks = True

        class ExpiredUser:
            @property
            def is_authenticated(self):
                request.session.session_key = None
                return False

        request.user = ExpiredUser()
        response = patient_continue_endpoint(request, self.signup_id)
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(access.call_args.args[1])

    @patch("mnd.views.signup.import_string")
    @patch("mnd.views.signup._is_mnd_signup", return_value=True)
    @patch("mnd.views.signup.get_object_or_404")
    def test_csrf_failure_redirects_only_anonymous_mnd_signup(
        self, get_signup, is_mnd, import_view
    ):
        fallback = import_view.return_value
        fallback.return_value = HttpResponse(status=403)
        request = self.request("post")
        response = patient_continue_endpoint(request, self.signup_id)
        self.assertRedirects(
            response, reverse("mnd_signup_resume_help"),
            fetch_redirect_response=False,
        )
        get_signup.assert_not_called()
        for request, belongs_to_mnd in (
            (self.request("post", authenticated=True), True),
            (self.request("post"), False),
        ):
            is_mnd.return_value = belongs_to_mnd
            with self.subTest(request=request, belongs_to_mnd=belongs_to_mnd):
                self.assertEqual(
                    patient_continue_endpoint(request, self.signup_id).status_code,
                    403,
                )
        get_signup.assert_not_called()
        request = self.request("post")
        request.resolver_match.func = lambda request: None
        self.assertEqual(
            patient_continue_endpoint(request, self.signup_id).status_code, 403
        )
        with override_settings(SIGNUP_ACCESS_GATE_ENABLED=False):
            self.assertEqual(
                patient_continue_endpoint(self.request("post"), self.signup_id).status_code,
                403,
            )

    @patch("rdrf.templatetags.get_most_relevant_registry.Registry.objects.all")
    @patch("mnd.views.signup.get_object_or_404")
    def test_recovery_page_offers_one_resume_form(
        self, get_registry, registries
    ):
        registries.return_value.count.return_value = 0
        get_registry.return_value.has_feature.return_value = True
        request = self.request("get")
        request.user = AnonymousUser()
        response = signup_views.signup_resume_help(request)
        self.assertContains(response, 'name="email"')
        self.assertContains(response, 'name="surname"')
        self.assertContains(response, "Request a link")
        self.assertNotContains(response, "Continue as a participant")
        self.assertNotContains(response, "Continue as a carer")
        self.assertContains(response, "since your last save were not saved")

    @patch("rdrf.templatetags.get_most_relevant_registry.Registry.objects.all")
    @patch("mnd.views.signup.get_object_or_404")
    @patch("mnd.views.signup.validate_recaptcha", return_value={"success": True})
    @patch("mnd.views.signup.request_resume")
    def test_submitted_resume_request_does_not_show_session_expiry_notice(
        self, send_resume, captcha, get_registry, registries
    ):
        registries.return_value.count.return_value = 0
        get_registry.return_value.has_feature.return_value = True
        request = self.factory.post(
            reverse("mnd_signup_resume_help"),
            {
                "email": "synthetic@example.test",
                "surname": "Example",
                "g-recaptcha-response": "synthetic",
            },
        )
        request.user = AnonymousUser()
        request._dont_enforce_csrf_checks = True
        for matched in (True, False):
            with self.subTest(matched=matched):
                send_resume.return_value = matched
                response = signup_views.signup_resume_help(request)
                self.assertContains(response, "If the details match an eligible registration")
                self.assertNotContains(response, "Your session may have ended")
                self.assertNotContains(response, "since your last save were not saved")

    @patch("mnd.views.signup.render")
    @patch("mnd.views.signup.request_resume")
    @patch("mnd.views.signup.validate_recaptcha", return_value={"success": True})
    @patch("mnd.views.signup.get_object_or_404")
    def test_resume_request_uses_patient_and_carer_roles(
        self, get_registry, captcha, send_resume, render
    ):
        registry = get_registry.return_value
        registry.has_feature.return_value = True
        send_resume.return_value = False
        render.return_value = HttpResponse()
        request = self.factory.post(
            reverse("mnd_signup_resume_help"),
            {
                "email": "synthetic@example.test",
                "surname": "Example",
                "g-recaptcha-response": "synthetic",
            },
        )
        request._dont_enforce_csrf_checks = True
        signup_views.signup_resume_help(request)
        self.assertEqual(
            send_resume.call_args.kwargs["candidate_roles"], ["patient", "carer"]
        )
        self.assertEqual(send_resume.call_args.args[1], None)
        self.assertTrue(render.call_args.args[2]["sent"])

    @patch("mnd.views.signup.render", return_value=HttpResponse())
    @patch("mnd.views.signup.request_resume")
    @patch("mnd.views.signup.get_object_or_404")
    def test_resume_request_requires_recaptcha(self, get_registry, send_resume, render):
        get_registry.return_value.has_feature.return_value = True
        request = self.factory.post(
            reverse("mnd_signup_resume_help"),
            {"email": "synthetic@example.test", "surname": "Example"},
        )
        request._dont_enforce_csrf_checks = True
        signup_views.signup_resume_help(request)
        send_resume.assert_not_called()
        self.assertTrue(render.call_args.args[2]["form"].non_field_errors())


@override_settings(
    SIGNUP_ACCESS_GATE_ENABLED=True,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="registry@example.com",
    SIGNUP_EMAIL_CONTENT_HANDLER=None,
)
class SignupResumeEmailTests(SimpleTestCase):
    @patch("rdrf.services.signup.send_mail", return_value=0)
    @patch("rdrf.services.signup.make_full_url", return_value="https://example.com/")
    @patch("rdrf.services.signup.issue_resume_token", return_value="synthetic")
    @patch("rdrf.services.signup.find_resume_signup")
    @patch("rdrf.services.signup._resume_rate_limit", return_value=True)
    @patch("rdrf.services.signup.SignupResumeRateLimit.objects")
    def test_delivery_failure_is_not_reported_as_success(
        self, limits, rate_limit, find_signup, issue_token, full_url, send_mail
    ):
        find_signup.return_value = SimpleNamespace(
            pk=uuid4(), contact_email="synthetic@example.com"
        )
        registry = SimpleNamespace(has_feature=lambda feature: True)
        with self.assertRaises(smtplib.SMTPException):
            request_resume(
                registry, "patient", "synthetic@example.com", "Example", "127.0.0.1"
            )

    @patch("rdrf.services.signup.make_full_url")
    @patch("rdrf.services.signup.issue_resume_token")
    @patch("rdrf.services.signup.find_resume_signup")
    @patch("rdrf.services.signup._resume_rate_limit", return_value=True)
    @patch("rdrf.services.signup.SignupResumeRateLimit.objects")
    def test_resume_email_contains_only_a_draft_specific_link(
        self, limits, rate_limit, find_signup, issue_token, full_url
    ):
        signup_id = uuid4()
        registry = SimpleNamespace(has_feature=lambda feature: True)
        find_signup.return_value = SimpleNamespace(
            pk=signup_id,
            contact_email="synthetic@example.com",
            payload={"diagnosis": "synthetic health answer"},
        )
        issue_token.return_value = "synthetic-token"
        full_url.return_value = f"https://example.com/signup/resume/{signup_id}/"

        request_resume(
            registry, "patient", "synthetic@example.com", "Example", "127.0.0.1"
        )
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["synthetic@example.com"])
        self.assertIn(f"/{signup_id}/#synthetic-token", message.body)
        self.assertNotIn("synthetic health answer", message.body)
        self.assertNotIn("Example", message.body)

    @patch("rdrf.services.signup.issue_resume_token")
    @patch("rdrf.services.signup.find_resume_signup", return_value=None)
    @patch("rdrf.services.signup._resume_rate_limit", return_value=True)
    @patch("rdrf.services.signup.SignupResumeRateLimit.objects")
    def test_no_matching_draft_sends_no_email(
        self, limits, rate_limit, find_signup, issue_token
    ):
        registry = SimpleNamespace(has_feature=lambda feature: True)
        self.assertFalse(
            request_resume(
                registry,
                "patient",
                "synthetic@example.com",
                "Example",
                "127.0.0.1",
            )
        )
        self.assertEqual(len(mail.outbox), 0)
        issue_token.assert_not_called()

    @patch("rdrf.services.signup.SignupWorkflow.objects")
    @patch("rdrf.services.signup.find_resume_signup")
    @patch("rdrf.services.signup.issue_resume_token")
    @patch("rdrf.services.signup.make_full_url")
    @patch("rdrf.services.signup._resume_rate_limit", return_value=True)
    @patch("rdrf.services.signup.SignupResumeRateLimit.objects")
    def test_submit_email_is_bound_to_the_exact_signup(
        self,
        limits,
        rate_limit,
        full_url,
        issue_token,
        find_signup,
        workflow_objects,
    ):
        signup_id = uuid4()
        registry = SimpleNamespace(has_feature=lambda feature: True)
        signup = SimpleNamespace(
            pk=signup_id,
            registry=registry,
            initiating_role="patient",
            contact_email="synthetic@example.com",
            contact_surname="example",
        )
        workflow_objects.filter.return_value.first.return_value = signup
        issue_token.return_value = "single-use-token"
        full_url.return_value = f"https://example.com/signup/{signup_id}/"

        sent = request_resume(
            registry,
            "patient",
            "synthetic@example.com",
            "Example",
            "127.0.0.1",
            signup_id=signup_id,
        )

        self.assertTrue(sent)
        find_signup.assert_not_called()
        self.assertEqual(
            workflow_objects.filter.call_args.kwargs,
            {
                "pk": signup_id,
                "registry": registry,
                "initiating_role": "patient",
                "contact_email": "synthetic@example.com",
                "contact_surname": "example",
                "signup_state__in": [
                    SignupWorkflow.SIGNUP_DRAFT,
                    SignupWorkflow.SIGNUP_SUBMITTED,
                ],
            },
        )


@override_settings(
    SIGNUP_ACCESS_GATE_ENABLED=True,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="registry@example.com",
    CURATOR_EMAIL="curator@example.com",
)
class SignupMessageTests(SimpleTestCase):
    def setUp(self):
        self.registry = SimpleNamespace(
            code="mnd", has_feature=lambda feature: True
        )
        self.signup = SimpleNamespace(
            pk=uuid4(),
            registry=self.registry,
            initiating_role=SignupWorkflow.ROLE_PATIENT,
            contact_email="recipient@example.com",
            contact_surname="example",
            payload={"diagnosis": "private health answer"},
        )
        self.request = RequestFactory().post("/", REMOTE_ADDR="127.0.0.1")
        self.request.user = AnonymousUser()
        self.url = f"https://example.com/signup/{self.signup.pk}/#single-use-token"
        patches = (
            patch("rdrf.services.signup.SignupResumeRateLimit.objects"),
            patch("rdrf.services.signup._resume_rate_limit", return_value=True),
            patch(
                "rdrf.services.signup.issue_resume_token",
                return_value="single-use-token",
            ),
            patch(
                "rdrf.services.signup.make_full_url",
                return_value=self.url.split("#")[0],
            ),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        workflows = patch("rdrf.services.signup.SignupWorkflow.objects")
        workflows.start().filter.return_value.first.return_value = self.signup
        self.addCleanup(workflows.stop)

    def assert_message(self, subject, text):
        message = mail.outbox[-1]
        self.assertEqual(message.subject, subject)
        self.assertEqual(message.to, ["recipient@example.com"])
        self.assertIn(text, message.body)
        self.assertIn(self.url, message.body)
        self.assertIn("expires in 30 minutes and can be used once", message.body)
        self.assertIn("curator@example.com", message.body)
        self.assertNotIn("private health answer", message.body)
        html, content_type = message.alternatives[0]
        self.assertEqual(content_type, "text/html")
        self.assertIn('href="mailto:curator@example.com"', html)
        self.assertIn(f'href="{self.url}"', html)
        self.assertIn("Or copy and paste this link into your browser:", html)
        self.assertIn(f'<p style="word-break: break-all;">{self.url}</p>', html)
        self.assertNotIn("private health answer", html)

    def test_patient_and_carer_verification_messages(self):
        for role, expected in (
            (SignupWorkflow.ROLE_PATIENT, "continue your registration"),
            (SignupWorkflow.ROLE_CARER, "invite the participant to review"),
        ):
            with self.subTest(role=role):
                self.signup.initiating_role = role
                self.assertTrue(
                    signup_views._send_verification_email(
                        self.request, self.signup
                    )
                )
                self.assert_message(
                    "MiNDAUS Registry: verify your email", expected
                )

    def test_patient_review_and_carer_access_invitation_messages(self):
        link = Mock(draft=self.signup, invitation_sent_at=None)
        source = SimpleNamespace(
            patient_review_state=SignupWorkflow.REVIEW_PENDING,
        )
        with patch("mnd.views.carer_signup.SignupReviewDraft.objects") as links:
            query = links.filter.return_value.select_related.return_value
            query.first.return_value = link
            links.get.return_value = link
            self.assertTrue(carer_signup._send_invitation(self.request, source))
        self.assert_message(
            "MiNDAUS Registry: invitation to review",
            "A carer has provided registration information for you to review",
        )
        with patch(
            "mnd.views.signup_carer_access._access_draft", return_value=self.signup
        ):
            patient_signup = SimpleNamespace(pk=uuid4())
            self.assertTrue(
                signup_carer_access.send_access_invitation(
                    self.request, patient_signup
                )
            )
        self.assert_message(
            "MiNDAUS Registry: carer access invitation",
            "A participant has chosen to give you carer access",
        )

    @patch("mnd.views.signup.render", return_value=HttpResponse())
    @patch("mnd.views.signup.validate_recaptcha", return_value={"success": True})
    @patch("mnd.views.signup.get_object_or_404")
    @patch("rdrf.services.signup.find_latest_resume_signup")
    def test_resume_help_sends_resume_message(
        self, find_signup, get_registry, captcha, render
    ):
        find_signup.return_value = self.signup
        get_registry.return_value = self.registry
        request = RequestFactory().post(
            "/",
            {
                "email": "recipient@example.com",
                "surname": "Example",
                "g-recaptcha-response": "synthetic",
            },
        )
        request._dont_enforce_csrf_checks = True
        signup_views.signup_resume_help(request)
        self.assert_message(
            "MiNDAUS Registry: continue your registration",
            "A link was requested to continue your registration.",
        )

    @patch("rdrf.services.signup.find_resume_signup")
    def test_shared_resume_endpoint_uses_mnd_message(self, find_signup):
        find_signup.return_value = self.signup
        self.assertTrue(
            request_resume(
                self.registry, "patient", "recipient@example.com",
                "Example", "127.0.0.1",
            )
        )
        self.assert_message(
            "MiNDAUS Registry: continue your registration",
            "A link was requested to continue your registration.",
        )

    def test_non_mnd_registry_keeps_generic_message(self):
        self.registry.code = "other"
        self.assertTrue(
            signup_views._send_verification_email(self.request, self.signup)
        )
        self.assertEqual(mail.outbox[-1].subject, "Continue your registration")
        self.assertEqual(mail.outbox[-1].alternatives, [])


class ConsentSelectionFormTests(SimpleTestCase):
    class QuestionList(list):
        def all(self):
            return self

        def order_by(self, field):
            return self

    def setUp(self):
        questions = self.QuestionList(
            [
                SimpleNamespace(code="IhaveRead", question_label="Read", position=1),
                SimpleNamespace(code="IUnderstand", question_label="Understand", position=2),
            ]
        )
        self.section = SimpleNamespace(
            code="1ReadPDF",
            section_label="Participant information",
            questions=questions,
            is_valid=lambda answers: (
                answers.get("IhaveRead") and answers.get("IUnderstand")
            ),
        )

    def test_all_mode_records_every_configured_choice_as_agreed(self):
        form = ConsentSelectionForm(
            {"mode": "all"},
            sections=[self.section],
            require_valid=True,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.to_payload("a" * 64),
            {
                "version": "a" * 64,
                "mode": "all",
                "answers": {
                    "1ReadPDF": {
                        "IhaveRead": True,
                        "IUnderstand": True,
                    }
                },
            },
        )

    def test_individual_mode_enforces_configured_rule_but_can_be_partially_saved(
        self,
    ):
        data = {"mode": "individual", "consent_1ReadPDF_IhaveRead": "on"}
        partial = ConsentSelectionForm(data, sections=[self.section])
        self.assertTrue(partial.is_valid(), partial.errors)
        self.assertFalse(partial.to_payload("b" * 64)["answers"]["1ReadPDF"]["IUnderstand"])

        submitted = ConsentSelectionForm(
            data, sections=[self.section], require_valid=True
        )
        self.assertFalse(submitted.is_valid())
        self.assertTrue(submitted.non_field_errors())


class SignupReopenSecurityTests(SimpleTestCase):
    @patch("rdrf.services.signup.SignupAuditEvent.objects")
    @patch("rdrf.services.signup.can_access_draft", return_value=True)
    @patch("rdrf.services.signup.SignupWorkflow.objects")
    def test_owner_reopens_unverified_submission_and_revokes_old_links(
        self, workflow_objects, can_access, audit_events
    ):
        signup_id = uuid4()
        revoked_tokens = SimpleNamespace(update=Mock())
        token_queryset = SimpleNamespace(
            filter=Mock(return_value=revoked_tokens)
        )
        locked = SimpleNamespace(
            pk=signup_id,
            initiating_role=SignupWorkflow.ROLE_PATIENT,
            signup_state=SignupWorkflow.SIGNUP_SUBMITTED,
            email_state=SignupWorkflow.EMAIL_UNVERIFIED,
            initiating_user_id=None,
            revision=4,
            submitted_at=object(),
            resume_tokens=token_queryset,
            save=Mock(),
        )
        workflow_objects.select_for_update.return_value.get.return_value = locked
        signup = SimpleNamespace(pk=signup_id)

        reopened = reopen_signup_for_edit.__wrapped__(
            signup, 4, session_key="owner-session"
        )

        self.assertIs(reopened, locked)
        self.assertEqual(locked.signup_state, SignupWorkflow.SIGNUP_DRAFT)
        self.assertIsNone(locked.submitted_at)
        self.assertEqual(
            token_queryset.filter.call_args.kwargs,
            {"used_at__isnull": True, "revoked_at__isnull": True},
        )
        revoked_tokens.update.assert_called_once()
        audit_events.create.assert_called_once()

    @patch("rdrf.services.signup.SignupAuditEvent.objects")
    @patch("rdrf.services.signup.can_access_draft", return_value=True)
    @patch("rdrf.services.signup.SignupWorkflow.objects")
    def test_verified_submission_can_only_reopen_before_account_creation(
        self, workflow_objects, can_access, audit_events
    ):
        locked = SimpleNamespace(
            initiating_role=SignupWorkflow.ROLE_PATIENT,
            signup_state=SignupWorkflow.SIGNUP_SUBMITTED,
            email_state=SignupWorkflow.EMAIL_VERIFIED,
            initiating_user_id=None,
            revision=4,
            submitted_at=object(),
            resume_tokens=Mock(),
            save=Mock(),
        )
        workflow_objects.select_for_update.return_value.get.return_value = locked
        signup = SimpleNamespace(pk=uuid4())
        with self.assertRaises(ValidationError):
            reopen_signup_for_edit.__wrapped__(signup, 4)
        reopen_signup_for_edit.__wrapped__(signup, 4, allow_verified=True)
        self.assertEqual(locked.email_state, SignupWorkflow.EMAIL_VERIFIED)
        self.assertEqual(locked.signup_state, SignupWorkflow.SIGNUP_DRAFT)
        locked.signup_state = SignupWorkflow.SIGNUP_SUBMITTED
        locked.initiating_user_id = 1
        with self.assertRaises(ValidationError):
            reopen_signup_for_edit.__wrapped__(signup, 4, allow_verified=True)

    @patch("rdrf.services.signup.can_access_draft", return_value=False)
    @patch("rdrf.services.signup.SignupWorkflow.objects")
    def test_unauthorized_request_cannot_reopen_submitted_signup(
        self, workflow_objects, can_access
    ):
        signup = SimpleNamespace(pk=uuid4())
        with self.assertRaises(PermissionDenied):
            reopen_signup_for_edit.__wrapped__(
                signup,
                expected_revision=4,
                session_key="not-the-owner",
            )
        can_access.assert_called_once()
        workflow_objects.select_for_update.return_value.get.assert_called_once_with(
            pk=signup.pk
        )


class SignupSubmissionTests(SimpleTestCase):
    def setUp(self):
        self.request = RequestFactory().post(
            "/signup/continue/", REMOTE_ADDR="127.0.0.1"
        )
        self.request.user = AnonymousUser()
        self.request.session = SimpleNamespace(session_key="synthetic-session")
        self.signup = SimpleNamespace(
            pk=uuid4(),
            signup_state=SignupWorkflow.SIGNUP_DRAFT,
            email_state=SignupWorkflow.EMAIL_UNVERIFIED,
            initiating_user_id=None,
            revision=7,
            payload={"contact": {"given_name": "Synthetic"}},
            registry=SimpleNamespace(code="mnd"),
        )

    @patch("mnd.views.signup._render_step", return_value=HttpResponse("step"))
    def test_verified_resume_returns_to_the_saved_draft_step(self, render_step):
        self.signup.current_step = "diagnosis"
        self.signup.payload_schema = PATIENT_SCHEMA
        self.signup.initiating_role = SignupWorkflow.ROLE_PATIENT
        request = RequestFactory().get("/signup/continue/")

        response = continue_signup(request, self.signup)

        self.assertEqual(response.status_code, 200)
        render_step.assert_called_once_with(
            request, self.signup, "diagnosis"
        )

    @patch(
        "mnd.views.signup._render_step",
        return_value=HttpResponse("verified"),
    )
    def test_verified_submitted_resume_stops_at_status(self, render_step):
        self.signup.signup_state = SignupWorkflow.SIGNUP_SUBMITTED
        self.signup.email_state = SignupWorkflow.EMAIL_VERIFIED
        self.signup.payload_schema = PATIENT_SCHEMA
        self.signup.initiating_role = SignupWorkflow.ROLE_PATIENT
        request = RequestFactory().get("/signup/continue/")

        response = continue_signup(request, self.signup)

        self.assertEqual(response.status_code, 200)
        render_step.assert_called_once_with(
            request, self.signup, "verified"
        )

    @patch("mnd.views.signup._render_step", return_value=HttpResponse("review"))
    def test_verified_submission_can_be_reviewed_before_account_creation(
        self, render_step
    ):
        self.signup.signup_state = SignupWorkflow.SIGNUP_SUBMITTED
        self.signup.email_state = SignupWorkflow.EMAIL_VERIFIED
        self.signup.payload_schema = PATIENT_SCHEMA
        self.signup.initiating_role = SignupWorkflow.ROLE_PATIENT
        request = RequestFactory().get("/signup/continue/?step=review")

        response = continue_signup(request, self.signup)

        self.assertEqual(response.status_code, 200)
        render_step.assert_called_once_with(request, self.signup, "review")

    @patch("mnd.views.signup._render_step", return_value=HttpResponse("pending"))
    @patch("mnd.views.signup._send_verification_email", return_value=True)
    @patch("mnd.views.signup.transition_signup")
    @patch("mnd.views.signup.update_signup_payload")
    @patch("mnd.views.signup._consent_is_current", return_value=True)
    @patch("mnd.views.signup._first_incomplete_step", return_value=None)
    @patch("mnd.views.signup._validate_payload")
    @patch("mnd.views.signup.transaction.atomic", return_value=nullcontext())
    def test_submit_renders_pending_from_transitioned_signup_and_sends_verification(
        self,
        atomic,
        validate_payload,
        incomplete,
        consent_valid,
        update,
        transition,
        send_email,
        render,
    ):
        updated = SimpleNamespace(
            pk=self.signup.pk,
            signup_state=SignupWorkflow.SIGNUP_DRAFT,
            email_state=SignupWorkflow.EMAIL_UNVERIFIED,
            revision=8,
            payload=self.signup.payload,
            registry=self.signup.registry,
            contact_email="synthetic@example.com",
            contact_surname="synthetic",
            initiating_role=SignupWorkflow.ROLE_PATIENT,
        )
        update.return_value = updated

        def mark_submitted(signup, *args, **kwargs):
            signup.signup_state = SignupWorkflow.SIGNUP_SUBMITTED

        transition.side_effect = mark_submitted

        response = _submit_signup(self.request, self.signup, 7)

        self.assertEqual(response.status_code, 200)
        update.assert_called_once_with(
            self.signup,
            7,
            self.signup.payload,
            current_step="pending",
            actor=None,
            session_key="synthetic-session",
        )
        transition.assert_called_once_with(
            updated,
            SignupWorkflow.SIGNUP_SUBMITTED,
            actor=None,
            submitted=True,
        )
        send_email.assert_called_once_with(self.request, updated)
        render.assert_called_once_with(
            self.request,
            updated,
            "pending",
            email_sent=True,
            email_already_verified=False,
            email_delivery_error=False,
            status=200,
        )

    @patch("mnd.views.signup._send_verification_email")
    @patch("mnd.views.signup.transition_signup")
    @patch("mnd.views.signup.update_signup_payload")
    @patch("mnd.views.signup._consent_is_current", return_value=False)
    @patch("mnd.views.signup._first_incomplete_step", return_value=None)
    @patch("mnd.views.signup._validate_payload")
    def test_submit_requires_current_valid_consent_before_transition(
        self, validate_payload, incomplete, consent_valid, update, transition, send
    ):
        response = _submit_signup(self.request, self.signup, 7)

        self.assertEqual(response.status_code, 302)
        self.assertIn("?step=consent", response["Location"])
        update.assert_not_called()
        transition.assert_not_called()
        send.assert_not_called()

    @patch("mnd.views.signup._send_verification_email")
    @patch("mnd.views.signup._render_step", return_value=HttpResponse("pending"))
    @patch("mnd.views.signup.transition_signup")
    @patch("mnd.views.signup.update_signup_payload")
    @patch("mnd.views.signup._consent_is_current", return_value=True)
    @patch("mnd.views.signup._first_incomplete_step", return_value=None)
    @patch("mnd.views.signup._validate_payload")
    @patch("mnd.views.signup.transaction.atomic", return_value=nullcontext())
    def test_verified_email_does_not_send_a_second_confirmation(
        self,
        atomic,
        validate_payload,
        incomplete,
        consent_valid,
        update,
        transition,
        render,
        send_email,
    ):
        self.signup.email_state = SignupWorkflow.EMAIL_VERIFIED
        update.return_value = self.signup
        response = _submit_signup(self.request, self.signup, 7)

        self.assertEqual(response.status_code, 200)
        send_email.assert_not_called()
        self.assertTrue(
            render.call_args.kwargs["email_already_verified"]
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
        self.assertRedirects(
            Client().get(response.url),
            reverse("mnd_signup_resume_help"),
            fetch_redirect_response=False,
        )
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
        self.assertRedirects(
            Client().post(url, data),
            reverse("mnd_signup_resume_help"),
            fetch_redirect_response=False,
        )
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
        self.assertRedirects(
            stranger.post(url, clinic_data),
            reverse("mnd_signup_resume_help"),
            fetch_redirect_response=False,
        )
        token = issue_resume_token(signup)
        response = stranger.post(
            reverse("signup_resume_link", args=[signup.pk]), {"token": token}
        )
        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.assertContains(stranger.get(url), "Synthetic clinic")
        self.assertRedirects(
            self.client.post(url, clinic_data),
            reverse("mnd_signup_resume_help"),
            fetch_redirect_response=False,
        )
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
        self.assertEqual(signup.current_step, "consent")
        self.assertEqual(signup.signup_state, SignupWorkflow.SIGNUP_DRAFT)
        section = ConsentSection.objects.create(
            registry=self.registry, code="Synthetic", section_label="Synthetic"
        )
        ConsentQuestion.objects.create(
            section=section, code="Read", question_label="Read"
        )
        self.assertContains(stranger.get(url), "Participation and consent")
        self.assertEqual(stranger.post(url, clinic_data).status_code, 409)


@override_settings(
    SIGNUP_ACCESS_GATE_ENABLED=True,
    ALLOWED_HOSTS=["testserver"],
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class PatientAccountCreationTests(TestCase):
    databases = {"default", "clinical"}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        yaml_path = Path(__file__).resolve().parents[3] / "mnd.yaml"
        with yaml_path.open() as source:
            definitions = yaml.safe_load(source)
        cls.report_cdes = [
            cde for cde in definitions["cdes"] if cde["code"] in REPORT_CDES
        ]

    def setUp(self):
        self.registry = Registry.objects.create(code="mnd")
        self.registry.add_feature(RegistryFeatures.SIGNUP)
        self.registry.add_feature(RegistryFeatures.CONTEXTS)
        self.registry.save()
        Group.objects.get_or_create(name="Patients")
        AddressType.objects.get_or_create(type="Home")
        self.assertEqual(
            [cde["code"] for cde in self.report_cdes], list(REPORT_CDES)
        )
        for cde in self.report_cdes:
            CommonDataElement.objects.create(**cde)
        Section.objects.create(
            code=REPORT_SECTION,
            display_name="Signup Responses",
            abbreviated_name="Signup Responses",
            elements=",".join(REPORT_CDES),
        )
        report_form = RegistryForm.objects.create(
            registry=self.registry,
            name=REPORT_FORM,
            abbreviated_name="Signup Responses",
            sections=REPORT_SECTION,
        )
        superuser_only = Group.objects.create(name="Signup Responses Superuser Only")
        report_form.groups_allowed.add(superuser_only)
        context_group = ContextFormGroup.objects.create(
            registry=self.registry,
            code=REPORT_CONTEXT,
            name="Signup Responses",
            abbreviated_name="Signup Responses",
        )
        ContextFormGroupItem.objects.create(
            context_form_group=context_group, registry_form=report_form
        )
        for code in ("MNDDiagnosis", "mndregionbegan"):
            group = CDEPermittedValueGroup.objects.create(code=f"test{code}")
            CDEPermittedValue.objects.create(
                pv_group=group, code="synthetic", value="Synthetic"
            )
            CommonDataElement.objects.create(
                code=code, name=code, abbreviated_name=code, pv_group=group
            )
        clinic_type = WorkingGroupType.objects.create(name="MND Clinic")
        other_type = WorkingGroupType.objects.create(name="Other")
        self.clinic = WorkingGroup.objects.create(
            name="Synthetic clinic", type=clinic_type, registry=self.registry
        )
        WorkingGroup.objects.create(
            name="Synthetic other", type=other_type, registry=self.registry
        )
        section = ConsentSection.objects.create(
            registry=self.registry,
            code="Synthetic",
            section_label="Synthetic consent",
            validation_rule="Read",
        )
        self.read = ConsentQuestion.objects.create(
            section=section, code="Read", question_label="Read", position=1
        )
        self.optional = ConsentQuestion.objects.create(
            section=section, code="Optional", question_label="Optional", position=2
        )
        session = self.client.session
        session.save()
        self.signup = create_signup(
            self.registry,
            "patient",
            "synthetic@example.com",
            "Example",
            PATIENT_SCHEMA,
            original_session_key=session.session_key,
            payload={
                "contact": {
                    "given_name": "Synthetic",
                    "surname": "Example",
                    "phone": "",
                },
                "details": {
                    "dob_day": 2,
                    "dob_month": 1,
                    "dob_year": 2000,
                    "sex": "2",
                    "postcode": "4000",
                    "indigenous": "prefer_not",
                },
                "diagnosis": {
                    "diagnosis_year": 2020,
                    "diagnosis_month": 3,
                    "diagnosis_type": "synthetic",
                    "onset_year": 2019,
                    "onset_site": "synthetic",
                },
                "clinic": {
                    "clinics": [str(self.clinic.pk)],
                    "other_option": "none",
                    "physician": "Synthetic physician",
                },
                "consent": {
                    "mode": "individual",
                    "version": _consent_version([section]),
                    "answers": {
                        "Synthetic": {"Read": True, "Optional": False}
                    },
                },
            },
        )
        transition_signup(
            self.signup, SignupWorkflow.SIGNUP_SUBMITTED, submitted=True
        )
        self.setup_url = reverse("signup_account_setup", args=[self.signup.pk])

    def verify_email(self):
        token = issue_resume_token(self.signup)
        self.client.post(
            reverse("signup_resume_link", args=[self.signup.pk]),
            {"token": token},
        )
        self.signup.refresh_from_db()

    def setup_data(self, revision=None):
        return {
            "revision": self.signup.revision if revision is None else revision,
            "new_password1": "Purple!Door52",
            "new_password2": "Purple!Door52",
        }

    def test_another_term_is_preserved_in_reporting_and_mapped_to_demographics(self):
        self.signup.payload["details"]["sex"] = "another_term"
        self.signup.save(update_fields=["payload"])
        self.assertEqual(
            signup_admin._answer_choices(self.registry)[("details", "sex")][
                "another_term"
            ],
            "Another term",
        )
        self.verify_email()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.setup_url, self.setup_data())
        self.assertContains(response, "Thank you for registering")
        self.signup.refresh_from_db()
        patient = Patient.objects.get(user=self.signup.initiating_user)
        self.assertEqual(patient.sex, "3")
        self.assertEqual(self.signup.payload["details"]["sex"], "another_term")
        report = ClinicalData.objects.get(collection="cdes", django_id=patient.pk)
        values = {
            entry["code"]: entry["value"]
            for entry in report.data["forms"][0]["sections"][0]["cdes"]
        }
        self.assertEqual(values["mndSignupSex"], "Another term")

    def test_verified_submission_creates_patient_and_consent_records(self):
        self.assertEqual(
            self.client.post(self.setup_url, self.setup_data()).status_code, 403
        )
        self.verify_email()
        response = self.client.get(self.setup_url)
        self.assertContains(response, "Set up your account")
        self.assertContains(response, 'for="id_toggle-password"')
        self.assertContains(
            response, 'aria-controls="id_new_password1 id_new_password2"'
        )
        self.assertContains(response, 'type="password"', count=2)
        self.assertEqual(
            Client().post(self.setup_url, self.setup_data()).status_code, 403
        )

        original_session_key = self.client.session.session_key
        with patch("mnd.signup_finalisation.process_notification") as notify:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self.setup_url, self.setup_data())
                notify.assert_not_called()
            self.signup.refresh_from_db()
            patient = Patient.objects.get(user=self.signup.initiating_user)
            notify.assert_called_once_with(
                self.registry.code,
                EventType.NEW_PATIENT_USER_REGISTERED,
                {"patient": patient},
                excluded_recipients=(patient.user.email,),
            )

        self.assertContains(response, "Thank you for registering")
        self.assertContains(response, 'href="/patients/mnd/patient"')
        self.signup.refresh_from_db()
        account = self.signup.initiating_user
        self.assertEqual(int(self.client.session["_auth_user_id"]), account.pk)
        self.assertNotEqual(self.client.session.session_key, original_session_key)
        self.assertIsNotNone(account.last_login)
        router_response = self.client.get(reverse("login_router"))
        self.assertRedirects(
            router_response, account.default_page, fetch_redirect_response=False
        )
        patient = Patient.objects.get(user=account)
        self.assertTrue(account.check_password("Purple!Door52"))
        self.assertTrue(account.is_active)
        self.assertEqual(patient.date_of_birth, date(2000, 1, 2))
        self.assertEqual(patient.sex, "2")
        address = patient.patientaddress_set.get()
        self.assertEqual(address.country, "AU")
        self.assertEqual(address.postcode, "4000")
        self.assertIn(
            "<option value='AU' selected>Australia</option>",
            str(PatientAddressForm(instance=address)["country"]),
        )
        self.assertTrue(patient.working_groups.filter(pk=self.clinic.pk).exists())
        self.assertTrue(
            ConsentValue.objects.get(
                patient=patient, consent_question=self.read
            ).answer
        )
        self.assertFalse(
            ConsentValue.objects.get(
                patient=patient, consent_question=self.optional
            ).answer
        )
        self.assertTrue(patient.history.exists())
        self.assertTrue(
            ConsentValue.history.filter(
                patient_id=patient.pk,
                consent_question_id=self.optional.pk,
                answer=False,
            ).exists()
        )
        self.assertEqual(
            self.signup.payload["clinic"]["physician"], "Synthetic physician"
        )
        self.assertEqual(self.signup.signup_state, SignupWorkflow.SIGNUP_COMPLETE)
        self.assertEqual(self.signup.accepted_revision, self.signup.revision)
        report = ClinicalData.objects.get(
            collection="cdes", django_id=patient.pk
        )
        copied = {
            entry["code"]: entry["value"]
            for entry in report.data["forms"][0]["sections"][0]["cdes"]
        }
        self.assertEqual(
            copied,
            {
                "mndSignupGivenName": "Synthetic",
                "mndSignupSurname": "Example",
                "mndSignupEmail": "synthetic@example.com",
                "mndSignupPhone": "",
                "mndSignupDateOfBirth": "2000-01-02",
                "mndSignupSex": "Female",
                "mndSignupPostcode": "4000",
                "mndSignupIndigenous": "Prefer not to answer",
                "mndSignupDiagnosisDay": None,
                "mndSignupDiagnosisMonth": 3,
                "mndSignupDiagnosisYear": 2020,
                "mndSignupDiagnosisType": "Synthetic",
                "mndSignupDiagnosisOther": "",
                "mndSignupOnsetDay": None,
                "mndSignupOnsetMonth": None,
                "mndSignupOnsetYear": 2019,
                "mndSignupOnsetSite": "Synthetic",
                "mndSignupOnsetOther": "",
                "mndSignupClinics": "Synthetic clinic",
                "mndSignupOtherOption": "Neither",
                "mndSignupPhysician": "Synthetic physician",
                "mndSignupRevision": self.signup.revision,
                "mndSignupEmailVerified": True,
            },
        )
        self.assertTrue(
            ClinicalData.objects.filter(
                collection="history", django_id=patient.pk, context_id=report.context_id
            ).exists()
        )
        self.assertFalse(account.can_view(RegistryForm.objects.get(name=REPORT_FORM)))
        superuser = get_user_model()(
            username="synthetic-admin", is_active=True, is_superuser=True
        )
        result = GraphQLClient(create_dynamic_schema()).execute(
            """
            {
              mnd {
                allPatients {
                  patients {
                    clinicalData {
                      SignupResponsesCFG {
                        mndSignupResponsesForm {
                          mndSignupResponsesSection {
                            mndSignupPhysician
                            mndSignupDiagnosisYear
                            mndSignupEmailVerified
                          }
                        }
                      }
                    }
                  }
                }
              }
            }
            """,
            context_value=SimpleNamespace(user=superuser),
        )
        self.assertNotIn("errors", result)
        reported = result["data"]["mnd"]["allPatients"]["patients"][0][
            "clinicalData"
        ]["SignupResponsesCFG"][REPORT_FORM][REPORT_SECTION]
        self.assertEqual(reported["mndSignupPhysician"], "Synthetic physician")
        self.assertEqual(reported["mndSignupDiagnosisYear"], "2020")
        self.assertEqual(reported["mndSignupEmailVerified"], "true")
        self.assertTrue(self.signup.is_normal_access_allowed())
        self.assertIsNone(signup_requiring_onboarding(account))
        self.assertEqual(
            self.client.post(self.setup_url, self.setup_data()).status_code, 403
        )
        self.assertTrue(
            Client().login(
                username="synthetic@example.com", password="Purple!Door52"
            )
        )
        self.assertEqual(Patient.objects.count(), 1)
        self.assertEqual(get_user_model().objects.count(), 1)
        admin = get_user_model().objects.create_superuser(
            username="synthetic-admin@example.com",
            email="synthetic-admin@example.com",
            password="Synthetic!Pass52",
            is_active=True,
        )
        self.client.force_login(admin)
        form = RegistryForm.objects.get(name=REPORT_FORM)
        response = self.client.get(
            reverse(
                "registry_form",
                args=[self.registry.code, form.pk, patient.pk, report.context_id],
            )
        )
        self.assertEqual(response.status_code, 200, response.get("Location"))
        self.assertContains(response, "Synthetic physician")

        design = ReportDesign.objects.create(
            registry=self.registry,
            title="Synthetic signup report",
            cde_heading_format=ReportCdeHeadingFormat.CODE.value,
        )
        context_group = ContextFormGroup.objects.get(code=REPORT_CONTEXT)
        for code in ("mndSignupPhysician", "mndSignupDiagnosisYear"):
            design.reportclinicaldatafield_set.create(
                context_form_group=context_group,
                cde_key=mongo_key(REPORT_FORM, REPORT_SECTION, code),
            )
        request = RequestFactory().get("/")
        request.user = admin
        csv_text = "".join(
            part.decode("utf-8-sig") if isinstance(part, bytes) else part
            for part in ReportBuilder(design).export_to_csv(request)
        )
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        self.assertEqual(len(rows), 1)
        for code, value in (
            ("mndSignupPhysician", "Synthetic physician"),
            ("mndSignupDiagnosisYear", "2020"),
        ):
            matches = [v for k, v in rows[0].items() if k.endswith(code)]
            self.assertEqual(matches, [value])

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
    )
    def test_new_patient_notification_excludes_account_holder(self):
        staff_group = Group.objects.create(name="Signup Notification Staff")
        staff_emails = [
            "signup-admin@example.com",
            "signup-curator@example.com",
        ]
        for email in staff_emails:
            staff_user = get_user_model().objects.create_user(
                username=email,
                email=email,
                password="Synthetic!Pass52",
                is_active=True,
            )
            staff_user.groups.add(staff_group)
        notification = EmailNotification.objects.create(
            registry=self.registry,
            description=EventType.NEW_PATIENT_USER_REGISTERED,
            recipient="{{patient.user.email}}",
            group_recipient=staff_group,
        )
        email_template = EmailTemplate.objects.create(
            language="en",
            description="New patient signup",
            subject="New patient signup",
            body="New account: {{patient.user.email}}",
        )
        notification.email_templates.add(email_template)

        self.verify_email()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.setup_url, self.setup_data())

        self.assertEqual(response.status_code, 302)
        self.assertCountEqual(
            [message.to[0] for message in mail.outbox], staff_emails
        )

    def test_stale_revision_and_failed_patient_creation_do_not_create_account(self):
        self.verify_email()
        self.assertEqual(
            self.client.post(self.setup_url, self.setup_data(0)).status_code, 409
        )
        with patch(
            "registry.patients.models.Patient.set_consent",
            side_effect=ValidationError("Synthetic failure"),
        ) as set_consent:
            response = self.client.post(self.setup_url, self.setup_data())
            self.assertContains(
                response, "Please contact the registry support team", status_code=409
            )
        set_consent.assert_called_once()
        self.signup.refresh_from_db()
        self.assertIsNone(self.signup.initiating_user_id)
        self.assertFalse(
            get_user_model().objects.filter(email="synthetic@example.com").exists()
        )
        self.assertFalse(Patient.objects.exists())

    def test_failed_reporting_copy_blocks_access_until_retry(self):
        self.verify_email()
        with (
            patch(
                "mnd.views.signup.finish_signup_reporting",
                side_effect=OperationalError("Synthetic failure"),
            ),
            patch("mnd.views.signup.authenticate") as authenticate,
        ):
            self.assertEqual(
                self.client.post(self.setup_url, self.setup_data()).status_code, 503
            )
        authenticate.assert_not_called()
        self.assertNotIn("_auth_user_id", self.client.session)
        self.signup.refresh_from_db()
        account = self.signup.initiating_user
        self.assertEqual(self.signup.signup_state, SignupWorkflow.SIGNUP_FINALISING)
        self.assertEqual(
            self.signup.finalisation_state, SignupWorkflow.FINALISATION_FAILED
        )
        self.assertFalse(self.signup.is_normal_access_allowed())
        self.assertIsNotNone(signup_requiring_onboarding(account))
        self.assertFalse(ClinicalData.objects.filter(collection="cdes").exists())

        call_command("retry_signup_reporting", str(self.signup.pk), verbosity=0)
        call_command("retry_signup_reporting", str(self.signup.pk), verbosity=0)
        self.signup.refresh_from_db()
        self.assertTrue(self.signup.is_normal_access_allowed())
        self.assertEqual(ClinicalData.objects.filter(collection="cdes").count(), 1)
        self.assertEqual(ClinicalData.objects.filter(collection="history").count(), 1)
        self.assertEqual(Patient.objects.filter(user=account).count(), 1)

    def test_no_clinic_finalises_unallocated_and_is_reported(self):
        self.signup.payload["clinic"]["clinics"] = [NO_CLINIC_VALUE]
        self.signup.save(update_fields=["payload"])
        self.verify_email()
        self.assertContains(
            self.client.post(self.setup_url, self.setup_data()),
            "Thank you for registering",
        )
        self.signup.refresh_from_db()
        patient = Patient.objects.get(user=self.signup.initiating_user)
        self.assertFalse(patient.working_groups.filter(pk=self.clinic.pk).exists())
        self.assertTrue(
            patient.working_groups.filter(
                pk=WorkingGroup.objects.get_unallocated(self.registry).pk
            ).exists()
        )
        report = ClinicalData.objects.get(collection="cdes")
        self.assertEqual(
            report.cde_val(REPORT_FORM, REPORT_SECTION, "mndSignupClinics"),
            str(NO_CLINIC_LABEL),
        )
        self.assertEqual(
            signup_admin._answer_choices(self.registry)[("clinic", "clinics")][
                NO_CLINIC_VALUE
            ],
            str(NO_CLINIC_LABEL),
        )

    def test_both_pathways_require_a_clinic_or_no_clinic_selection(self):
        for role, schema in (
            ("patient", PATIENT_SCHEMA),
            ("carer", carer_signup.CARER_SCHEMA),
        ):
            with self.subTest(role=role):
                payload = dict(self.signup.payload) if role == "patient" else {
                    "contact": dict(self.signup.payload["contact"]),
                }
                payload.pop("clinic", None)
                signup = create_signup(
                    self.registry,
                    role,
                    f"{role}-clinic@example.com",
                    "Example",
                    schema,
                    original_session_key=self.client.session.session_key,
                    payload=payload,
                )
                url = reverse("signup_continue", args=[signup.pk])
                if role == "patient":
                    response = self.client.get(url + "?step=review")
                    self.assertRedirects(
                        response, url + "?step=clinic", fetch_redirect_response=False
                    )
                    response = self.client.post(
                        url,
                        {
                            "step": "review",
                            "action": "submit",
                            "revision": signup.revision,
                        },
                    )
                    self.assertRedirects(
                        response, url + "?step=clinic", fetch_redirect_response=False
                    )
                data = {"step": "clinic", "revision": signup.revision}
                response = self.client.post(url, {**data, "action": "continue"})
                self.assertContains(response, "This field is required.")
                signup.refresh_from_db()
                self.assertNotIn("clinic", signup.payload)
                response = self.client.post(
                    url,
                    {
                        **data,
                        "action": "continue",
                        "clinics": [str(self.clinic.pk), NO_CLINIC_VALUE],
                    },
                )
                self.assertContains(response, "not both")
                signup.refresh_from_db()
                self.assertNotIn("clinic", signup.payload)
                response = self.client.post(
                    url,
                    {**data, "action": "save"},
                )
                self.assertEqual(response.status_code, 302)
                signup.refresh_from_db()
                self.assertEqual(signup.payload["clinic"]["clinics"], [])
                response = self.client.post(
                    url,
                    {
                        "step": "clinic",
                        "revision": signup.revision,
                        "action": "continue",
                        "clinics": [NO_CLINIC_VALUE],
                    },
                )
                self.assertEqual(response.status_code, 302)
                signup.refresh_from_db()
                self.assertEqual(
                    signup.payload["clinic"]["clinics"], [NO_CLINIC_VALUE]
                )

    def test_multiple_clinics_and_other_answers_are_reported(self):
        second_clinic = WorkingGroup.objects.create(
            name="Second synthetic clinic",
            type=self.clinic.type,
            registry=self.registry,
        )
        other = WorkingGroup.objects.get(name="Synthetic other")
        self.signup.payload["clinic"]["clinics"].append(str(second_clinic.pk))
        self.signup.payload["clinic"]["other_option"] = str(other.pk)
        self.signup.payload["diagnosis"]["diagnosis_type"] = "__other__"
        self.signup.payload["diagnosis"]["diagnosis_other"] = "Synthetic diagnosis"
        self.signup.save(update_fields=["payload"])
        self.verify_email()
        self.assertContains(
            self.client.post(self.setup_url, self.setup_data()),
            "Thank you for registering",
        )
        report = ClinicalData.objects.get(collection="cdes")
        for code, expected in (
            ("mndSignupClinics", "Synthetic clinic; Second synthetic clinic"),
            ("mndSignupOtherOption", "Synthetic other"),
            ("mndSignupDiagnosisType", "Other"),
            ("mndSignupDiagnosisOther", "Synthetic diagnosis"),
        ):
            self.assertEqual(
                report.cde_val(REPORT_FORM, REPORT_SECTION, code), expected
            )

    def test_auto_login_failure_offers_normal_login(self):
        self.verify_email()
        with patch("mnd.views.signup.authenticate", return_value=None):
            response = self.client.post(self.setup_url, self.setup_data())
        self.assertContains(response, "Please sign in", status_code=503)
        self.assertContains(response, reverse("two_factor:login"), status_code=503)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.signup.refresh_from_db()
        self.assertTrue(self.signup.is_normal_access_allowed())

    def test_auto_login_rejects_a_different_authenticated_account(self):
        self.verify_email()
        other = get_user_model().objects.create_user(
            username="other@example.com", password="Synthetic!Pass52", is_active=True
        )
        with patch("mnd.views.signup.authenticate", return_value=other):
            response = self.client.post(self.setup_url, self.setup_data())
        self.assertContains(response, "Please sign in", status_code=503)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_auto_login_database_failure_offers_normal_login(self):
        self.verify_email()
        with patch(
            "mnd.views.signup.authenticate",
            side_effect=OperationalError("Synthetic failure"),
        ):
            response = self.client.post(self.setup_url, self.setup_data())
        self.assertContains(response, "Please sign in", status_code=503)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.signup.refresh_from_db()
        self.assertTrue(self.signup.is_normal_access_allowed())

    def test_two_factor_device_requires_normal_login(self):
        self.verify_email()
        create_account = signup_views._create_patient_account

        def create_account_with_device(*args, **kwargs):
            account = create_account(*args, **kwargs)
            TOTPDevice.objects.create(user=account, name="default", confirmed=True)
            return account

        with patch(
            "mnd.views.signup._create_patient_account",
            side_effect=create_account_with_device,
        ):
            response = self.client.post(self.setup_url, self.setup_data())
        self.assertRedirects(
            response, reverse("two_factor:login"), fetch_redirect_response=False
        )
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_required_two_factor_requires_normal_login(self):
        self.verify_email()
        create_account = signup_views._create_patient_account

        def create_account_with_required_two_factor(*args, **kwargs):
            account = create_account(*args, **kwargs)
            account.require_2_fact_auth = True
            account.save(update_fields=["require_2_fact_auth"])
            return account

        with patch(
            "mnd.views.signup._create_patient_account",
            side_effect=create_account_with_required_two_factor,
        ):
            response = self.client.post(self.setup_url, self.setup_data())
        self.assertRedirects(
            response, reverse("two_factor:login"), fetch_redirect_response=False
        )
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_retry_after_clinical_commit_does_not_duplicate_data(self):
        self.verify_email()
        with patch(
            "mnd.signup_finalisation.transition_signup",
            side_effect=OperationalError("Synthetic failure"),
        ):
            self.assertEqual(
                self.client.post(self.setup_url, self.setup_data()).status_code, 503
            )
        self.signup.refresh_from_db()
        self.assertFalse(self.signup.is_normal_access_allowed())
        self.assertEqual(ClinicalData.objects.filter(collection="cdes").count(), 1)
        call_command("retry_signup_reporting", str(self.signup.pk), verbosity=0)
        self.signup.refresh_from_db()
        self.assertTrue(self.signup.is_normal_access_allowed())
        self.assertEqual(ClinicalData.objects.filter(collection="cdes").count(), 1)
        self.assertEqual(ClinicalData.objects.filter(collection="history").count(), 1)

    def test_conflicting_reporting_data_is_not_overwritten_on_retry(self):
        self.verify_email()
        with patch(
            "mnd.signup_finalisation.transition_signup",
            side_effect=OperationalError("Synthetic failure"),
        ):
            self.client.post(self.setup_url, self.setup_data())
        record = ClinicalData.objects.get(collection="cdes")
        record.data["forms"][0]["sections"][0]["cdes"][0]["value"] = "conflict"
        record.save()
        with self.assertRaises(CommandError):
            call_command("retry_signup_reporting", str(self.signup.pk), verbosity=0)
        record.refresh_from_db()
        self.assertEqual(
            record.cde_val(REPORT_FORM, REPORT_SECTION, REPORT_CDES[0]),
            "conflict",
        )
        self.signup.refresh_from_db()
        self.assertFalse(self.signup.is_normal_access_allowed())

    def test_reporting_form_uses_existing_superuser_only_form_permissions(self):
        form = RegistryForm.objects.get(name=REPORT_FORM)
        clinician_group = Group.objects.create(name="Clinical Staff")
        clinician = get_user_model().objects.create_user(
            username="clinician@example.com", password="Synthetic!Pass52", is_active=True
        )
        clinician.registry.add(self.registry)
        clinician.groups.add(clinician_group)
        superuser = get_user_model().objects.create_superuser(
            username="admin@example.com",
            email="admin@example.com",
            password="Synthetic!Pass52",
        )
        self.assertFalse(clinician.can_view(form))
        self.assertTrue(superuser.can_view(form))

    def test_changed_consent_or_reopened_draft_cannot_create_account(self):
        self.verify_email()
        self.optional.question_label = "Changed synthetic wording"
        self.optional.save()
        self.assertContains(
            self.client.post(self.setup_url, self.setup_data()),
            "need review before account setup",
            status_code=409,
        )
        reopen_signup_for_edit(
            self.signup,
            self.signup.revision,
            session_key=self.client.session.session_key,
            allow_verified=True,
        )
        self.assertEqual(self.client.get(self.setup_url).status_code, 302)
        self.assertEqual(
            self.client.post(self.setup_url, self.setup_data()).status_code, 409
        )
        self.signup.refresh_from_db()
        self.assertIsNone(self.signup.initiating_user_id)
        self.assertFalse(Patient.objects.exists())

    def test_existing_account_created_after_verification_requires_support(self):
        self.verify_email()
        existing = get_user_model().objects.create_user(
            username="synthetic@example.com",
            email="synthetic@example.com",
            password="Synthetic!Pass52",
        )
        self.assertContains(
            self.client.post(self.setup_url, self.setup_data()),
            "Please contact the registry support team",
            status_code=409,
        )
        self.signup.refresh_from_db()
        self.assertIsNone(self.signup.initiating_user_id)
        self.assertEqual(
            get_user_model().objects.filter(email=existing.email).count(), 1
        )
        self.assertFalse(Patient.objects.exists())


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
                    self.assertIn(">MND Clinic</legend>", html)
                    self.assertIn("Other options (optional)", html)
                    self.assertIn("Current Specialist</label>", html)
                    self.assertIn(
                        'data-external-specialist-field hidden', html
                    )
                    self.assertIn('type="checkbox" name="other_option"', html)
                    self.assertNotIn(">Not answered</span>", html)
                    self.assertNotIn(">Neither</span>", html)
                    self.assertIn("js/signup-clinic.js?v=3", html)
                    self.assertIn("mnd-clinic-options", html)
                else:
                    self.assertIn(">Given name</label>", html)
                    self.assertIn(">Phone number (optional)</label>", html)
                    self.assertIn('class="mnd-contact-fields"', html)
        form = ClinicForm({}, registry=self.signup.registry)
        patient_fields = render_to_string(
            "signup/draft_fields.html",
            {"step": "clinic", "form": form},
        )
        carer_fields = render_to_string(
            "signup/draft_fields.html",
            {"step": "clinic", "form": form, "is_carer": True},
        )
        self.assertEqual(patient_fields, carer_fields)
        self.assertIn(
            '<p class="form-text" id="id_clinics_helptext">'
            "<strong>Please select a clinic that you attend or will attend</strong> "
            "AND <strong>Selecting a clinic means that your clinic can view "
            "and collect your clinical information</strong></p>",
            patient_fields,
        )
        self.assertNotIn(">Neither</span>", patient_fields)
        self.assertIn("data-no-clinic-option", patient_fields)
        self.assertIn(str(NO_CLINIC_LABEL), patient_fields)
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
        form = PatientDetailsForm(
            {
                "dob_day": "29",
                "dob_month": "2",
                "dob_year": "2000",
                "sex": "another_term",
                "postcode": "4000",
                "indigenous": "prefer_not",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["sex"], "another_term")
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
        unanswered = ClinicForm({"clinics": ["11"]}, registry=registry)
        neither = ClinicForm(
            {"clinics": ["11"], "other_option": "none"}, registry=registry
        )
        self.assertTrue(unanswered.is_valid())
        self.assertTrue(neither.is_valid())
        self.assertNotEqual(
            unanswered.cleaned_data["other_option"],
            neither.cleaned_data["other_option"],
        )

    @patch("mnd.forms.signup.WorkingGroup.objects")
    def test_clinic_selection_is_required_and_fallback_is_exclusive(self, groups):
        manager = groups.filter.return_value
        clinics = [
            SimpleNamespace(pk=11, display_name="First clinic"),
            SimpleNamespace(pk=12, display_name="Second clinic"),
        ]
        other = SimpleNamespace(pk=13, display_name="Other option")
        manager.filter.side_effect = lambda **kwargs: SimpleNamespace(
            order_by=lambda field: (
                clinics if kwargs["type__name"] == "MND Clinic" else [other]
            )
        )
        registry = object()
        form = ClinicForm({}, registry=registry)
        self.assertFalse(form.is_valid())
        self.assertIn("clinics", form.errors)
        self.assertTrue(ClinicForm({}, registry=registry, partial=True).is_valid())
        for selected in (["11"], ["11", "12"], [NO_CLINIC_VALUE]):
            with self.subTest(selected=selected):
                form = ClinicForm({"clinics": selected}, registry=registry)
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.cleaned_data["clinics"], selected)
        for partial in (False, True):
            form = ClinicForm(
                {"clinics": ["11", NO_CLINIC_VALUE]},
                registry=registry,
                partial=partial,
            )
            self.assertFalse(form.is_valid())
            self.assertIn("clinics", form.errors)
        self.assertEqual(
            list(form.fields["clinics"].choices)[-1],
            (NO_CLINIC_VALUE, NO_CLINIC_LABEL),
        )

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
    def test_consent_and_review_templates_use_expected_copy_and_actions(self):
        question = SimpleNamespace(
            code="IhaveRead",
            question_label="I have read this synthetic information sheet.",
            position=1,
        )
        section = SimpleNamespace(
            code="1ReadPDF",
            section_label="Synthetic participant information",
            information_link="synthetic-consent.pdf",
            information_text="<p>Configured synthetic consent details.</p>",
            information_media="<p>Configured synthetic media.</p>",
            questions=ConsentSelectionFormTests.QuestionList([question]),
        )
        other_question = SimpleNamespace(
            code="Another",
            question_label="Another synthetic consent statement.",
            position=1,
        )
        other_section = SimpleNamespace(
            code="2Other",
            section_label="Synthetic other heading",
            information_link="",
            information_text="<p>Other synthetic instructions.</p>",
            information_media="",
            questions=ConsentSelectionFormTests.QuestionList([other_question]),
        )
        sections = [section, other_section]
        form = ConsentSelectionForm(sections=sections)
        consent_name = ConsentSelectionForm.question_field_name(
            section.code, question.code
        )
        common = {
            "signup": SimpleNamespace(
                pk=uuid4(),
                signup_state=SignupWorkflow.SIGNUP_DRAFT,
                email_state=SignupWorkflow.EMAIL_UNVERIFIED,
                contact_email="synthetic@example.com",
                revision=3,
                payload={"contact": {}},
            ),
            "registry_code": "mnd",
        }
        consent_html = render_to_string(
            "signup/patient_continue.html",
            {
                **common,
                "step": "consent",
                "form": form,
                "consent_changed": False,
                "consent_field_groups": [
                    {
                        "section": section,
                        "fields": [(question, form[consent_name])],
                    },
                    {
                        "section": other_section,
                        "fields": [
                            (other_question, form["consent_2Other_Another"])
                        ],
                    },
                ],
            },
            request=self.request({}),
        )
        self.assertIn("/static/docs/synthetic-consent.pdf", consent_html)
        self.assertIn(
            'target="_blank" rel="noopener noreferrer">'
            "View or download the Participant Information Sheet (opens in a new tab)</a>",
            consent_html,
        )
        self.assertIn("Please select 'Consent to all'", consent_html)
        self.assertIn("consent_1ReadPDF_IhaveRead", consent_html)
        self.assertIn("consent_2Other_Another", consent_html)
        for hidden_copy in (
            section.section_label,
            other_section.section_label,
            "Configured synthetic consent details.",
            "Configured synthetic media.",
            "Other synthetic instructions.",
        ):
            self.assertNotIn(hidden_copy, consent_html)
        self.assertIn("Registration steps", consent_html)
        self.assertIn("Continue to review", consent_html)
        self.assertIn(
            '<legend class="visually-hidden">How would you like to decide?</legend>',
            consent_html,
        )
        self.assertNotIn("Your answers are saved with your signup.", consent_html)
        self.assertNotIn("Approving answers, verifying an email address", consent_html)
        self.assertNotIn("When you choose individual consents", consent_html)
        self.assertRegex(
            consent_html,
            r'<label class="mnd-choice mnd-consent-option mnd-consent-option-all">'
            r'<input type="radio" name="mode" value="all"',
        )
        self.assertRegex(
            consent_html,
            r'<label class="mnd-choice mnd-consent-option">'
            r'<input type="radio" name="mode" value="individual"',
        )

        invited_signup = SimpleNamespace(
            **vars(common["signup"]),
            registry=SimpleNamespace(code="mnd"),
            source_link=object(),
        )
        invited_response = signup_views._render_step(
            self.request({}),
            invited_signup,
            "consent",
            form=form,
            consent_sections=sections,
        )
        invited_html = invited_response.content.decode()
        self.assertIn("/static/docs/synthetic-consent.pdf", invited_html)
        self.assertIn(
            'target="_blank" rel="noopener noreferrer">'
            "View or download the Participant Information Sheet (opens in a new tab)</a>",
            invited_html,
        )
        self.assertIn("Please select 'Consent to all'", invited_html)
        self.assertNotIn(section.section_label, invited_html)
        self.assertNotIn(other_section.section_label, invited_html)
        self.assertNotIn("Configured synthetic consent details.", invited_html)
        self.assertIn("consent_1ReadPDF_IhaveRead", invited_html)
        self.assertIn("consent_2Other_Another", invited_html)
        self.assertIn("Confirm consent and continue", invited_html)
        self.assertIn('name="action" value="continue"', invited_html)
        self.assertIn("Save and continue later", invited_html)
        self.assertNotIn("Registration steps", invited_html)
        self.assertNotIn("Continue to review", invited_html)
        self.assertNotIn("?step=clinic", invited_html)
        with patch(
            "mnd.views.signup._consent_form",
            side_effect=ValidationError("Synthetic consent unavailable"),
        ):
            error_response = signup_views._render_step(
                self.request({}), invited_signup, "consent"
            )
        self.assertEqual(error_response.status_code, 503)
        self.assertIn(b"Synthetic consent unavailable", error_response.content)
        self.assertNotIn(b"Registration steps", error_response.content)

        review_html = render_to_string(
            "signup/patient_continue.html",
            {
                **common,
                "step": "review",
                "review_groups": [
                    {
                        "title": "Synthetic review section",
                        "step": "details",
                        "items": [
                            {"label": "Synthetic answer", "value": "Synthetic value"}
                        ],
                    }
                ],
            },
            request=self.request({}),
        )
        self.assertIn("Review your answers", review_html)
        self.assertIn("Synthetic value", review_html)
        self.assertIn("Submit answers", review_html)

        pending_html = render_to_string(
            "signup/patient_continue.html",
            {
                **common,
                "step": "pending",
                "email_sent": True,
            },
            request=self.request({}),
        )
        self.assertIn("A verification link has been sent", pending_html)
        self.assertIn("Email verification confirms access", pending_html)
        self.assertIn("No clinical record has been created", pending_html)

        verified_html = render_to_string(
            "signup/patient_continue.html",
            {
                **common,
                "step": "verified",
            },
            request=self.request({}),
        )
        self.assertIn("Email address verified", verified_html)
        self.assertIn("Your account has not yet been created", verified_html)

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
        self.assertEqual(form.external_neurologist_value, "13")

        selected = ClinicForm(
            {"clinics": ["11"], "other_option": "13"}, registry=object()
        )
        self.assertTrue(selected.external_neurologist_selected)
        self.assertTrue(selected.fields["physician"].required)
        self.assertFalse(selected.is_valid())
        self.assertIn("physician", selected.errors)

        selected_with_specialist = ClinicForm(
            {"clinics": ["11"], "other_option": "13", "physician": "Dr Example"},
            registry=object(),
        )
        self.assertTrue(selected_with_specialist.is_valid())

        another_option = ClinicForm(
            {"clinics": ["11"], "other_option": "12"}, registry=object()
        )
        self.assertFalse(another_option.fields["physician"].required)
        self.assertTrue(another_option.is_valid(), another_option.errors)

        partial_selection = ClinicForm(
            {"other_option": "13"}, registry=object(), partial=True
        )
        self.assertFalse(partial_selection.fields["physician"].required)
        self.assertFalse(partial_selection.fields["physician"].signup_optional)
        self.assertTrue(partial_selection.is_valid(), partial_selection.errors)

        html = render_to_string(
            "signup/draft_fields.html",
            {"step": "clinic", "form": selected},
        )
        carer_html = render_to_string(
            "signup/draft_fields.html",
            {"step": "clinic", "form": selected, "is_carer": True},
        )
        self.assertEqual(html, carer_html)
        self.assertIn("Current Specialist</label>", html)
        self.assertIn("data-external-specialist-option", html)
        self.assertIn("data-external-specialist-field", html)
        self.assertNotIn("data-external-specialist-field hidden", html)
        self.assertRegex(html, r'name="physician"[^>]* required')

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
        response = patient_continue_endpoint(
            self.request({"step": "details"}), self.signup.pk
        )
        self.assertRedirects(
            response, reverse("mnd_signup_resume_help"),
            fetch_redirect_response=False,
        )
        save.assert_not_called()

    @patch("mnd.views.signup._send_verification_email")
    @patch("mnd.views.signup.can_access_draft", return_value=False)
    @patch("mnd.views.signup.get_object_or_404")
    def test_unauthorized_user_cannot_submit_or_request_verification(
        self, get_signup, access, send_email
    ):
        get_signup.return_value = self.signup
        for data in (
            {"step": "review", "action": "submit", "revision": "1"},
            {"step": "pending", "action": "resend", "revision": "1"},
        ):
            with self.subTest(data=data):
                response = patient_continue_endpoint(self.request(data), self.signup.pk)
                self.assertRedirects(
                    response, reverse("mnd_signup_resume_help"),
                    fetch_redirect_response=False,
                )
        send_email.assert_not_called()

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

    @patch("mnd.views.signup.transaction.atomic", return_value=nullcontext())
    @patch("mnd.views.signup.reopen_signup_for_edit")
    @patch("mnd.views.signup.update_signup_payload")
    @patch("mnd.views.signup.can_access_draft", return_value=True)
    @patch("mnd.views.signup.get_object_or_404")
    def test_verified_submission_can_be_edited_before_account_creation(
        self, get_signup, access, save, reopen, atomic
    ):
        self.signup.signup_state = SignupWorkflow.SIGNUP_SUBMITTED
        self.signup.email_state = SignupWorkflow.EMAIL_VERIFIED
        self.signup.initiating_user_id = None
        get_signup.return_value = self.signup

        response = patient_continue_endpoint(
            self.request(
                {"step": "details", "action": "save", "revision": "1"}
            ),
            self.signup.pk,
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(reopen.call_args.kwargs["allow_verified"])
        self.assertEqual(save.call_args.args[1], 1)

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


@override_settings(
    SIGNUP_ACCESS_GATE_ENABLED=True,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="registry@example.com",
)
class CarerSignupJourneyTests(PatientAccountCreationTests):
    def setUp(self):
        super().setUp()
        Group.objects.get_or_create(name="Carer")

    def _email_token(self):
        link = re.search(r"https?://\S+", mail.outbox[-1].body).group()
        return link.split("#", 1)[1]

    @patch("mnd.views.carer_signup._send_invitation")
    def test_existing_email_is_reported_only_after_valid_carer_link(self, invite):
        get_user_model().objects.create_user(
            username="existing-carer",
            email="carer@example.test",
            password="Purple!Door52",
            is_active=True,
        )
        source = create_signup(
            self.registry,
            SignupWorkflow.ROLE_CARER,
            "CARER@example.test",
            "Carer",
            "mnd.carer.v1",
            payload={"contact": {"given_name": "Synthetic", "surname": "Carer", "phone": ""}},
        )
        source.signup_state = SignupWorkflow.SIGNUP_SUBMITTED
        source.save(update_fields=["signup_state"])
        token = issue_resume_token(source)
        url = reverse("signup_resume_link", args=[source.pk])
        initial_hash = source.original_session_key_hash
        self.assertNotContains(
            self.client.get(url), "associated with an existing account"
        )
        invalid = self.client.post(url, {"token": "invalid"})
        self.assertContains(invalid, "This link could not be used")
        self.assertNotContains(invalid, "associated with an existing account")
        self.assertIsNone(source.resume_tokens.get().used_at)

        response = self.client.post(url, {"token": token})
        self.assertContains(
            response, "associated with an existing account", status_code=409
        )
        self.assertContains(response, "MiNDAUS Data Curator", status_code=409)
        self.assertEqual(response["Referrer-Policy"], "same-origin")
        source.refresh_from_db()
        self.assertEqual(source.email_state, SignupWorkflow.EMAIL_UNVERIFIED)
        self.assertIsNone(source.initiating_user_id)
        self.assertEqual(source.original_session_key_hash, initial_hash)
        self.assertIsNotNone(source.resume_tokens.get().used_at)
        self.assertTrue(source.audit_events.filter(action="resume_account_conflict").exists())
        invite.assert_not_called()
        replay = self.client.post(url, {"token": token})
        self.assertContains(replay, "This link could not be used")
        self.assertNotContains(replay, "associated with an existing account")

    def _create_proposal(
        self, existing_carer=False, stop_after_invitation=False, sex="2"
    ):
        if existing_carer:
            carer = get_user_model().objects.create_user(
                username="carer@example.com", email="carer@example.com",
                password="Purple!Door52", is_active=True,
            )
            carer.registry.add(self.registry)
            carer.groups.add(Group.objects.get(name="Carer"))
            self.client.force_login(carer)
        url = reverse("mnd_carer_signup_start", args=["mnd"])
        with patch(
            "mnd.views.carer_signup.validate_recaptcha",
            return_value={"success": True},
        ):
            response = self.client.post(url, {
                "given_name": "Synthetic", "surname": "Carer",
                "email": "carer@example.com", "phone": "",
                "g-recaptcha-response": "synthetic",
            })
        self.assertEqual(response.status_code, 302)
        source = SignupWorkflow.objects.get(payload_schema="mnd.carer.v1")
        url = reverse("signup_continue", args=[source.pk])
        if existing_carer:
            with patch(
                "mnd.views.signup.validate_recaptcha",
                return_value={"success": True},
            ):
                response = self.client.post(
                    reverse("mnd_signup_resume_help"),
                    {
                        "email": "carer@example.com", "surname": "Carer",
                        "g-recaptcha-response": "synthetic",
                    },
                )
            self.assertEqual(response.status_code, 200)
            response = self.client.post(
                reverse("signup_resume_link", args=[source.pk]),
                {"token": self._email_token()},
            )
            self.assertEqual(response.status_code, 302)
        steps = [
            ("details", {
                "given_name": "Proposed", "surname": "Patient",
                "email": "patient@example.com",
                "dob_day": "2", "dob_month": "1", "dob_year": "2000",
                "sex": sex, "postcode": "4000", "indigenous": "prefer_not",
            }),
            ("diagnosis", {
                "diagnosis_year": "2020", "diagnosis_type": "synthetic",
            }),
            ("clinic", {
                "clinics": [str(self.clinic.pk)], "other_option": "none",
                "physician": "Synthetic physician",
            }),
        ]
        for step, values in steps:
            source.refresh_from_db()
            response = self.client.post(url, {
                **values, "step": step, "action": "continue",
                "revision": source.revision,
            })
            self.assertEqual(response.status_code, 302, response.content[:2000])
        source.refresh_from_db()
        response = self.client.post(url, {
            "step": "review", "action": "submit", "revision": source.revision,
        })
        self.assertEqual(response.status_code, 200, response.content[:2000])
        if not existing_carer:
            self.assertEqual(len(mail.outbox), 1)
            self.assertEqual(mail.outbox[-1].to, ["carer@example.com"])
            token = self._email_token()
            response = self.client.post(
                reverse("signup_resume_link", args=[source.pk]), {"token": token}
            )
            self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[-1].to, ["patient@example.com"])
        draft = SignupReviewDraft.objects.get(source=source).draft
        if stop_after_invitation:
            return source, draft, self._email_token()
        participant = Client()
        response = participant.post(
            reverse("signup_resume_link", args=[draft.pk]),
            {"token": self._email_token()},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("signup_continue", args=[draft.pk]))
        response = participant.post(
            reverse("signup_account_setup", args=[draft.pk]),
            {"new_password1": "Purple!Door52", "new_password2": "Purple!Door52",
             "revision": draft.revision},
        )
        self.assertEqual(response.status_code, 409, response.content[:2000])
        source.refresh_from_db()
        draft.refresh_from_db()
        self.assertIsNone(source.patient_user_id)
        return source, draft, participant

    def _complete_participant(self, draft, participant):
        draft.refresh_from_db()
        return participant.post(
            reverse("signup_account_setup", args=[draft.pk]),
            {"new_password1": "Purple!Door52", "new_password2": "Purple!Door52",
             "revision": draft.revision},
        )

    def test_rejection_starts_independent_patient_entry(self):
        source, draft, participant = self._create_proposal()
        url = reverse("signup_continue", args=[draft.pk])
        self.assertRedirects(
            Client().get(url),
            reverse("mnd_signup_resume_help"),
            fetch_redirect_response=False,
        )
        self.assertContains(participant.get(url), "Proposed")
        stale = participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision + 1,
            "decision": "approved",
        })
        self.assertEqual(stale.status_code, 409)
        response = participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "decision": "rejected",
        })
        self.assertEqual(response.status_code, 302)
        source.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(source.patient_review_state, SignupWorkflow.REVIEW_REJECTED)
        self.assertEqual(draft.payload, {})
        self.assertEqual(source.carer_access_state, SignupWorkflow.ACCESS_NOT_REQUESTED)
        self.assertContains(participant.get(url), "have not been copied")
        response = participant.post(url, {
            "revision": draft.revision, "given_name": "Independent",
            "surname": "Participant", "email": "patient@example.com", "phone": "",
        })
        self.assertEqual(response.status_code, 302, response.content[:2000])
        draft.refresh_from_db()
        self.assertEqual(draft.payload["contact"]["given_name"], "Independent")
        self.assertNotIn("details", draft.payload)
        self.assertEqual(draft.contact_surname, "participant")
        for step, values in (
            ("details", {
                "dob_day": "3", "dob_month": "2", "dob_year": "1999",
                "sex": "2", "postcode": "4000", "indigenous": "no",
            }),
            ("diagnosis", {"diagnosis_year": "2021"}),
            ("clinic", {"clinics": [NO_CLINIC_VALUE], "other_option": "none"}),
            ("consent", {"mode": "all"}),
        ):
            draft.refresh_from_db()
            response = participant.post(url, {
                **values, "step": step, "action": "continue",
                "revision": draft.revision,
            })
            self.assertEqual(response.status_code, 302, response.content[:2000])
        draft.refresh_from_db()
        response = self._complete_participant(draft, participant)
        self.assertContains(response, "Thank you for registering")
        self.assertContains(response, 'href="/patients/mnd/patient"')
        source.refresh_from_db()
        patient = Patient.objects.get(user=source.patient_user)
        self.assertEqual(patient.given_names, "Independent")
        self.assertEqual(patient.family_name.casefold(), "participant")
        report = ClinicalData.objects.get(collection="cdes", django_id=patient.pk)
        copied = {
            entry["code"]: entry["value"]
            for entry in report.data["forms"][0]["sections"][0]["cdes"]
        }
        self.assertEqual(copied["mndSignupGivenName"], "Independent")
        self.assertIsNone(patient.carer_id)
        self.assertEqual(len(mail.outbox), 2)

    def test_approval_consent_and_carer_access_are_separate(self):
        from rdrf.security.security_checks import can_sign_consent

        source, draft, participant = self._create_proposal()
        url = reverse("signup_continue", args=[draft.pk])
        response = participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "decision": "approved",
        })
        self.assertEqual(response.status_code, 302, response.content[:2000])
        source.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(source.carer_access_state, SignupWorkflow.ACCESS_NOT_REQUESTED)
        self.assertIsNone(source.patient_user_id)
        response = participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "access": "yes",
        })
        self.assertEqual(response.status_code, 302, response.content[:2000])
        source.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(source.carer_access_state, SignupWorkflow.ACCESS_PENDING)
        self.assertIsNone(source.patient_user_id)
        response = participant.post(url, {
            "step": "consent", "action": "continue",
            "revision": draft.revision, "mode": "all",
        })
        self.assertEqual(response.status_code, 302, response.content[:2000])
        draft.refresh_from_db()
        self.assertEqual(response["Location"], reverse("signup_account_setup", args=[draft.pk]))
        self.assertIsNone(source.patient_user_id)
        self.assertEqual(len(mail.outbox), 2)
        with patch("rdrf.services.signup.send_mail", return_value=0):
            response = self._complete_participant(draft, participant)
        self.assertRedirects(
            response, reverse("mnd_carer_access_resend", args=[draft.pk]),
            fetch_redirect_response=False,
        )
        response = participant.get(response["Location"])
        self.assertContains(response, "invitation could not be sent", status_code=503)
        source.refresh_from_db()
        patient = Patient.objects.get(user=source.patient_user)
        self.assertIsNone(patient.carer_id)
        response = participant.post(
            reverse("mnd_carer_access_resend", args=[draft.pk])
        )
        self.assertContains(response, "Thank you for registering")
        self.assertContains(response, "An invitation has been sent")
        self.assertEqual(mail.outbox[-1].to, ["carer@example.com"])
        access_draft = SignupReviewDraft.objects.get(source=draft).draft
        token = self._email_token()
        response = self.client.post(
            reverse("signup_resume_link", args=[access_draft.pk]), {"token": token}
        )
        self.assertEqual(response.status_code, 302)
        response = self.client.post(
            reverse("signup_account_setup", args=[access_draft.pk]),
            {"new_password1": "Purple!Door52", "new_password2": "Purple!Door52"},
        )
        self.assertEqual(response.status_code, 302, response.content[:2000])
        self.assertTrue(self.client.login(
            username="carer@example.com", password="Purple!Door52"
        ))
        access_draft.refresh_from_db()
        access_url = reverse("signup_continue", args=[access_draft.pk])
        self.assertEqual(participant.post(access_url, {
            "revision": access_draft.revision,
        }).status_code, 403)
        self.assertEqual(self.client.post(access_url, {
            "revision": access_draft.revision + 1,
        }).status_code, 409)
        patient.refresh_from_db()
        self.assertIsNone(patient.carer_id)
        response = self.client.post(access_url, {"revision": access_draft.revision})
        self.assertEqual(response.status_code, 302, response.content[:2000])
        patient.refresh_from_db()
        source.refresh_from_db()
        self.assertEqual(patient.carer.email, "carer@example.com")
        self.assertTrue(can_sign_consent(patient.carer, patient))
        self.assertEqual(source.carer_access_state, SignupWorkflow.ACCESS_APPROVED)

    @override_settings(SIGNUP_ACCESS_GATE_ENABLED=False)
    def test_carer_start_is_disabled_with_signup_gate(self):
        response = self.client.get(
            reverse("mnd_carer_signup_start", args=["mnd"])
        )
        self.assertEqual(response.status_code, 404)

    def test_existing_carer_verifies_each_access_invitation(self):
        source, draft, participant = self._create_proposal(existing_carer=True)
        url = reverse("signup_continue", args=[draft.pk])
        self.assertEqual(participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "decision": "approved",
        }).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "access": "yes",
        }).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(participant.post(url, {
            "step": "consent", "action": "continue",
            "revision": draft.revision, "mode": "all",
        }).status_code, 302)
        draft.refresh_from_db()
        response = self._complete_participant(draft, participant)
        self.assertContains(response, "Thank you for registering")
        self.assertContains(response, "An invitation has been sent")
        source.refresh_from_db()
        patient = Patient.objects.get(user=source.patient_user)
        self.assertIsNone(patient.carer_id)
        access_draft = SignupReviewDraft.objects.get(source=draft).draft
        token = self._email_token()
        anonymous = Client().post(
            reverse("signup_resume_link", args=[access_draft.pk]), {"token": token}
        )
        self.assertContains(anonymous, "This link could not be used")
        self.assertNotContains(anonymous, "associated with an existing account")
        self.assertEqual(self.client.post(
            reverse("signup_continue", args=[access_draft.pk]),
            {"revision": access_draft.revision},
        ).status_code, 403)
        response = self.client.post(
            reverse("signup_resume_link", args=[access_draft.pk]), {"token": token}
        )
        self.assertEqual(response.status_code, 302)
        access_draft.refresh_from_db()
        response = self.client.post(
            reverse("signup_continue", args=[access_draft.pk]),
            {"revision": access_draft.revision},
        )
        self.assertEqual(response.status_code, 302, response.content[:2000])
        patient.refresh_from_db()
        self.assertEqual(patient.carer.email, "carer@example.com")
        self.assertEqual(get_user_model().objects.filter(
            email__iexact="carer@example.com"
        ).count(), 1)

    def test_same_participant_and_carer_email_is_rejected(self):
        from mnd.forms.signup import CarerPatientDetailsForm

        form = CarerPatientDetailsForm({
            "given_name": "Synthetic", "surname": "Patient",
            "email": "CARER@EXAMPLE.COM",
            "dob_day": "2", "dob_month": "1", "dob_year": "2000",
            "sex": "2", "postcode": "4000", "indigenous": "prefer_not",
        }, carer_email="carer@example.com")
        self.assertFalse(form.is_valid())
        self.assertIn("email", form.errors)

    def test_approval_without_access_never_invites_or_links_carer(self):
        source, draft, participant = self._create_proposal(sex="another_term")
        url = reverse("signup_continue", args=[draft.pk])
        self.assertContains(participant.get(url), "Another term")
        self.assertEqual(participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "decision": "approved",
        }).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "access": "no",
        }).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(participant.post(url, {
            "step": "consent", "action": "continue",
            "revision": draft.revision, "mode": "all",
        }).status_code, 302)
        draft.refresh_from_db()
        self.assertContains(
            self._complete_participant(draft, participant),
            "Thank you for registering",
        )
        source.refresh_from_db()
        patient = Patient.objects.get(user=source.patient_user)
        self.assertEqual(patient.sex, "3")
        draft.refresh_from_db()
        self.assertEqual(draft.payload["details"]["sex"], "another_term")
        report = ClinicalData.objects.get(collection="cdes", django_id=patient.pk)
        values = {
            entry["code"]: entry["value"]
            for entry in report.data["forms"][0]["sections"][0]["cdes"]
        }
        self.assertEqual(values["mndSignupSex"], "Another term")
        self.assertEqual(source.carer_access_state, SignupWorkflow.ACCESS_NOT_REQUESTED)
        self.assertIsNone(patient.carer_id)
        self.assertFalse(SignupReviewDraft.objects.filter(source=draft).exists())
        self.assertEqual(len(mail.outbox), 2)

    def test_password_setup_requires_verified_session_and_current_revision(self):
        source, draft, participant = self._create_proposal()
        url = reverse("signup_continue", args=[draft.pk])
        self.assertEqual(participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "decision": "approved",
        }).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "access": "no",
        }).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(participant.post(url, {
            "step": "consent", "action": "continue",
            "revision": draft.revision, "mode": "all",
        }).status_code, 302)
        draft.refresh_from_db()
        setup = reverse("signup_account_setup", args=[draft.pk])
        values = {
            "new_password1": "Purple!Door52", "new_password2": "Purple!Door52",
            "revision": draft.revision - 1,
        }
        self.assertEqual(participant.post(setup, values).status_code, 409)
        values["revision"] = draft.revision
        self.assertEqual(Client().post(setup, values).status_code, 403)
        source.refresh_from_db()
        self.assertIsNone(source.patient_user_id)
        self.assertFalse(get_user_model().objects.filter(email="patient@example.com").exists())

    def test_account_created_after_invitation_is_not_merged(self):
        source, draft, participant = self._create_proposal()
        url = reverse("signup_continue", args=[draft.pk])
        self.assertEqual(participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "decision": "approved",
        }).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "access": "no",
        }).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(participant.post(url, {
            "step": "consent", "action": "continue",
            "revision": draft.revision, "mode": "all",
        }).status_code, 302)
        existing = get_user_model().objects.create_user(
            username="patient@example.com", email="patient@example.com",
            password="Purple!Door52", is_active=True,
        )
        self.assertEqual(self._complete_participant(draft, participant).status_code, 409)
        source.refresh_from_db()
        self.assertIsNone(source.patient_user_id)
        self.assertFalse(Patient.objects.filter(user=existing).exists())
        self.assertEqual(get_user_model().objects.filter(email="patient@example.com").count(), 1)

    def test_existing_participant_account_is_not_linked(self):
        source, draft, token = self._create_proposal(stop_after_invitation=True)
        existing = get_user_model().objects.create_user(
            username="patient@example.com", email="patient@example.com",
            password="Purple!Door52", is_active=True,
        )
        participant = Client()
        link = reverse("signup_resume_link", args=[draft.pk])
        self.assertContains(participant.get(link), "contact support")
        self.assertEqual(participant.post(link, {"token": token}).status_code, 200)
        participant.force_login(existing)
        self.assertEqual(participant.post(link, {"token": token}).status_code, 409)
        draft.refresh_from_db()
        source.refresh_from_db()
        self.assertIsNone(draft.initiating_user_id)
        self.assertIsNone(source.patient_user_id)
        self.assertEqual(
            get_user_model().objects.filter(email__iexact="patient@example.com").count(),
            1,
        )

    def test_submitted_patient_answers_can_be_edited_and_resubmitted(self):
        source, draft, participant = self._create_proposal()
        url = reverse("signup_continue", args=[draft.pk])
        self.assertEqual(participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "decision": "approved",
        }).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(participant.post(url, {
            "revision": draft.revision, "source_revision": source.revision,
            "access": "no",
        }).status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(participant.post(url, {
            "step": "consent", "action": "continue",
            "revision": draft.revision, "mode": "all",
        }).status_code, 302)
        draft.refresh_from_db()
        revision = draft.revision
        self.assertEqual(participant.get(url + "?step=diagnosis").status_code, 200)
        response = participant.post(url, {
            "step": "diagnosis", "action": "continue",
            "revision": revision, "diagnosis_year": "2022",
        })
        self.assertEqual(response.status_code, 302, response.content[:2000])
        draft.refresh_from_db()
        source.refresh_from_db()
        self.assertEqual(draft.signup_state, SignupWorkflow.SIGNUP_DRAFT)
        self.assertEqual(draft.email_state, SignupWorkflow.EMAIL_VERIFIED)
        self.assertEqual(draft.payload["diagnosis"]["diagnosis_year"], 2022)
        self.assertEqual(source.accepted_revision, source.revision)
        self.assertEqual(participant.post(url, {
            "step": "diagnosis", "action": "continue",
            "revision": revision, "diagnosis_year": "2023",
        }).status_code, 409)

    def test_carer_can_change_contact_before_verification(self):
        with patch(
            "mnd.views.carer_signup.validate_recaptcha",
            return_value={"success": True},
        ):
            self.client.post(reverse("mnd_carer_signup_start", args=["mnd"]), {
                "given_name": "Synthetic", "surname": "Carer",
                "email": "carer@example.com", "phone": "",
                "g-recaptcha-response": "synthetic",
            })
        source = SignupWorkflow.objects.get(payload_schema="mnd.carer.v1")
        old_token = issue_resume_token(source)
        response = self.client.post(reverse("signup_continue", args=[source.pk]), {
            "step": "contact", "action": "continue", "revision": source.revision,
            "given_name": "Synthetic", "surname": "Carer",
            "email": "new-carer@example.com", "phone": "",
        })
        self.assertEqual(response.status_code, 302, response.content[:2000])
        source.refresh_from_db()
        self.assertEqual(source.contact_email, "new-carer@example.com")
        self.assertEqual(source.email_state, SignupWorkflow.EMAIL_UNVERIFIED)
        response = Client().post(
            reverse("signup_resume_link", args=[source.pk]), {"token": old_token}
        )
        self.assertContains(response, "could not be used")
