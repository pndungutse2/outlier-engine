"""Self-service account deletion — the "reset account" flow. No admin
involvement: a signed-in subscriber removes their own data. Every
foreign key into `subscribers` gets cleared before the row itself is
deleted (none of them are ON DELETE CASCADE at the DB level, so this has
to happen in application code, in dependency order) — except
ExplainerInterest, which is anonymized (subscriber_id set to NULL)
rather than deleted, so the aggregate "how many people clicked Why? on
this video" demand signal survives the personal link being removed.
"""

import logging

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing import cancel_subscription
from app.models import (
    AlertSubscription,
    AssistantUsage,
    ExplainerInterest,
    LoginToken,
    Subscriber,
    SubscriberUnlock,
    UserSession,
    WatchlistEntry,
)

logger = logging.getLogger("uvicorn.error")


async def delete_account(db: AsyncSession, subscriber: Subscriber) -> None:
    """Cancels any active Stripe subscription immediately (not at period
    end — the account itself is going away, not just downgrading), then
    removes every row tied to this subscriber. The Stripe call is
    best-effort: a failure there is recoverable from the Stripe dashboard
    later and must not block deleting the subscriber's actual data."""
    if subscriber.stripe_subscription_id:
        try:
            await cancel_subscription(subscriber)
        except Exception:
            logger.exception(
                "Stripe cancellation failed during account deletion for %s", subscriber.email
            )

    await db.execute(delete(UserSession).where(UserSession.subscriber_id == subscriber.id))
    await db.execute(
        delete(SubscriberUnlock).where(SubscriberUnlock.subscriber_id == subscriber.id)
    )
    await db.execute(
        delete(AlertSubscription).where(AlertSubscription.subscriber_id == subscriber.id)
    )
    await db.execute(delete(AssistantUsage).where(AssistantUsage.subscriber_id == subscriber.id))
    await db.execute(delete(WatchlistEntry).where(WatchlistEntry.subscriber_id == subscriber.id))
    await db.execute(
        update(ExplainerInterest)
        .where(ExplainerInterest.subscriber_id == subscriber.id)
        .values(subscriber_id=None)
    )
    await db.execute(delete(LoginToken).where(LoginToken.email == subscriber.email))
    email = subscriber.email
    await db.delete(subscriber)
    await db.commit()
    logger.info("Account deleted: %s", email)
