"""Explainer paywall: Stripe Checkout + Customer Portal + webhook sync, plus
the free-tier entitlement ledger.

No password auth needed — the existing magic-link session (app/auth.py)
already proves "this browser is subscriber X"; Stripe just keeps
Subscriber.plan in sync via webhook, matched by email/customer id.

stripe-python's classic API is synchronous (blocking HTTP under the hood),
so network calls run via asyncio.to_thread — same pattern already used for
youtube-transcript-api in app/transcribe.py.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Subscriber, SubscriberUnlock

logger = logging.getLogger("uvicorn.error")

FREE_EXPLANATIONS_LIMIT = 3


def is_paid(sub: Subscriber) -> bool:
    return sub.plan == "paid" or sub.is_admin


async def has_unlocked(db: AsyncSession, subscriber_id: int, video_id: str) -> bool:
    stmt = select(func.count()).select_from(SubscriberUnlock).where(
        SubscriberUnlock.subscriber_id == subscriber_id, SubscriberUnlock.video_id == video_id
    )
    return (await db.execute(stmt)).scalar_one() > 0


async def free_explanations_used(db: AsyncSession, subscriber_id: int) -> int:
    stmt = (
        select(func.count(func.distinct(SubscriberUnlock.video_id)))
        .select_from(SubscriberUnlock)
        .where(SubscriberUnlock.subscriber_id == subscriber_id)
    )
    return (await db.execute(stmt)).scalar_one()


async def has_capacity(db: AsyncSession, subscriber_id: int, video_id: str) -> bool:
    """Read-only: may this subscriber receive this video's explanation right
    now? Paid subscribers always pass; free ones pass if they've already
    unlocked this exact video (repeat views are free) or are still under
    the limit. Does NOT spend a slot — call grant_access after the answer
    is actually in hand, not before, so a failed/pending generation never
    costs a free user their slot. A rare concurrent-click race across
    *different* videos could let a subscriber slip past the limit by one
    or two; unlike the LLM-call race fixed earlier, that costs nothing
    real, so it isn't worth a lock here."""
    sub = await db.get(Subscriber, subscriber_id)
    if sub is None:
        return False
    if is_paid(sub):
        return True
    if await has_unlocked(db, subscriber_id, video_id):
        return True
    used = await free_explanations_used(db, subscriber_id)
    return used < FREE_EXPLANATIONS_LIMIT


async def grant_access(db: AsyncSession, subscriber_id: int, video_id: str) -> None:
    """Spends a free slot for this (subscriber, video) — idempotent. Skipped
    entirely for paid subscribers, whose access never depends on this
    ledger; no reason to write a row for every video they view."""
    sub = await db.get(Subscriber, subscriber_id)
    if sub is not None and is_paid(sub):
        return
    stmt = pg_insert(SubscriberUnlock).values(subscriber_id=subscriber_id, video_id=video_id)
    stmt = stmt.on_conflict_do_nothing(index_elements=["subscriber_id", "video_id"])
    await db.execute(stmt)
    await db.commit()


def _client():
    import stripe

    stripe.api_key = settings.stripe_secret_key
    return stripe


async def create_checkout_session(sub: Subscriber, success_url: str, cancel_url: str) -> str:
    stripe = _client()

    def _create():
        kwargs = {
            "mode": "subscription",
            "line_items": [{"price": settings.stripe_price_id, "quantity": 1}],
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": str(sub.id),
        }
        if sub.stripe_customer_id:
            kwargs["customer"] = sub.stripe_customer_id
        else:
            kwargs["customer_email"] = sub.email
        return stripe.checkout.Session.create(**kwargs)

    session = await asyncio.to_thread(_create)
    return session.url


async def create_portal_session(sub: Subscriber, return_url: str) -> str:
    stripe = _client()

    def _create():
        return stripe.billing_portal.Session.create(
            customer=sub.stripe_customer_id, return_url=return_url
        )

    session = await asyncio.to_thread(_create)
    return session.url


async def cancel_subscription(sub: Subscriber) -> None:
    """Cancels immediately, not at period end — used by app/account.py's
    delete_account(), where "downgrade later" doesn't apply since the
    account itself is going away. No-op if there's nothing to cancel."""
    if not sub.stripe_subscription_id:
        return
    stripe = _client()
    await asyncio.to_thread(stripe.Subscription.delete, sub.stripe_subscription_id)


def construct_webhook_event(payload: bytes, sig_header: str) -> dict:
    """Verifies the signature (raises if invalid/forged), then returns the
    raw payload re-parsed as a plain dict — NOT the SDK's Event object,
    whose nested fields are a StripeObject wrapper that doesn't support
    plain dict .get() the way the rest of this module assumes."""
    stripe = _client()
    stripe.Webhook.construct_event(payload, sig_header, settings.stripe_webhook_secret)
    return json.loads(payload)


async def _find_subscriber(db: AsyncSession, client_reference_id: str | None, email: str | None):
    if client_reference_id:
        try:
            sub_id = int(client_reference_id)
        except ValueError:
            sub_id = None
        if sub_id is not None:
            sub = await db.get(Subscriber, sub_id)
            if sub is not None:
                return sub
    if email:
        return (
            await db.execute(select(Subscriber).where(Subscriber.email == email))
        ).scalar_one_or_none()
    return None


async def handle_webhook_event(db: AsyncSession, event: dict) -> None:
    event_type = event["type"]
    obj = event["data"]["object"]
    now = datetime.now(UTC)

    if event_type == "checkout.session.completed":
        sub = await _find_subscriber(db, obj.get("client_reference_id"), obj.get("customer_email"))
        if sub is None:
            logger.warning("Checkout completed but no matching subscriber: %s", obj.get("id"))
            return
        sub.stripe_customer_id = obj.get("customer")
        sub.stripe_subscription_id = obj.get("subscription")
        sub.plan = "paid"
        sub.plan_updated_at = now
        await db.commit()

    elif event_type in ("customer.subscription.updated", "customer.subscription.deleted"):
        customer_id = obj.get("customer")
        sub = (
            await db.execute(select(Subscriber).where(Subscriber.stripe_customer_id == customer_id))
        ).scalar_one_or_none()
        if sub is None:
            logger.warning("Subscription event for unknown customer: %s", customer_id)
            return
        status = obj.get("status")
        active = event_type == "customer.subscription.updated" and status in ("active", "trialing")
        sub.plan = "paid" if active else "free"
        sub.plan_updated_at = now
        await db.commit()

    else:
        logger.info("Unhandled Stripe event type: %s", event_type)
