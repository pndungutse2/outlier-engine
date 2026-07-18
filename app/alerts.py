"""System 7 — Reporting: event-triggered outlier alerts. Distinct from
app/subscribers.py's weekly digest (fixed-cadence, everyone on a niche
gets the same email on the same day) — this is "notify me the moment a
new outlier appears in {niche} scoring at or above {threshold}," checked
every heartbeat tick when app_settings.alerts_enabled is on.

No YouTube quota cost (DB query + SMTP), so unlike discovery/
transcription/explanation this has no interval knob of its own — see
app/models.py's AppSettings.alerts_enabled docstring.
"""

import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app import push as push_module
from app.models import AlertSubscription, Channel, OutlierScore, Subscriber, Video
from app.notify import send_outlier_alert

logger = logging.getLogger("uvicorn.error")

MAX_ALERT_SUBSCRIPTIONS_PER_SUBSCRIBER = 10


async def create_or_update_subscription(
    db: AsyncSession, subscriber_id: int, niche: str, method: str, min_score: float
) -> AlertSubscription:
    """Upserts on the (subscriber, niche, method) unique index — asking
    to be notified about the same niche/method twice just updates the
    threshold instead of creating a duplicate rule. last_checked_at is
    deliberately NOT reset on update: changing your threshold shouldn't
    re-surface outliers you'd have already been told about at the old
    threshold, only ones that clear the new one going forward."""
    existing = (
        await db.execute(
            select(AlertSubscription).where(
                AlertSubscription.subscriber_id == subscriber_id,
                AlertSubscription.niche == niche,
                AlertSubscription.method == method,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.min_score = min_score
        existing.active = True
        await db.commit()
        return existing

    count_stmt = select(AlertSubscription).where(AlertSubscription.subscriber_id == subscriber_id)
    count = (await db.execute(count_stmt)).scalars().all()
    if len(count) >= MAX_ALERT_SUBSCRIPTIONS_PER_SUBSCRIBER:
        raise ValueError(
            f"max {MAX_ALERT_SUBSCRIPTIONS_PER_SUBSCRIBER} alert subscriptions reached"
        )

    sub = AlertSubscription(
        subscriber_id=subscriber_id,
        niche=niche,
        method=method,
        min_score=min_score,
        last_checked_at=datetime.now(UTC),
    )
    db.add(sub)
    await db.commit()
    await db.refresh(sub)
    return sub


async def list_subscriptions(db: AsyncSession, subscriber_id: int) -> list[AlertSubscription]:
    stmt = (
        select(AlertSubscription)
        .where(AlertSubscription.subscriber_id == subscriber_id)
        .order_by(AlertSubscription.created_at)
    )
    return (await db.execute(stmt)).scalars().all()


async def delete_subscription(db: AsyncSession, subscriber_id: int, subscription_id: int) -> bool:
    sub = await db.get(AlertSubscription, subscription_id)
    if sub is None or sub.subscriber_id != subscriber_id:
        return False
    await db.delete(sub)
    await db.commit()
    return True


async def check_and_send_alerts(db: AsyncSession) -> dict:
    """For every active AlertSubscription, finds real outliers
    (is_outlier=True) scored since last_checked_at in the matching
    niche/method at or above min_score. One email per subscription per
    check pass listing everything new (not one email per video) — a
    niche having five breakouts in the same window shouldn't be five
    separate emails. Advances last_checked_at regardless of whether
    anything matched, so a quiet week doesn't get re-scanned from the
    subscription's original creation date forever."""
    now = datetime.now(UTC)
    active_stmt = select(AlertSubscription).where(AlertSubscription.active.is_(True))
    subs = (await db.execute(active_stmt)).scalars().all()

    sent = 0
    skipped_no_match = 0
    failed = 0
    for sub in subs:
        since = sub.last_checked_at or sub.created_at
        try:
            latest = (
                select(OutlierScore)
                .distinct(OutlierScore.video_id)
                .where(OutlierScore.method == sub.method, OutlierScore.is_outlier.is_(True))
                .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
                .subquery()
            )
            score = aliased(OutlierScore, latest)
            stmt = (
                select(Video.title, Video.id, Channel.title, score.score)
                .join(score, score.video_id == Video.id)
                .join(Channel, Channel.id == Video.channel_id)
                .where(
                    Channel.niche == sub.niche,
                    score.score >= sub.min_score,
                    score.scored_at > since,
                )
                .order_by(score.score.desc())
                .limit(20)
            )
            matches = (await db.execute(stmt)).all()
            if matches:
                subscriber = await db.get(Subscriber, sub.subscriber_id)
                if subscriber is not None:
                    match_dicts = [
                        {"title": title, "video_id": vid, "channel": channel_title, "score": s}
                        for title, vid, channel_title, s in matches
                    ]
                    if await send_outlier_alert(subscriber.email, sub.niche, match_dicts):
                        sent += 1
                    # Same trigger, second channel — a phone push for
                    # whoever's enabled it (app/push.py), alongside email,
                    # not instead of it. Deep-links to the single strongest
                    # match (matches is score-desc already); a push has far
                    # less room than an email to list everything.
                    top = match_dicts[0]
                    extra = len(match_dicts) - 1
                    body = f"{top['channel']} · {top['score']:.1f}×"
                    if extra:
                        body += f" (+{extra} more in {sub.niche})"
                    await push_module.send_push_to_subscriber(
                        db, subscriber.id,
                        {"title": top["title"], "body": body, "url": f"/video/{top['video_id']}"},
                    )
            else:
                skipped_no_match += 1
            sub.last_checked_at = now
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("Alert check failed for subscription %s", sub.id)
            failed += 1

    report = {
        "subscriptions_checked": len(subs),
        "emails_sent": sent,
        "no_new_matches": skipped_no_match,
        "failed": failed,
    }
    logger.info("Alert check complete: %s", report)
    return report
