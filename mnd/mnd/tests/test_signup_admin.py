from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.views import redirect_to_login
from django.core.paginator import Paginator
from django.db import DatabaseError
from django.http import HttpResponse
from django.template import Context, Engine
from django.test import (
    Client,
    RequestFactory,
    SimpleTestCase,
    TestCase,
    override_settings,
)
from django.urls import reverse
from rdrf.models.definition.models import (
    ConsentQuestion,
    ConsentSection,
    Registry,
)
from rdrf.models.workflow_models import SignupWorkflow
from registry.groups.models import WorkingGroup

from mnd.views.signup import PATIENT_SCHEMA, _consent_version
from mnd.views.signup_admin import (
    SignupEmailSearchForm,
    _consent_summary,
    _signup_row,
    in_progress_signups,
)


def section(code, *questions):
    return SimpleNamespace(
        code=code,
        questions=SimpleNamespace(
            all=lambda: [
                SimpleNamespace(code=question) for question in questions
            ]
        ),
    )


class SignupAdminTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.admin = SimpleNamespace(
            pk=42,
            is_authenticated=True,
            is_active=True,
            is_staff=True,
            is_superuser=True,
        )

    def request(self, user):
        request = self.factory.get("/admin/mnd/in-progress-signups/")
        request.user = user
        return request

    def signup_template(self):
        templates = Path(__file__).resolve().parents[1] / "templates"
        engine = Engine(
            loaders=[
                (
                    "django.template.loaders.locmem.Loader",
                    {
                        "rdrf_cdes/base.html": "{% block content %}{% endblock %}"
                    },
                ),
                ("django.template.loaders.filesystem.Loader", [str(templates)]),
            ],
            libraries={
                "i18n": "django.templatetags.i18n",
                "static": "django.templatetags.static",
            },
        )
        return engine.get_template("signup/admin_in_progress.html")

    @patch("mnd.views.signup_admin.LogEntry.objects.create")
    def test_redirects_non_superusers_and_audits_without_answers(self, audit):
        user = SimpleNamespace(
            pk=43,
            is_authenticated=True,
            is_active=True,
            is_staff=True,
            is_superuser=False,
        )
        response = in_progress_signups(self.request(user))
        self.assertRedirects(
            response,
            f"{reverse('admin:login')}?next={reverse('admin:index')}",
            fetch_redirect_response=False,
        )
        self.assertEqual(audit.call_args.kwargs["user_id"], 43)
        self.assertIn("denied", audit.call_args.kwargs["change_message"])
        self.assertNotIn("payload", str(audit.call_args))

        login_request = self.factory.get(
            reverse("admin:login"), {"next": reverse("admin:index")}
        )
        login_request.user = user
        self.assertRedirects(
            admin.site.login(login_request),
            redirect_to_login(reverse("admin:index"))["Location"],
            fetch_redirect_response=False,
        )

    @patch("mnd.views.signup_admin.LogEntry.objects.create")
    def test_denial_does_not_forward_query_parameters(self, audit):
        user = SimpleNamespace(
            pk=43,
            is_authenticated=True,
            is_active=True,
            is_staff=False,
            is_superuser=False,
        )
        request = self.factory.get(
            "/admin/mnd/in-progress-signups/",
            {"email": "synthetic@example.com"},
        )
        request.user = user
        response = in_progress_signups(request)
        self.assertNotIn("synthetic", response["Location"])
        self.assertNotIn("synthetic", str(audit.call_args))

    @patch("mnd.views.signup_admin.logger.warning")
    @patch("mnd.views.signup_admin.LogEntry.objects.create")
    def test_redirects_anonymous_user_without_a_database_actor(
        self, audit, warning
    ):
        response = in_progress_signups(self.request(AnonymousUser()))
        self.assertRedirects(
            response,
            f"{reverse('admin:login')}?next={reverse('admin:index')}",
            fetch_redirect_response=False,
        )
        audit.assert_not_called()
        warning.assert_called_once()

    @patch("mnd.views.signup_admin.LogEntry.objects.create")
    def test_does_not_serve_answers_when_audit_write_fails(self, audit):
        audit.side_effect = DatabaseError("audit unavailable")
        with self.assertRaises(DatabaseError):
            in_progress_signups(self.request(self.admin))

    @patch("mnd.views.signup_admin.render", return_value=HttpResponse())
    @patch("mnd.views.signup_admin.SignupWorkflow.objects")
    @patch("mnd.views.signup_admin.Registry.objects")
    @patch("mnd.views.signup_admin.LogEntry.objects.create")
    def test_list_is_scoped_to_in_progress_mindaus_signups(
        self, audit, registries, workflows, render
    ):
        registries.filter.return_value.first.return_value = None
        signup = SignupWorkflow(
            id=uuid4(),
            payload_schema=PATIENT_SCHEMA,
            payload={"contact": {"given_name": "Synthetic"}},
        )
        workflows.filter.return_value.order_by.return_value = [signup]
        response = in_progress_signups(self.request(self.admin))
        self.assertEqual(response.status_code, 200)
        workflows.filter.assert_called_once_with(
            registry__code="mnd",
            signup_state__in=("draft", "submitted", "finalising"),
        )
        context = render.call_args.args[2]
        self.assertIn(
            ("Given name", "Synthetic"), context["rows"][0]["answers"]
        )
        self.assertIn("allowed", audit.call_args.kwargs["change_message"])
        self.assertNotIn("Synthetic", str(audit.call_args))
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_partial_answers_and_unknown_schema_are_not_misrepresented(self):
        signup = SignupWorkflow(
            payload_schema=PATIENT_SCHEMA,
            payload={
                "details": {"dob_year": 1980},
                "clinic": {"clinics": ["17", "99"], "other_option": "none"},
                "unexpected": {"answer": "not displayed"},
            },
        )
        choices = {
            ("clinic", "clinics"): {"17": "Synthetic clinic"},
            ("clinic", "other_option"): {"none": "Neither"},
        }
        row = _signup_row(signup, [], None, choices)
        answers = dict(row["answers"])
        self.assertEqual(answers["Birth year"], "1980")
        self.assertEqual(answers["Birth day"], "Not answered")
        self.assertEqual(
            answers["Clinics"], "Synthetic clinic, Unrecognised code: 99"
        )
        self.assertEqual(answers["Other clinic option"], "Neither")
        self.assertTrue(row["unsupported_data"])
        self.assertNotIn("not displayed", str(row))

        signup.payload_schema = "unknown"
        row = _signup_row(signup, [], None, choices)
        self.assertEqual(row["answers"], [])
        self.assertEqual(row["consent"], "Unsupported schema")

    def test_consent_counts_indicate_missing_changed_and_invalid_data(self):
        sections = [section("s", "one", "two")]
        self.assertEqual(
            _consent_summary({}, sections, "current"), "Not recorded"
        )
        payload = {
            "consent": {
                "version": "old",
                "answers": {"s": {"one": True}},
            }
        }
        summary = _consent_summary(payload, sections, "current")
        self.assertIn("1 affirmative", summary)
        self.assertIn("definition changed", summary)
        self.assertIn("1 missing", summary)
        payload["consent"]["answers"]["s"]["two"] = False
        payload["consent"]["version"] = "current"
        summary = _consent_summary(payload, sections, "current")
        self.assertEqual(
            summary, "1 affirmative; choices recorded for current definition"
        )
        payload["consent"]["answers"]["s"]["two"] = "no"
        self.assertEqual(
            _consent_summary(payload, sections, "current"),
            "Unsupported consent data",
        )

    def test_table_escapes_answers_and_omits_individual_consent(self):
        signup = SignupWorkflow(
            id=uuid4(),
            contact_email="synthetic@example.com",
            payload_schema=PATIENT_SCHEMA,
            payload={
                "contact": {"given_name": "<script>synthetic</script>"},
                "consent": {
                    "version": "current",
                    "answers": {"s": {"private-choice": True}},
                },
            },
        )
        row = _signup_row(
            signup, [section("s", "private-choice")], "current", {}
        )
        html = self.signup_template().render(
            Context(
                {"rows": [row], "page": SimpleNamespace(has_other_pages=False)}
            )
        )
        self.assertIn("&lt;script&gt;synthetic&lt;/script&gt;", html)
        self.assertNotIn("<script>synthetic</script>", html)
        self.assertIn("1 affirmative", html)
        self.assertNotIn("private-choice", html)

    def test_search_toolbar_preserves_filter_for_page_navigation(self):
        form = SignupEmailSearchForm({"email": "Synthetic@example.com"})
        page = Paginator(list(range(26)), 25).page(1)
        html = self.signup_template().render(
            Context({"rows": [], "page": page, "search_form": form})
        )
        self.assertIn('id="changelist-search" method="post"', html)
        self.assertIn('id="searchbar"', html)
        self.assertIn('for="searchbar"', html)
        self.assertIn('name="email" value="Synthetic@example.com"', html)
        self.assertIn('name="page" value="2"', html)
        self.assertNotIn("?email=", html)


class SignupAdminDatabaseTests(TestCase):
    def test_real_request_scopes_rows_and_records_reads_and_denials(self):
        registry = Registry.objects.create(code="mnd")
        other_registry = Registry.objects.create(code="other")
        consent_section = ConsentSection.objects.create(
            registry=registry,
            code="S",
            section_label="Synthetic consent section",
            validation_rule="Read",
        )
        ConsentQuestion.objects.create(
            section=consent_section,
            code="Read",
            question_label="Private synthetic consent label",
            position=1,
        )
        clinic = WorkingGroup.objects.create(
            registry=registry, name="Synthetic clinic"
        )
        payload = {
            "contact": {"given_name": "Visible synthetic"},
            "clinic": {"clinics": [str(clinic.pk)]},
            "consent": {
                "version": _consent_version([consent_section]),
                "answers": {"S": {"Read": True}},
            },
        }
        for owner, state, name in (
            (registry, SignupWorkflow.SIGNUP_DRAFT, "Visible synthetic"),
            (registry, SignupWorkflow.SIGNUP_COMPLETE, "Completed synthetic"),
            (other_registry, SignupWorkflow.SIGNUP_DRAFT, "Other synthetic"),
        ):
            SignupWorkflow.objects.create(
                registry=owner,
                initiating_role=SignupWorkflow.ROLE_PATIENT,
                contact_email="synthetic@example.com",
                contact_surname="Synthetic",
                payload_schema=PATIENT_SCHEMA,
                payload=(
                    payload
                    if name == "Visible synthetic"
                    else {"contact": {"given_name": name}}
                ),
                signup_state=state,
            )
        admin = get_user_model().objects.create_superuser(
            username="synthetic-admin",
            email="synthetic-admin@example.com",
            password="Synthetic!Pass52",
            is_active=True,
        )
        self.client.force_login(admin)
        url = reverse("mnd_in_progress_signups")
        self.assertContains(self.client.get(reverse("admin:index")), url)
        response = self.client.get(url)
        self.assertContains(response, "Visible synthetic")
        self.assertContains(response, "Synthetic clinic")
        self.assertContains(response, "1 affirmative")
        self.assertNotContains(response, "Private synthetic consent label")
        self.assertNotContains(response, "Completed synthetic")
        self.assertNotContains(response, "Other synthetic")
        entry = LogEntry.objects.get(user=admin)
        self.assertIn("allowed", entry.change_message)
        self.assertNotIn("synthetic@example.com", entry.change_message)

        staff = get_user_model().objects.create_user(
            username="synthetic-staff",
            email="synthetic-staff@example.com",
            password="Synthetic!Pass52",
            is_active=True,
            is_staff=True,
        )
        self.client.force_login(staff)
        self.assertRedirects(
            self.client.get(url),
            f"{reverse('admin:login')}?next={reverse('admin:index')}",
            fetch_redirect_response=False,
        )
        self.assertIn("denied", LogEntry.objects.get(user=staff).change_message)

    @override_settings(CSRF_FAILURE_VIEW="django.views.csrf.csrf_failure")
    def test_email_search_and_pagination_preserve_scope_and_privacy(self):
        registry = Registry.objects.create(code="mnd")
        other = Registry.objects.create(code="other")
        signups = [
            SignupWorkflow(
                registry=registry,
                initiating_role=SignupWorkflow.ROLE_PATIENT,
                contact_email=f"matching{number}@example.com",
                contact_surname="Synthetic",
                payload_schema=PATIENT_SCHEMA,
            )
            for number in range(27)
        ]
        signups.extend(
            [
                SignupWorkflow(
                    registry=registry,
                    initiating_role=SignupWorkflow.ROLE_PATIENT,
                    contact_email="different@example.com",
                    contact_surname="Synthetic",
                    payload_schema=PATIENT_SCHEMA,
                ),
                SignupWorkflow(
                    registry=registry,
                    initiating_role=SignupWorkflow.ROLE_PATIENT,
                    contact_email="matching-complete@example.com",
                    contact_surname="Synthetic",
                    payload_schema=PATIENT_SCHEMA,
                    signup_state=SignupWorkflow.SIGNUP_COMPLETE,
                ),
                SignupWorkflow(
                    registry=other,
                    initiating_role=SignupWorkflow.ROLE_PATIENT,
                    contact_email="matching-other@example.com",
                    contact_surname="Synthetic",
                    payload_schema=PATIENT_SCHEMA,
                ),
            ]
        )
        SignupWorkflow.objects.bulk_create(signups)
        admin = get_user_model().objects.create_superuser(
            username="synthetic-admin",
            email="synthetic-admin@example.com",
            password="Synthetic!Pass52",
            is_active=True,
        )
        client = Client(enforce_csrf_checks=True)
        client.force_login(admin)
        url = reverse("mnd_in_progress_signups")
        first = client.get(url)
        self.assertEqual(first.context["page"].paginator.count, 28)
        self.assertEqual(len(first.context["rows"]), 25)
        self.assertContains(first, "Page 1 of 2")
        self.assertEqual(
            client.post(url, {"email": "matching"}).status_code, 403
        )
        csrf = client.cookies[settings.CSRF_COOKIE_NAME].value
        response = client.post(
            url, {"email": "  MATCHING  ", "page": "1"}, HTTP_X_CSRFTOKEN=csrf
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page"].paginator.count, 27)
        self.assertEqual(len(response.context["rows"]), 25)
        self.assertContains(response, "Page 1 of 2")
        self.assertNotContains(response, "matching-complete@example.com")
        self.assertNotContains(response, "matching-other@example.com")
        self.assertNotIn("MATCHING", response.wsgi_request.get_full_path())

        second = client.post(
            url, {"email": "MATCHING", "page": "2"}, HTTP_X_CSRFTOKEN=csrf
        )
        self.assertEqual(len(second.context["rows"]), 2)
        self.assertContains(second, "Page 2 of 2")
        first_ids = {row["signup"].pk for row in response.context["rows"]}
        second_ids = {row["signup"].pk for row in second.context["rows"]}
        self.assertFalse(first_ids & second_ids)
        self.assertEqual(len(first_ids | second_ids), 27)
        self.assertNotIn("MATCHING", str(list(LogEntry.objects.values())))

        no_matches = client.post(
            url, {"email": "not-found"}, HTTP_X_CSRFTOKEN=csrf
        )
        self.assertEqual(no_matches.context["page"].paginator.count, 0)
        self.assertContains(no_matches, "No matching in-progress signups.")
        cleared = client.get(url)
        self.assertEqual(cleared.context["page"].paginator.count, 28)
        invalid = client.post(url, {"email": "x" * 255}, HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(invalid.status_code, 400)
        self.assertContains(
            invalid,
            "Ensure this value has at most 254 characters",
            status_code=400,
        )
