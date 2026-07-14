"""Automated channel discovery: keyword search per niche, quality-filtered,
so growing a niche's channel list doesn't require hand-guessing @handles.

search.list costs 100 quota units per call (vs. 2 for a channel refresh), so
this is deliberately bounded: AppSettings.discovery_queries_per_niche caps how
many keywords get searched per pass, and discovery_max_new_per_niche caps how
many channels actually get added, regardless of how many candidates surface.
"""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingest import channel_values
from app.models import AppSettings, Channel, DiscoveredVideo, Niche
from app.youtube import YouTubeClient

logger = logging.getLogger("uvicorn.error")


async def discover_channels(
    db: AsyncSession, yt: YouTubeClient, niche: Niche, cfg: AppSettings
) -> dict:
    """Search this niche's keywords, filter candidates by subscriber/video
    count, and add the survivors as tracked channels. Returns a small report."""
    keywords = (niche.discovery_keywords or [])[: cfg.discovery_queries_per_niche]
    if not keywords:
        return {"niche": niche.slug, "skipped": "no discovery_keywords configured"}

    existing_ids = set((await db.execute(select(Channel.id))).scalars().all())
    candidate_ids: set[str] = set()
    for kw in keywords:
        candidate_ids.update(await yt.search_channels(kw))
    candidate_ids -= existing_ids

    default_min_subs = cfg.discovery_min_subscribers
    min_subs = niche.min_subscribers if niche.min_subscribers is not None else default_min_subs
    min_vids = niche.min_videos if niche.min_videos is not None else cfg.discovery_min_videos

    added = []
    rejected = 0
    if candidate_ids:
        items = await yt.channels_by_ids(list(candidate_ids))
        for item in items:
            if len(added) >= cfg.discovery_max_new_per_niche:
                break
            stats = item.get("statistics", {})
            subs_ok = int(stats.get("subscriberCount", 0)) >= min_subs
            vids_ok = int(stats.get("videoCount", 0)) >= min_vids
            if not subs_ok or not vids_ok:
                rejected += 1
                continue
            values = channel_values(item, niche.slug)
            stmt = pg_insert(Channel).values(**values)
            stmt = stmt.on_conflict_do_nothing(index_elements=[Channel.id])
            await db.execute(stmt)
            added.append(values["title"])

    niche.last_discovered_at = datetime.now(UTC)
    await db.commit()
    report = {
        "niche": niche.slug,
        "keywords_searched": keywords,
        "candidates": len(candidate_ids),
        "rejected_by_quality_filter": rejected,
        "added": len(added),
        "added_titles": added,
        "quota_used": yt.quota_used,
    }
    logger.info("Discovery complete: %s", report)
    return report


async def discover_all_active_niches(db: AsyncSession, yt: YouTubeClient, cfg: AppSettings) -> dict:
    """Runs discover_channels for every active niche, isolating failures per
    niche — a transient error on one niche (a flaky API call, etc.) no longer
    stops every niche after it in the same pass. Same principle as
    refresh_all's per-channel isolation in app/ingest.py."""
    slugs = (
        (await db.execute(select(Niche.slug).where(Niche.active.is_(True)))).scalars().all()
    )
    reports = []
    failed = []
    for slug in slugs:
        # Re-fetch fresh each iteration rather than reusing objects from the
        # batch query above: db.rollback() in the except block below expires
        # every ORM object the session is tracking, not just the one that
        # failed, so a stale object from an earlier iteration would raise
        # MissingGreenlet the moment anything touches its attributes again.
        result = await db.execute(select(Niche).where(Niche.slug == slug))
        niche = result.scalar_one_or_none()
        if niche is None:
            continue
        try:
            reports.append(await discover_channels(db, yt, niche, cfg))
        except Exception as e:
            await db.rollback()
            logger.exception("Discovery failed for niche %s", slug)
            failed.append({"niche": slug, "error": repr(e)})
    return {"niches": reports, "niches_failed": failed, "quota_used": yt.quota_used}


async def discover_breakout_videos(
    db: AsyncSession, yt: YouTubeClient, niche: Niche, cfg: AppSettings
) -> dict:
    """Roadmap M8 — System 1, video-level discovery: search this niche's
    keywords for individual videos (not channels) and flag ones already
    outperforming their own channel's reach — view_count / subscriber_count
    above video_discovery_breakout_ratio, within video_discovery_max_age_days
    of publishing. Deliberately crude: an untracked channel has no stored
    baseline (see app/analyze.py — baselines are per-channel, built from a
    channel's own history), so this needs a signal that doesn't require
    one. Channels already tracked are skipped — those breakouts already
    surface through the normal scoring pipeline; this is specifically for
    "you don't track this channel yet." Same quota shape as
    discover_channels: search.list is the expensive call (100 units),
    bounded by discovery_queries_per_niche same as channel discovery."""
    keywords = (niche.discovery_keywords or [])[: cfg.discovery_queries_per_niche]
    if not keywords:
        return {"niche": niche.slug, "skipped": "no discovery_keywords configured"}

    existing_channel_ids = set((await db.execute(select(Channel.id))).scalars().all())
    published_after = (
        datetime.now(UTC) - timedelta(days=cfg.video_discovery_max_age_days)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    candidate_ids: set[str] = set()
    for kw in keywords:
        candidate_ids.update(await yt.search_videos(kw, published_after=published_after))

    if not candidate_ids:
        niche.last_video_discovered_at = datetime.now(UTC)
        await db.commit()
        return {
            "niche": niche.slug,
            "keywords_searched": keywords,
            "candidates": 0,
            "surfaced": 0,
            "quota_used": yt.quota_used,
        }

    items = await yt.videos_by_ids(list(candidate_ids))
    already_tracked = 0
    below_views = 0
    survivors = []
    for item in items:
        channel_id = item["snippet"]["channelId"]
        if channel_id in existing_channel_ids:
            already_tracked += 1
            continue
        view_count = int(item.get("statistics", {}).get("viewCount", 0))
        if view_count < cfg.video_discovery_min_views:
            below_views += 1
            continue
        survivors.append(item)

    channel_ids = {item["snippet"]["channelId"] for item in survivors}
    subs_by_channel: dict[str, int] = {}
    title_by_channel: dict[str, str] = {}
    if channel_ids:
        for c in await yt.channels_by_ids(list(channel_ids)):
            subs_by_channel[c["id"]] = int(c.get("statistics", {}).get("subscriberCount", 0))
            title_by_channel[c["id"]] = c["snippet"]["title"]

    below_ratio = 0
    candidates = []
    for item in survivors:
        channel_id = item["snippet"]["channelId"]
        subs = subs_by_channel.get(channel_id, 0)
        view_count = int(item.get("statistics", {}).get("viewCount", 0))
        ratio = view_count / max(subs, 1)
        if ratio < cfg.video_discovery_breakout_ratio:
            below_ratio += 1
            continue
        candidates.append(
            {
                "video_id": item["id"],
                "channel_id": channel_id,
                "channel_title": title_by_channel.get(channel_id, ""),
                "niche": niche.slug,
                "title": item["snippet"]["title"][:300],
                "view_count": view_count,
                "subscriber_count": subs,
                "breakout_ratio": ratio,
                "published_at": datetime.fromisoformat(item["snippet"]["publishedAt"]),
            }
        )

    candidates.sort(key=lambda c: c["breakout_ratio"], reverse=True)
    surfaced = candidates[: cfg.video_discovery_max_per_niche]
    for values in surfaced:
        stmt = pg_insert(DiscoveredVideo).values(**values)
        update_values = {k: v for k, v in values.items() if k != "video_id"}
        update_values["discovered_at"] = datetime.now(UTC)
        stmt = stmt.on_conflict_do_update(
            index_elements=[DiscoveredVideo.video_id], set_=update_values
        )
        await db.execute(stmt)

    niche.last_video_discovered_at = datetime.now(UTC)
    await db.commit()
    report = {
        "niche": niche.slug,
        "keywords_searched": keywords,
        "candidates": len(candidate_ids),
        "already_tracked_channel": already_tracked,
        "below_view_floor": below_views,
        "below_breakout_ratio": below_ratio,
        "surfaced": len(surfaced),
        "quota_used": yt.quota_used,
    }
    logger.info("Video discovery complete: %s", report)
    return report


async def discover_breakout_videos_all_active_niches(
    db: AsyncSession, yt: YouTubeClient, cfg: AppSettings
) -> dict:
    """Runs discover_breakout_videos for every active niche, same
    per-niche failure isolation as discover_all_active_niches above."""
    slugs = (
        (await db.execute(select(Niche.slug).where(Niche.active.is_(True)))).scalars().all()
    )
    reports = []
    failed = []
    for slug in slugs:
        result = await db.execute(select(Niche).where(Niche.slug == slug))
        niche = result.scalar_one_or_none()
        if niche is None:
            continue
        try:
            reports.append(await discover_breakout_videos(db, yt, niche, cfg))
        except Exception as e:
            await db.rollback()
            logger.exception("Video discovery failed for niche %s", slug)
            failed.append({"niche": slug, "error": repr(e)})
    return {"niches": reports, "niches_failed": failed, "quota_used": yt.quota_used}
