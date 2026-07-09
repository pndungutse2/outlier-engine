"""Newsletter lead capture + a digest preview to copy into an email tool.

No email actually gets sent from here — there's no provider wired up yet.
subscribe()/unsubscribe() just manage the list; digest() renders "this week's
top outliers" as HTML so the list can be pasted into Mailchimp/ConvertKit/a
plain BCC send until real delivery is worth building.
"""

import re
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models import Channel, OutlierScore, Subscriber, Video

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class InvalidEmail(ValueError):
    pass


async def subscribe(
    db: AsyncSession, email: str, name: str | None, niche: str | None, source: str = "dashboard"
) -> Subscriber:
    """Idempotent: re-subscribing an existing (even unsubscribed) email just
    reactivates it and updates name/niche rather than erroring."""
    email = email.strip().lower()
    if not EMAIL_RE.match(email):
        raise InvalidEmail(email)

    existing = (
        await db.execute(select(Subscriber).where(Subscriber.email == email))
    ).scalar_one_or_none()
    if existing:
        existing.name = name or existing.name
        existing.niche = niche
        existing.unsubscribed_at = None
        await db.commit()
        return existing

    sub = Subscriber(
        email=email,
        name=name,
        niche=niche,
        source=source,
        unsubscribe_token=secrets.token_urlsafe(32),
    )
    db.add(sub)
    await db.commit()
    await db.refresh(sub)
    return sub


async def unsubscribe(db: AsyncSession, token: str) -> bool:
    sub = (
        await db.execute(select(Subscriber).where(Subscriber.unsubscribe_token == token))
    ).scalar_one_or_none()
    if not sub:
        return False
    sub.unsubscribed_at = datetime.now(UTC)
    await db.commit()
    return True


async def list_subscribers(db: AsyncSession, active_only: bool = True) -> list[Subscriber]:
    stmt = select(Subscriber).order_by(Subscriber.subscribed_at.desc())
    if active_only:
        stmt = stmt.where(Subscriber.unsubscribed_at.is_(None))
    return list((await db.execute(stmt)).scalars().all())


async def count_active(db: AsyncSession) -> int:
    stmt = select(func.count()).select_from(Subscriber).where(Subscriber.unsubscribed_at.is_(None))
    return (await db.execute(stmt)).scalar_one()


async def digest(
    db: AsyncSession, niche: str | None, method: str = "velocity_v1", limit: int = 10, days: int = 7
) -> list[dict]:
    """This week's top outliers for a niche (or all), newest scores first —
    the raw material for a manual newsletter send."""
    since = datetime.now(UTC) - timedelta(days=days)
    latest = (
        select(OutlierScore)
        .where(OutlierScore.method == method, OutlierScore.scored_at >= since)
        .distinct(OutlierScore.video_id)
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest)
    stmt = (
        select(score, Video, Channel)
        .join(Video, Video.id == score.video_id)
        .join(Channel, Channel.id == Video.channel_id)
        .where(score.is_outlier.is_(True))
        .order_by(score.score.desc())
        .limit(limit)
    )
    if niche:
        stmt = stmt.where(Channel.niche == niche)
    rows = (await db.execute(stmt)).all()
    return [
        {
            "title": v.title,
            "channel": c.title,
            "niche": c.niche,
            "url": f"https://youtube.com/watch?v={v.id}",
            "score": round(s.score, 2),
        }
        for s, v, c in rows
    ]
