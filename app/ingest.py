"""Ingestion: seed channels from config, refresh videos + append stat snapshots.

Everything here is idempotent — safe to re-run. Channels and videos upsert;
snapshots always append (that's the point).
"""

import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Channel, StatSnapshot, Video
from app.youtube import SHORT_MAX_SECONDS, YouTubeClient, parse_duration

logger = logging.getLogger("uvicorn.error")


def channel_values(item: dict, niche: str) -> dict:
    stats = item.get("statistics", {})
    return {
        "id": item["id"],
        "title": item["snippet"]["title"],
        "handle": item["snippet"].get("customUrl"),
        "niche": niche,
        "uploads_playlist_id": item["contentDetails"]["relatedPlaylists"]["uploads"],
        "subscriber_count": int(stats.get("subscriberCount", 0)) or None,
        "video_count": int(stats.get("videoCount", 0)) or None,
    }


async def seed_channels(db: AsyncSession, yt: YouTubeClient, handles: list[str], niche: str) -> int:
    """Resolve @handles and upsert channel rows. Returns count seeded."""
    items = await yt.channels_by_handles(handles)
    for item in items:
        values = channel_values(item, niche)
        stmt = pg_insert(Channel).values(**values)
        stmt = stmt.on_conflict_do_update(index_elements=[Channel.id], set_=values)
        await db.execute(stmt)
    await db.commit()
    logger.info("Seeded %d channels (quota used: %d)", len(items), yt.quota_used)
    return len(items)


async def refresh_channel(db: AsyncSession, yt: YouTubeClient, channel: Channel) -> int:
    """Fetch recent uploads, upsert videos, append one snapshot per video."""
    if not channel.uploads_playlist_id:
        return 0
    video_ids = await yt.recent_upload_ids(channel.uploads_playlist_id)
    if not video_ids:
        return 0
    items = await yt.videos_by_ids(video_ids)

    for item in items:
        duration = parse_duration(item.get("contentDetails", {}).get("duration", ""))
        video_values = {
            "id": item["id"],
            "channel_id": channel.id,
            "title": item["snippet"]["title"][:300],
            "published_at": datetime.fromisoformat(item["snippet"]["publishedAt"]),
            "duration_seconds": duration,
            "is_short": duration is not None and duration <= SHORT_MAX_SECONDS,
        }
        stmt = pg_insert(Video).values(**video_values)
        stmt = stmt.on_conflict_do_update(index_elements=[Video.id], set_=video_values)
        await db.execute(stmt)

        stats = item.get("statistics", {})
        db.add(
            StatSnapshot(
                video_id=item["id"],
                view_count=int(stats.get("viewCount", 0)),
                like_count=int(stats["likeCount"]) if "likeCount" in stats else None,
                comment_count=int(stats["commentCount"]) if "commentCount" in stats else None,
            )
        )

    channel.last_refreshed_at = datetime.now(UTC)
    await db.commit()
    return len(items)


async def refresh_all(db: AsyncSession, yt: YouTubeClient) -> dict:
    """Refresh every tracked channel. Returns a small report incl. quota spent.

    One channel's failure (unexpected API response shape, transient error) rolls
    back just that channel and continues — a single bad channel shouldn't sink
    the whole batch when everything else here is designed to be safe to re-run.
    """
    channel_ids = (await db.execute(select(Channel.id))).scalars().all()
    total_videos = 0
    failed = []
    for channel_id in channel_ids:
        # Re-fetch fresh each iteration rather than reusing objects from the
        # batch query above: db.rollback() in the except block below expires
        # every ORM object the session is tracking, not just the one that
        # failed, so a stale object from an earlier iteration would raise
        # MissingGreenlet the moment anything touches its attributes again.
        result = await db.execute(select(Channel).where(Channel.id == channel_id))
        channel = result.scalar_one_or_none()
        if channel is None:
            continue
        title = channel.title  # captured before any work — db.rollback() below
        # expires ORM attributes, and reading one afterward needs an async-unsafe lazy load
        try:
            total_videos += await refresh_channel(db, yt, channel)
        except Exception as e:
            await db.rollback()
            logger.exception("Refresh failed for channel %s (%s)", channel_id, title)
            failed.append({"channel_id": channel_id, "title": title, "error": repr(e)})
    report = {
        "channels_refreshed": len(channel_ids) - len(failed),
        "channels_failed": len(failed),
        "failed": failed,
        "videos_snapshotted": total_videos,
        "quota_used": yt.quota_used,
    }
    logger.info("Refresh complete: %s", report)
    return report
