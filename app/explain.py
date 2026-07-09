"""The "why is this breaking out" explainer: transcript + stats -> a short,
grounded explanation. Lazy and cached — generated once per video, the first
time a signed-in user clicks "Why?" and a transcript is (or becomes) ready,
then shared as a cache read by every future click on that video by anyone.

Deliberately NOT proactive like app/transcribe.py's backfill: this is the
one tier of the whole "why" feature that costs real per-call money, so it
only ever runs against real demand (see app/models.py's ExplainerInterest
for the same philosophy applied to transcript collection).
"""

import asyncio
import logging
from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing import grant_access, has_capacity
from app.config import settings
from app.models import Channel, ChannelBaseline, Explanation, OutlierScore, Transcript, Video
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
    "usual numbers, for a creator-analytics dashboard. Use ONLY the transcript "
    "and stats you're given — never invent facts, trends, or outside context. "
    "If the transcript doesn't reveal an obvious reason, say so plainly instead "
    "of guessing. Keep it to 2-4 sentences, direct and concrete, no generic "
    "advice like \"post consistently\" or \"use good thumbnails\"."
)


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

    fmt_label = "a Short" if context["is_short"] else "long-form"
    return (
        f'Video: "{context["title"]}" on {context["channel"]} ({context["niche"]})\n'
        f'Age: {context["age_days"]} days old, {fmt_label}\n'
        f"{stat_line}\n\n"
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

        context = await _build_context(db, video_id, transcript)
        if context is None:
            await _upsert_explanation(
                db,
                {
                    "video_id": video_id, "status": "failed", "model": None, "text": None,
                    "error": "video not found while building explanation context",
                },
            )
            return {"status": "failed", "text": None}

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
        if values["status"] == "ok":
            await grant_access(db, subscriber_id, video_id)
        return {"status": values["status"], "text": values["text"]}
