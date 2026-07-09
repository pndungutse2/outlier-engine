"""Outbound email — SMTP via a regular mailbox (e.g. Hostinger), not a
transactional-email provider. Fine for low-volume mail: signup notifications
and magic-link sign-in emails. Not meant for blasting the newsletter itself
to a growing subscriber list (see app/subscribers.py) — that's a distinct,
larger-volume problem for later.
"""

import logging
from email.message import EmailMessage

import aiosmtplib

from app.config import settings
from app.models import Subscriber

logger = logging.getLogger("uvicorn.error")


async def _send(to: str, subject: str, body: str) -> bool:
    """Returns True if the message was actually handed to the SMTP server,
    False if SMTP isn't configured or the send failed (logged either way)."""
    if not settings.smtp_host:
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.smtp_from or settings.smtp_user
    msg["To"] = to
    msg.set_content(body)

    try:
        await aiosmtplib.send(
            msg,
            hostname=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_user,
            password=settings.smtp_password,
            use_tls=settings.smtp_port == 465,
            start_tls=settings.smtp_port != 465,
        )
        return True
    except Exception:
        logger.exception("Email send to %s failed", to)
        return False


async def notify_new_subscriber(sub: Subscriber, active_total: int) -> None:
    """Fire-and-forget: a broken mailbox must not break the signup flow
    it's notifying about, so the result is intentionally ignored."""
    if not settings.notify_email:
        return
    await _send(
        settings.notify_email,
        f"New newsletter signup: {sub.email}",
        f"Email: {sub.email}\n"
        f"Name: {sub.name or '(not given)'}\n"
        f"Niche: {sub.niche or 'all niches'}\n"
        f"Source: {sub.source}\n"
        f"Active subscribers now: {active_total}\n",
    )


async def send_login_link(email: str, link: str) -> bool:
    """Unlike notify_new_subscriber, the caller needs to know whether this
    actually sent — it's the only way the user receives their sign-in link."""
    return await _send(
        email,
        "Your Outlier Intelligence Engine sign-in link",
        f"Click to sign in (expires in 15 minutes):\n\n{link}\n\n"
        "If you didn't request this, you can ignore this email.",
    )
