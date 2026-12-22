from django.conf import settings
from django.utils.html import format_html
from rdrf.models.workflow_models import SignupWorkflow


def signup_email_content(signup, url, purpose):
    if signup.registry.code != "mnd":
        return None

    if purpose == "verification":
        subject = "MiNDAUS Registry: verify your email"
        if signup.initiating_role == SignupWorkflow.ROLE_PATIENT:
            message = "Confirm your email to continue your registration."
        elif signup.initiating_role == SignupWorkflow.ROLE_CARER:
            message = (
                "Confirm your email so we can invite the participant to review "
                "the registration."
            )
        else:
            raise ValueError("Unsupported signup verification role.")
    elif purpose == "review_invitation":
        subject = "MiNDAUS Registry: invitation to review"
        message = (
            "A carer has provided registration information for you to review. "
            "Follow the link to verify your email and decide how to proceed."
        )
    elif purpose == "carer_access_invitation":
        subject = "MiNDAUS Registry: carer access invitation"
        message = (
            "A participant has chosen to give you carer access. Follow the "
            "link to verify your email and accept the invitation."
        )
    elif purpose == "resume":
        subject = "MiNDAUS Registry: continue your registration"
        message = "A link was requested to continue your registration."
    else:
        raise ValueError("Unsupported signup email purpose.")

    expiry = "This link expires in 30 minutes and can be used once."
    footer = (
        "If you weren't expecting this email, please ignore it or contact "
        "the MiNDAUS Registry at"
    )
    body = (
        f"{message}\n\n{url}\n\n{expiry}\n\n{footer} {settings.CURATOR_EMAIL}."
    )
    html_body = format_html(
        '<p>{}</p><p><a href="{}">Continue</a></p>'
        "<p>Or copy and paste this link into your browser:</p>"
        '<p style="word-break: break-all;">{}</p><p>{}</p>'
        '<p>{} <a href="mailto:{}">{}</a>.</p>',
        message,
        url,
        url,
        expiry,
        footer,
        settings.CURATOR_EMAIL,
        settings.CURATOR_EMAIL,
    )
    return subject, body, html_body
