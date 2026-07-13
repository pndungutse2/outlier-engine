"""The "why is this breaking out" explainer: transcript + stats -> a short,
grounded explanation. Two ways an explanation gets made:

1. On demand (explain_video) — the first time a signed-in user clicks
   "Why?" on a video with a ready transcript. Paywall-gated (see
   app/billing.py); the historical default, and still how a brand-new
   video with no transcript yet gets one (an inline captions-only fetch).
2. Proactively (backfill_explanations) — a scheduler-driven batch job,
   same shape as app/transcribe.py's backfill, for outlier/interest-flagged
   videos that already have a ready transcript. Added once real usage
   proved gpt-4o-mini's per-call cost (a few tenths of a cent) was never
   the reason to gate this behind demand — unlike Whisper, which still is.

Both paths funnel through _generate_and_cache once a transcript is ready —
that's the only place the prompt/model/error-handling logic lives.
"""

import asyncio
import logging
from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.billing import grant_access, has_capacity
from app.config import settings
from app.models import (
    AppSettings,
    Channel,
    ChannelBaseline,
    ExplainerInterest,
    Explanation,
    OutlierScore,
    Topic,
    Transcript,
    Video,
    VideoTopic,
)
from app.patterns import cross_niche_topics, niche_score_benchmark
from app.transcribe import ERROR_MAX_LEN, ensure_transcript

logger = logging.getLogger("uvicorn.error")

# Serializes generation per video_id — without this, concurrent first-clicks
# on the same video each ran the full transcript-fetch + LLM pipeline
# independently (confirmed via production load test: N simultaneous clicks
# on an unexplained video = N separate paid OpenAI calls, with only the last
# DB write surviving). Single-worker deployment, same pattern as
# _dashboard_cache_locks in app/api.py.
_explain_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

MODEL_NAME = "gpt-4o-mini"
TRANSCRIPT_CHAR_CAP = 6000  # bounds cost per call; long videos lose late-video context

METHOD_TO_METRIC = {"velocity_v1": "velocity", "median_ratio_v1": "views"}

SYSTEM_PROMPT = (
    "You explain why a specific YouTube video is outperforming its channel's "
    "usual numbers, for a creator-analytics dashboard. Use ONLY the transcript, "
    "stats, and trend context you're given — never invent facts, trends, or "
    "outside context beyond that. The trend context (if present) is a "
    "server-computed fact, not something to elaborate on speculatively — use "
    "it only if it's actually relevant to the explanation. If nothing you're "
    "given reveals an obvious reason, say so plainly instead of guessing. Keep "
    "it to 2-4 sentences, direct and concrete, no generic advice like "
    "\"post consistently\" or \"use good thumbnails\"."
)


async def _trend_context(db: AsyncSession, video_id: str, niche: str, method: str | None) -> dict:
    """Roadmap M10: widens the explainer with Knowledge Graph (M5) and
    Trend Engine (M3/M4) signals — whether this video's own topics are
    trending across multiple niches right now, and how its score compares
    to a typical breakout in this niche. Both are server-computed facts
    handed to the LLM as pre-summarized values, not raw data — keeps the
    model grounded in the same "use only what you're given" discipline
    the transcript/stats context already has, rather than opening the
    door to it reasoning freely over a topic/niche dataset it can't see
    in full."""
    topic_terms_stmt = (
        select(Topic.term)
        .join(VideoTopic, VideoTopic.topic_id == Topic.id)
        .where(VideoTopic.video_id == video_id)
    )
    topic_terms = (await db.execute(topic_terms_stmt)).scalars().all()

    cross_niche_hit = None
    if topic_terms and method is not None:
        cross = await cross_niche_topics(db, method=method, min_niches=2, limit=50)
        by_term = {c["term"]: c for c in cross}
        for term in topic_terms:
            if term in by_term:
                cross_niche_hit = by_term[term]
                break

    benchmark = await niche_score_benchmark(db, method, niche) if method is not None else None

    return {
        "topic_terms": topic_terms,
        "cross_niche_hit": cross_niche_hit,
        "niche_benchmark": benchmark,
    }


async def _build_context(db: AsyncSession, video_id: str, transcript: Transcript) -> dict | None:
    video_stmt = (
        select(Video, Channel)
        .join(Channel, Channel.id == Video.channel_id)
        .where(Video.id == video_id)
    )
    row = (await db.execute(video_stmt)).first()
    if row is None:
        return None
    video, channel = row

    score = (
        await db.execute(
            select(OutlierScore)
            .where(OutlierScore.video_id == video_id)
            .order_by(OutlierScore.scored_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    baseline = None
    if score is not None:
        metric = METHOD_TO_METRIC.get(score.method)
        if metric is not None:
            baseline = (
                await db.execute(
                    select(ChannelBaseline)
                    .where(
                        ChannelBaseline.channel_id == channel.id,
                        ChannelBaseline.metric == metric,
                        ChannelBaseline.is_short == video.is_short,
                    )
                    .order_by(ChannelBaseline.computed_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()

    age_days = max((datetime.now(UTC) - video.published_at).days, 0)
    trend = await _trend_context(db, video_id, channel.niche, score.method if score else None)

    return {
        "title": video.title,
        "channel": channel.title,
        "niche": channel.niche,
        "age_days": age_days,
        "is_short": video.is_short,
        "score": score.score if score else None,
        "method": score.method if score else None,
        "baseline_median": baseline.median_views if baseline else None,
        "baseline_sample_size": baseline.sample_size if baseline else None,
        "transcript": transcript.text[:TRANSCRIPT_CHAR_CAP],
        "niche_benchmark": trend["niche_benchmark"],
        "cross_niche_hit": trend["cross_niche_hit"],
    }


def _format_user_prompt(context: dict) -> str:
    if context["score"] is not None and context["baseline_median"] is not None:
        metric_label = METHOD_TO_METRIC.get(context["method"], context["method"])
        stat_line = (
            f'This video is scoring {context["score"]:.2f}x its channel\'s baseline '
            f'{metric_label} ({context["baseline_median"]:.0f}, from '
            f'{context["baseline_sample_size"]} recent videos of the same format).'
        )
    elif context["score"] is not None:
        stat_line = f'This video is scoring {context["score"]:.2f}x its channel\'s usual baseline.'
    else:
        stat_line = "No stat comparison is available for this video yet."

    # Roadmap M10: pre-summarized Trend Engine/Knowledge Graph facts, only
    # included when they actually exist — an empty trend_lines list means
    # the prompt looks exactly like it did before this milestone.
    trend_lines = []
    if context.get("niche_benchmark") is not None and context["score"] is not None:
        trend_lines.append(
            f'A typical breakout in this niche scores about {context["niche_benchmark"]:.1f}x '
            "its channel's baseline."
        )
    hit = context.get("cross_niche_hit")
    if hit is not None:
        other_niches = [n for n in hit["niches"] if n != context["niche"]]
        if other_niches:
            trend_lines.append(
                f'This video touches on "{hit["term"]}", a topic also trending in '
                f'{len(other_niches)} other niche(s) this week ({", ".join(other_niches)}).'
            )
    trend_block = ("\n".join(trend_lines) + "\n") if trend_lines else ""

    fmt_label = "a Short" if context["is_short"] else "long-form"
    return (
        f'Video: "{context["title"]}" on {context["channel"]} ({context["niche"]})\n'
        f'Age: {context["age_days"]} days old, {fmt_label}\n'
        f"{stat_line}\n"
        f"{trend_block}\n"
        f"Transcript:\n{context['transcript']}\n\n"
        "In 2-4 sentences, explain why this video is likely outperforming the "
        "channel's baseline."
    )


async def _call_llm(context: dict) -> str:
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=settings.openai_api_key)
    resp = await client.chat.completions.create(
        model=MODEL_NAME,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _format_user_prompt(context)},
        ],
        max_tokens=300,
        temperature=0.4,
    )
    return (resp.choices[0].message.content or "").strip()


async def _upsert_explanation(db: AsyncSession, values: dict) -> None:
    stmt = pg_insert(Explanation).values(**values)
    stmt = stmt.on_conflict_do_update(index_elements=[Explanation.video_id], set_=values)
    try:
        await db.execute(stmt)
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        logger.exception("Explanation upsert failed for %s", values.get("video_id"))


async def _get_cached_explanation(db: AsyncSession, video_id: str) -> Explanation | None:
    return (
        await db.execute(select(Explanation).where(Explanation.video_id == video_id))
    ).scalar_one_or_none()


async def explain_video(db: AsyncSession, video_id: str, subscriber_id: int) -> dict:
    """The orchestrator behind POST /explain-interest for signed-in users.
    Returns {"status": "ok"|"pending"|"failed"|"paywalled", "text": str | None}.

    Capacity is checked (read-only) before handing back or generating real
    content, so an over-limit free user is turned away before anything gets
    spent. The slot itself is only spent (grant_access) once a real answer
    is actually in hand — a pending/failed generation attempt never costs a
    free user their slot; they can just try again later for free."""
    existing = await _get_cached_explanation(db, video_id)
    if existing is not None and existing.status == "ok":
        if not await has_capacity(db, subscriber_id, video_id):
            return {"status": "paywalled", "text": None}
        await grant_access(db, subscriber_id, video_id)
        return {"status": "ok", "text": existing.text}

    async with _explain_locks[video_id]:
        # Another request may have finished generating while we waited.
        existing = await _get_cached_explanation(db, video_id)
        if existing is not None and existing.status == "ok":
            if not await has_capacity(db, subscriber_id, video_id):
                return {"status": "paywalled", "text": None}
            await grant_access(db, subscriber_id, video_id)
            return {"status": "ok", "text": existing.text}

        # About to do real transcript/LLM work for a video with no answer
        # yet — gate it before spending anything. Slot is granted only if
        # generation actually succeeds, below.
        if not await has_capacity(db, subscriber_id, video_id):
            return {"status": "paywalled", "text": None}

        if not settings.openai_api_key:
            return {"status": "pending", "text": None}

        transcript = (
            await db.execute(select(Transcript).where(Transcript.video_id == video_id))
        ).scalar_one_or_none()
        if transcript is None or transcript.status != "ok":
            try:
                # Captions only (allow_whisper=False) — fast enough to do
                # inline on a request the user is waiting on; Whisper stays
                # backfill-only.
                transcript = await ensure_transcript(db, video_id, allow_whisper=False)
            except Exception:
                logger.exception("Inline transcript fetch failed for %s", video_id)
                transcript = None

        if transcript is None or transcript.status != "ok" or not transcript.text:
            pending_values = {
                "video_id": video_id, "status": "pending", "model": None,
                "text": None, "error": None,
            }
            await _upsert_explanation(db, pending_values)
            return {"status": "pending", "text": None}

        result = await _generate_and_cache(db, video_id, transcript)
        if result["status"] == "ok":
            await grant_access(db, subscriber_id, video_id)
        return result


async def _generate_and_cache(db: AsyncSession, video_id: str, transcript: Transcript) -> dict:
    """The pure generation step, given a video with a ready transcript — no
    subscriber, no paywall, just context-build + LLM call + upsert. Shared
    by explain_video (on-demand) and backfill_explanations (proactive)."""
    context = await _build_context(db, video_id, transcript)
    if context is None:
        values = {
            "video_id": video_id, "status": "failed", "model": None, "text": None,
            "error": "video not found while building explanation context",
        }
    else:
        try:
            text = await _call_llm(context)
            if not text:
                raise RuntimeError("empty response from LLM")
            values = {
                "video_id": video_id, "status": "ok", "model": MODEL_NAME,
                "text": text, "error": None,
            }
        except Exception as e:
            logger.exception("Explanation generation failed for %s", video_id)
            values = {
                "video_id": video_id, "status": "failed", "model": MODEL_NAME, "text": None,
                "error": repr(e)[:ERROR_MAX_LEN],
            }

    await _upsert_explanation(db, values)
    return {"status": values["status"], "text": values["text"]}


async def _candidate_video_ids(db: AsyncSession, limit: int) -> list[str]:
    """Outlier-flagged videos, or videos with at least one "Why?" click,
    that already have a ready (status="ok") transcript but no real
    (status="ok") explanation yet. Mirrors app/transcribe.py's
    _candidate_video_ids, plus the transcript-readiness condition."""
    latest_score = (
        select(OutlierScore)
        .distinct(OutlierScore.video_id, OutlierScore.method)
        .order_by(OutlierScore.video_id, OutlierScore.method, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest_score)
    outlier_video_ids = select(score.video_id).where(score.is_outlier.is_(True))
    interest_video_ids = select(ExplainerInterest.video_id).distinct()
    ready_transcript_ids = select(Transcript.video_id).where(Transcript.status == "ok")

    stmt = (
        select(Video.id)
        .distinct()
        .outerjoin(Explanation, Explanation.video_id == Video.id)
        .where(
            or_(Video.id.in_(outlier_video_ids), Video.id.in_(interest_video_ids)),
            Video.id.in_(ready_transcript_ids),
            or_(Explanation.id.is_(None), Explanation.status != "ok"),
        )
        .limit(limit)
    )
    return (await db.execute(stmt)).scalars().all()


async def backfill_explanations(
    db: AsyncSession, cfg: AppSettings, limit: int | None = None
) -> dict:
    """Proactively generates explanations for outlier/interest-flagged
    videos that already have a ready transcript. Never paywalled — this
    isn't spent against any subscriber's free-tier count. Uses the same
    per-video lock as the on-demand path so a live click and a backfill
    pass can't double-call the LLM for the same video."""
    cap = limit if limit is not None else cfg.explanation_max_per_run
    video_ids = await _candidate_video_ids(db, cap)

    by_status: dict[str, int] = {}
    errored = 0
    for video_id in video_ids:
        try:
            async with _explain_locks[video_id]:
                existing = await _get_cached_explanation(db, video_id)
                if existing is not None and existing.status == "ok":
                    continue  # an on-demand click already finished this one
                transcript = (
                    await db.execute(select(Transcript).where(Transcript.video_id == video_id))
                ).scalar_one_or_none()
                if transcript is None or transcript.status != "ok":
                    continue  # shouldn't happen given the candidate query, but safe
                result = await _generate_and_cache(db, video_id, transcript)
                by_status[result["status"]] = by_status.get(result["status"], 0) + 1
        except Exception:
            logger.exception("Explanation backfill failed unexpectedly for %s", video_id)
            await db.rollback()
            errored += 1

    report = {"candidates": len(video_ids), "by_status": by_status, "errored": errored}
    logger.info("Explanation backfill complete: %s", report)
    return report
