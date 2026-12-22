from django.conf.urls import include
from django.urls import path, re_path
from rdrf.views.handler_views import (
    handler404,
    handler500,
    handler_application_error,
    handler_exceptions,
)

from mnd.integration.mims import mims_view

from .views.carer_registration_view import (
    CarerOperationsView,
    PatientCarerRegistrationView,
)
from .views.carer_signup import start as carer_signup_start
from .views.health_check import health_check
from .views.mnd_landing_view import LandingView
from .views.mnd_patient_view import AddPatientView, PatientEditView
from .views.mnd_registration_view import MNDRegistrationView
from .views.pdf_export_view import pdf_export
from .views.signup import (
    embedded_registration,
    patient_account_setup,
    patient_continue_endpoint,
    patient_resume_link,
    registration,
    signup_resume_help,
)
from .views.signup_admin import in_progress_signups
from .views.signup_carer_access import resend as carer_access_resend

# Any custom URLs go here before we include the TRRF urls
urlpatterns = [
    path(
        "signup/resume/mnd/",
        signup_resume_help,
        name="mnd_signup_resume_help",
    ),
    path(
        "signup/carer-access/<uuid:signup_id>/resend/",
        carer_access_resend,
        name="mnd_carer_access_resend",
    ),
    path(
        "<str:registry_code>/signup/carer/",
        carer_signup_start,
        name="mnd_carer_signup_start",
    ),
    path(
        "admin/mnd/in-progress-signups/",
        in_progress_signups,
        name="mnd_in_progress_signups",
    ),
    path(
        "signup/resume/link/<uuid:signup_id>/",
        patient_resume_link,
        name="signup_resume_link",
    ),
    path(
        "signup/setup/<uuid:signup_id>/",
        patient_account_setup,
        name="signup_account_setup",
    ),
    re_path(
        r"^signup/continue/(?P<signup_id>[0-9a-f-]+)/$",
        patient_continue_endpoint,
        name="signup_continue",
    ),
    re_path(
        r"^(?P<registry_code>\w+)/embed/register/?$",
        embedded_registration,
        name="embedded_registration_register",
    ),
    re_path(
        r"^(?P<registry_code>\w+)/register/?$",
        registration,
        name="registration_register",
    ),
    re_path(
        r"^pdf/about_me/(?P<registry_code>\w+)/(?P<patient_id>\d+)/?$",
        pdf_export,
        name="about_me",
    ),
    re_path(
        r"^(?P<registry_code>\w+)/patient/add/?$",
        AddPatientView.as_view(),
        name="patient_add",
    ),
    re_path(
        r"^(?P<registry_code>\w+)/patient/(?P<patient_id>\d+)/edit$",
        PatientEditView.as_view(),
        name="patient_edit",
    ),
    re_path(
        r"^patient_carer_registration/?$",
        PatientCarerRegistrationView.as_view(),
        name="patient_carer_registration",
    ),
    re_path(
        r"^carer_operations/?$",
        CarerOperationsView.as_view(),
        name="carer_operations",
    ),
    re_path(
        r"^(?P<registry_code>\w+)/carer_registration/?$",
        MNDRegistrationView.as_view(),
        name="carer_registration",
    ),
    re_path(
        r"^mims/product_search",
        mims_view.product_search,
        name="mims_product_search",
    ),
    re_path(
        r"^mims/product_details",
        mims_view.product_details,
        name="mims_product_details",
    ),
    re_path(
        r"^mims/cmi_details", mims_view.cmi_details, name="mims_cmi_details"
    ),
    re_path(r"^mims/pdf_info", mims_view.pdf_proxy, name="mims_cmi_pdf"),
    re_path(r"^health-check/?$", health_check, name="mnd_health_check"),
    re_path(r"^$", LandingView.as_view(), name="landing"),
    re_path(r"", include("rdrf.urls")),
]

handler404 = handler404
handler500 = handler500
handler_application_error = handler_application_error
handler_exceptions = handler_exceptions
