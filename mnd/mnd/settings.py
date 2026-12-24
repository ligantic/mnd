# flake8: noqa
import os

from rdrf.settings import *
import mnd
from mnd.security.url_whitelist import MND_WHITELISTED_URLS


FALLBACK_REGISTRY_CODE = "mnd"
LOCALE_PATHS = env.getlist("locale_paths", ["/data/translations/locale"])

# Adding this project's app first, so that its templates overrides base templates
INSTALLED_APPS = [
    FALLBACK_REGISTRY_CODE,
] + INSTALLED_APPS

ROOT_URLCONF = "%s.urls" % FALLBACK_REGISTRY_CODE

SEND_ACTIVATION_EMAIL = False

PROJECT_TITLE = env.get("project_title", "MiNDAUS Registry")
PROJECT_TITLE_LINK = "login_router"

PROJECT_LOGO = env.get("project_logo", "images/mnd/MiNDAUS-Registry-Logo.png")

# Registration customisation (if any) goes here
# REGISTRATION_CLASS = "mnd.custom_registration.CustomRegistration"
SIGNUP_ACCESS_GATE_ENABLED = env.get("signup_access_gate_enabled", True)
SIGNUP_CONTINUE_HANDLER = "mnd.views.signup.continue_signup"
SIGNUP_EMAIL_CONTENT_HANDLER = "mnd.signup_emails.signup_email_content"
MND_SIGNUP_CSRF_FALLBACK_VIEW = CSRF_FAILURE_VIEW
CSRF_FAILURE_VIEW = "mnd.views.signup.signup_csrf_failure"

VERSION = env.get("app_version", "%s (mnd)" % mnd.VERSION)

CURATOR_EMAIL = env.get("curator_email", "mindaus@mndaustralia.org.au")

PDF_TEMPLATES_PATH = f"{os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}/mnd/templates/pdf_export"

# Content Security Policy
CSP_CHILD_SRC = ["'self'", "https://www.youtube.com"]
if "https://fonts.googleapis.com" not in CSP_STYLE_SRC:
    CSP_STYLE_SRC = [*CSP_STYLE_SRC, "https://fonts.googleapis.com"]
if "https://fonts.gstatic.com" not in CSP_FONT_SRC:
    CSP_FONT_SRC = [*CSP_FONT_SRC, "https://fonts.gstatic.com"]

# Currently using registration from base TRRF as-is, but keeping these for future reference
#
# REGISTRATION_FORM = 'mnd.forms.mnd_registration_form.MNDRegistrationForm'
# REGISTRATION_CLASS = 'mnd.registry.groups.registration.mnd_registration.MNDRegistration'

STRONGHOLD_PUBLIC_URLS += (r"/(?P<registry_code>\w+)/carer_registration/?$",)
STRONGHOLD_PUBLIC_URLS += (r"^/mnd/signup/carer/$",)

SECURITY_WHITELISTED_URLS += MND_WHITELISTED_URLS

MIMS_API_KEY = env.get("mims_api_key", "")
MIMS_CLIENT_ID = env.get("mims_client_id", "")
MIMS_CLIENT_SECRET = env.get("mims_client_secret", "")
MIMS_ENDPOINT = env.get("mims_endpoint", "")
EXTRA_WIDGETS = "mnd.forms.widgets.mnd_widgets"

QUICKLINKS_CLASS = "mnd.forms.navigation.quick_links.MNDQuickLinks"

REGISTRY_FORM_TAGS = (("patient-reported", "Patient-reported form"),)

ACCOUNT_ACTIVATION_DAYS = 90

# Reports settings
SCHEMA_MODULE = "mnd.report.schema"
SCHEMA_METHOD_PATIENT_FIELDS = "get_mnd_patient_fields"
REPORT_CONFIG_MODULE = "mnd.report.report_configuration"
REPORT_CONFIG_METHOD_GET = "get_mnd_configuration"
