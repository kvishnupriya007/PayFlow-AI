"""Sends PayFlow's own emails: sign-up codes and password resets. Never emails clients.

Set one of:
  BREVO_API_KEY                      Brevo's email API (works well on Vercel)
  SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD   any SMTP service, such as Brevo SMTP or a Gmail app password
and MAIL_FROM, the address the codes come from (it must be a sender your service has verified).
"""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from html import escape

import httpx

log = logging.getLogger("payflow")


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def mail_ready() -> bool:
    return bool(_env("MAIL_FROM") and (_env("BREVO_API_KEY") or (_env("SMTP_HOST") and _env("SMTP_USER") and _env("SMTP_PASSWORD"))))


def _html(heading: str, lines: list[str], code: str = "") -> str:
    big = f'<p style="font:600 34px/1 Arial,sans-serif;letter-spacing:8px;color:#0c1512;margin:24px 0">{escape(code)}</p>' if code else ""
    body = "".join(f'<p style="margin:0 0 12px;color:#3b4a43">{escape(line)}</p>' for line in lines)
    return (
        '<div style="background:#f6f3ee;padding:32px 16px;font-family:Arial,sans-serif">'
        '<div style="max-width:480px;margin:auto;background:#fff;border-radius:16px;padding:32px;border:1px solid #e3ded5">'
        '<p style="font:italic 800 20px Arial,sans-serif;color:#1f5c46;margin:0 0 24px">PayFlow AI</p>'
        f'<h1 style="font:600 22px Arial,sans-serif;color:#0c1512;margin:0 0 12px">{escape(heading)}</h1>{big}{body}'
        '</div></div>'
    )


def send(to: str, subject: str, heading: str, lines: list[str], code: str = "") -> bool:
    """True when the email service accepted the message."""
    if not mail_ready():
        return False
    sender, name = _env("MAIL_FROM"), _env("MAIL_FROM_NAME") or "PayFlow AI"
    text = "\n\n".join([heading, *( [code] if code else []), *lines])
    html = _html(heading, lines, code)
    try:
        if _env("BREVO_API_KEY"):
            resp = httpx.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={"api-key": _env("BREVO_API_KEY"), "accept": "application/json"},
                json={"sender": {"email": sender, "name": name}, "to": [{"email": to}], "subject": subject, "htmlContent": html, "textContent": text},
                timeout=15,
            )
            if resp.status_code >= 300:
                log.warning("Brevo refused the email: %s", resp.status_code)
                return False
            return True
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = f"{name} <{sender}>", to, subject
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        port = int(_env("SMTP_PORT") or 587)
        context = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(_env("SMTP_HOST"), port, context=context, timeout=15) as smtp:
                smtp.login(_env("SMTP_USER"), _env("SMTP_PASSWORD"))
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(_env("SMTP_HOST"), port, timeout=15) as smtp:
                smtp.starttls(context=context)
                smtp.login(_env("SMTP_USER"), _env("SMTP_PASSWORD"))
                smtp.send_message(msg)
        return True
    except (OSError, smtplib.SMTPException, httpx.HTTPError) as exc:
        log.warning("The email couldn't be sent: %s", type(exc).__name__)
        return False
