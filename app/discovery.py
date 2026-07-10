"""Automated channel discovery: keyword search per niche, quality-filtered,
so growing a niche's channel list doesn't require hand-guessing @handles.

search.list costs 100 quota units per call (vs. 2 for a channel refresh), so
this is deliberately bounded: AppSettings.discovery_queries_per_niche caps how
many keywords get searched per pass, and discovery_max_new_per_niche caps how
many channels actually get added, regardless of how many candidates surface.
"""

import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingest import channel_values
from app.models import AppSettings, Channel, Niche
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

    min_subs = niche.min_subscribers if niche.min_subscribers is not None else cfg.discovery_min_subscribers
    min_vids = niche.min_videos if niche.min_videos is not None else cfg.discovery_min_videos

    added = []
    rejected = 0
    if candidate_ids:
        items = await yt.channels_by_ids(list(candidate_ids))
        for item in items:
            if len(added) >= cfg.discovery_max_new_per_niche:
                break
            stats = item.get("statistics", {})
            if int(stats.get("subscriberCount", 0)) < min_subs or int(stats.get("videoCount", 0)) < min_vids:
                rejected += 1
                continue
            values = channel_values(item, niche.slug)
            stmt = pg_insert(Channel).values(**values).on_conflict_do_nothing(index_elements=[Channel.id])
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
