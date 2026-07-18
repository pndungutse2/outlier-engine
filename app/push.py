"""Web push notifications — the phone-notification channel for standing
AlertSubscription matches (app/alerts.py:check_and_send_alerts), alongside
the existing email send (app/notify.py:send_outlier_alert). Same
graceful-degradation posture as every other optional integration in this
app: an unset VAPID keypair (app/config.py) means push is silently a
no-op, never a crash.

pywebpush's webpush() is a blocking call (built on `requests`, no async
variant) — every call here goes through asyncio.to_thread so it doesn't
stall the event loop, the same reason app/video_download.py and similar
sync-library wrappers do the same.
"""

import asyncio
import json
import logging

from pywebpush import WebPushException, webpush
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import PushSubscription

logger = logging.getLogger(__name__)


def is_configured() -> bool:
    """All three VAPID settings are required for a real send — a keypair
    alone isn't enough, push services expect a contact claim (RFC 8292)."""
    return bool(
        settings.vapid_private_key and settings.vapid_public_key and settings.vapid_claims_email
    )


async def subscribe(db: AsyncSession, subscriber_id: int, subscription_json: dict) -> None:
    """subscription_json is the raw object from the browser's
    PushSubscription.toJSON() — {"endpoint", "keys": {"p256dh", "auth"}}.
    Re-subscribing the same endpoint (e.g. the browser silently rotated its
    own subscription) updates the keys in place rather than erroring on the
    unique constraint on endpoint."""
    endpoint = subscription_json["endpoint"]
    keys = subscription_json["keys"]
    existing = (
        await db.execute(select(PushSubscription).where(PushSubscription.endpoint == endpoint))
    ).scalar_one_or_none()
    if existing is not None:
        existing.p256dh = keys["p256dh"]
        existing.auth = keys["auth"]
        existing.subscriber_id = subscriber_id
    else:
        db.add(
            PushSubscription(
                subscriber_id=subscriber_id,
                endpoint=endpoint,
                p256dh=keys["p256dh"],
                auth=keys["auth"],
            )
        )
    await db.commit()


async def unsubscribe(db: AsyncSession, endpoint: str) -> None:
    await db.execute(delete(PushSubscription).where(PushSubscription.endpoint == endpoint))
    await db.commit()


async def send_push(db: AsyncSession, subscription: PushSubscription, payload: dict) -> bool:
    """Sends one push notification; deletes the subscription row if the
    push service reports the endpoint gone (404/410) — standard web-push
    hygiene, the same swallow-log-and-self-heal posture app/notify.py's
    _send() already holds for email delivery failures."""
    if not is_configured():
        return False
    subscription_info = {
        "endpoint": subscription.endpoint,
        "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
    }
    try:
        await asyncio.to_thread(
            webpush,
            subscription_info=subscription_info,
            data=json.dumps(payload),
            vapid_private_key=settings.vapid_private_key,
            vapid_claims={"sub": f"mailto:{settings.vapid_claims_email}"},
        )
        return True
    except WebPushException as e:
        status = e.response.status_code if e.response is not None else None
        if status in (404, 410):
            await db.execute(delete(PushSubscription).where(PushSubscription.id == subscription.id))
            await db.commit()
        else:
            logger.warning("web push failed (status %s): %s", status, e)
        return False


async def send_push_to_subscriber(db: AsyncSession, subscriber_id: int, payload: dict) -> int:
    """Sends to every device the subscriber has push enabled on (they can
    have several) — the function app/alerts.py actually calls. Returns how
    many succeeded, purely informational (callers here never fail loudly on
    a partial/zero send, same as the email side)."""
    if not is_configured():
        return 0
    subs = (
        await db.execute(
            select(PushSubscription).where(PushSubscription.subscriber_id == subscriber_id)
        )
    ).scalars().all()
    sent = 0
    for sub in subs:
        if await send_push(db, sub, payload):
            sent += 1
    return sent
