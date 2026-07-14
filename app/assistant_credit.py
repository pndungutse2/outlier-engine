"""Assistant credit system — caps how much of a subscriber's $9/mo can
turn into real OpenAI spend on app/assistant.py, which otherwise has no
rate limit at all (unlike app/explain.py's hard 3-lifetime free-tier
ledger — the assistant has no free tier to begin with, so "paid" used to
mean literally unlimited). MONTHLY_CREDIT_USD is the same for every paid
subscriber and resets on the 1st of each UTC calendar month.

The cap is a floor on the *next* question, not a mid-question cutoff —
a question already being answered always finishes; app/api.py checks
has_credit() before calling answer_question(), not during it. This
mirrors app/billing.py's has_capacity()/grant_access() shape: check
before spending, record only after a real answer is in hand.
"""

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AssistantUsage, Subscriber

MONTHLY_CREDIT_USD = 1.50


def _current_period_start() -> datetime:
    now = datetime.now(UTC)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_reset_at() -> datetime:
    """Start of next UTC month — what a blocked subscriber is told."""
    start = _current_period_start()
    if start.month == 12:
        return start.replace(year=start.year + 1, month=1)
    return start.replace(month=start.month + 1)


async def monthly_usage_usd(db: AsyncSession, subscriber_id: int) -> float:
    period_start = _current_period_start()
    stmt = select(func.coalesce(func.sum(AssistantUsage.cost_usd), 0.0)).where(
        AssistantUsage.subscriber_id == subscriber_id,
        AssistantUsage.created_at >= period_start,
    )
    return (await db.execute(stmt)).scalar_one()


async def has_credit(db: AsyncSession, subscriber: Subscriber) -> bool:
    """Operator-granted admin accounts aren't metered — same reasoning as
    every other place is_admin bypasses a real-money gate (see
    billing.is_paid()): it's for testing the paid experience against a
    real subscription state, not for generating unmetered real spend."""
    if subscriber.is_admin:
        return True
    used = await monthly_usage_usd(db, subscriber.id)
    return used < MONTHLY_CREDIT_USD


async def record_usage(
    db: AsyncSession,
    subscriber_id: int,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cost_usd: float,
) -> None:
    db.add(
        AssistantUsage(
            subscriber_id=subscriber_id,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
        )
    )
    await db.commit()
