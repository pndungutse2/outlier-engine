"""Paid feature: a per-subscriber watchlist of channels to track, on top
of (not instead of) niche-based discovery — the direct answer to "I
searched a competitor and we don't track them, that's a bad signal."
Adding a channel here seeds it into the same `channels` table
everything else reads from, so Channel Insights works on it
immediately — though most sections stay in their existing "not enough
data yet" states until real history accumulates. No new readiness
concept needed for that; it's already built into cadence/growth/
patterns from earlier milestones.

Channels are a shared resource, not per-user: if a channel is already
tracked (niche discovery, another subscriber's watchlist, manual admin
add), adding it here just links to the existing row — zero new YouTube
API cost. Only a genuinely new channel triggers a real resolve
(channels.list, 1 unit) + one-time seed refresh (~2 units), same cheap
path app/admin.py's manual channel-add already uses. Deliberately
skips discovery's quality filters (min_subscribers/min_videos) — those
guard a broad, automated keyword search; a capped (MAX_WATCHLIST_SIZE),
paid-gated, one-channel-at-a-time explicit add doesn't need the same
protection.
"""

import logging

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingest import channel_values, refresh_channel
from app.models import Channel, WatchlistEntry
from app.youtube import YouTubeClient

logger = logging.getLogger("uvicorn.error")

MAX_WATCHLIST_SIZE = 10


def _normalize_handle(raw: str) -> str:
    """Accepts "@handle", "handle", or a youtube.com/@handle URL."""
    raw = raw.strip()
    if "youtube.com/" in raw:
        raw = raw.rstrip("/").rsplit("/", 1)[-1]
    return raw.lstrip("@")


async def watchlist_count(db: AsyncSession, subscriber_id: int) -> int:
    stmt = (
        select(func.count())
        .select_from(WatchlistEntry)
        .where(WatchlistEntry.subscriber_id == subscriber_id)
    )
    return (await db.execute(stmt)).scalar_one()


async def add_to_watchlist(db: AsyncSession, subscriber_id: int, handle: str, niche: str) -> dict:
    count = await watchlist_count(db, subscriber_id)
    if count >= MAX_WATCHLIST_SIZE:
        return {"status": "limit_reached"}

    handle = _normalize_handle(handle)
    if not handle:
        return {"status": "invalid_handle"}

    # Cheapest possible path first: already tracked under this exact
    # handle locally — zero YouTube API calls.
    existing = (
        await db.execute(select(Channel).where(Channel.handle == handle))
    ).scalar_one_or_none()

    newly_tracked = False
    if existing is not None:
        channel = existing
    else:
        yt = YouTubeClient()
        try:
            items = await yt.channels_by_handles([handle])
            if not items:
                return {"status": "not_found"}
            values = channel_values(items[0], niche)
            # The resolved real channel id might already be tracked even
            # if the handle string didn't match locally (e.g. a handle
            # changed on YouTube's side) — check again by id before
            # treating this as a genuinely new channel.
            existing_by_id = await db.get(Channel, values["id"])
            if existing_by_id is not None:
                channel = existing_by_id
            else:
                stmt = pg_insert(Channel).values(**values)
                stmt = stmt.on_conflict_do_update(index_elements=[Channel.id], set_=values)
                await db.execute(stmt)
                await db.commit()
                channel = await db.get(Channel, values["id"])
                newly_tracked = True
                try:
                    await refresh_channel(db, yt, channel)
                except Exception:
                    logger.exception(
                        "Initial seed refresh failed for new watchlist channel %s", channel.id
                    )
        finally:
            await yt.close()

    entry_stmt = pg_insert(WatchlistEntry).values(
        subscriber_id=subscriber_id, channel_id=channel.id
    )
    entry_stmt = entry_stmt.on_conflict_do_nothing(
        index_elements=[WatchlistEntry.subscriber_id, WatchlistEntry.channel_id]
    )
    await db.execute(entry_stmt)
    await db.commit()

    return {
        "status": "ok",
        "newly_tracked": newly_tracked,
        "channel": {"id": channel.id, "title": channel.title, "niche": channel.niche},
    }


async def list_watchlist(db: AsyncSession, subscriber_id: int) -> list[dict]:
    stmt = (
        select(WatchlistEntry, Channel)
        .join(Channel, Channel.id == WatchlistEntry.channel_id)
        .where(WatchlistEntry.subscriber_id == subscriber_id)
        .order_by(WatchlistEntry.added_at)
    )
    rows = (await db.execute(stmt)).all()
    return [
        {
            "channel_id": c.id,
            "title": c.title,
            "niche": c.niche,
            "subscriber_count": c.subscriber_count,
            "added_at": w.added_at.isoformat() if w.added_at else None,
        }
        for w, c in rows
    ]


async def remove_from_watchlist(db: AsyncSession, subscriber_id: int, channel_id: str) -> bool:
    entry = (
        await db.execute(
            select(WatchlistEntry).where(
                WatchlistEntry.subscriber_id == subscriber_id,
                WatchlistEntry.channel_id == channel_id,
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        return False
    await db.delete(entry)
    await db.commit()
    return True
