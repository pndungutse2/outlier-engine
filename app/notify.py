"""Signup notification email — SMTP, not a transactional-email provider.

Fine for low-volume "someone subscribed" alerts to one inbox; not meant for
sending the newsletter itself to a growing subscriber list (see app/subscribers.py).
Silently no-ops if SMTP isn't configured, and never raises — a broken mailbox
must not break the signup flow it's notifying about.
"""

import logging
from email.message import EmailMessage

import aiosmtplib

from app.config import settings
from app.models import Subscriber

logger = logging.getLogger("uvicorn.error")


async def notify_new_subscriber(sub: Subscriber, active_total: int) -> None:
    if not settings.smtp_host or not settings.notify_email:
        return  # notifications not configured — nothing to do

    msg = EmailMessage()
    msg["Subject"] = f"New newsletter signup: {sub.email}"
    msg["From"] = settings.smtp_from or settings.smtp_user
    msg["To"] = settings.notify_email
    msg.set_content(
        f"Email: {sub.email}\n"
        f"Name: {sub.name or '(not given)'}\n"
        f"Niche: {sub.niche or 'all niches'}\n"
        f"Source: {sub.source}\n"
        f"Active subscribers now: {active_total}\n"
    )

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
    except Exception:
        logger.exception("Signup notification email failed for %s", sub.email)
