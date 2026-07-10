"""Transcript collection: data layer for the future "why is this breaking
out" explainer. NOT the explainer itself — just getting a transcript for a
video, English-focused, YouTube's own captions prioritized over paying to
transcribe ourselves.

3-tier cascade per video, cheapest first, stopping at the first success:
  1. Native English captions (creator-uploaded or auto-captions) — free.
  2. Any-language captions, auto-translated to English by YouTube itself —
     free, and this is what makes non-English source videos work without any
     extra engineering.
  3. Whisper "translate" mode (audio -> English text, any source language) —
     only when 1-2 find nothing. The only tier that costs money.

youtube-transcript-api's underlying endpoint is unofficial and can be
rate-limited or blocked from datacenter IPs (including Railway) without
warning. If tiers 1-2 start failing in production, Whisper fallback absorbs
the load automatically (at real cost) — that's a cost/reliability tradeoff to
watch via /settings, not a hard blocker.
"""

import asyncio
import logging
import os
import random
import shutil
import tempfile
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from youtube_transcript_api import (
    NoTranscriptFound,
    TranscriptsDisabled,
    VideoUnavailable,
    YouTubeTranscriptApi,
)

from app.config import settings
from app.models import AppSettings, ExplainerInterest, OutlierScore, Transcript, Video

logger = logging.getLogger("uvicorn.error")

# Transcript.error is String(255) — real yt-dlp/OpenAI failures (YouTube's
# bot-check message in particular) can run to several hundred characters.
ERROR_MAX_LEN = 255


def _fetch_captions_sync(video_id: str) -> tuple[str, str, str] | None:
    api = YouTubeTranscriptApi()
    try:
        transcript_list = api.list(video_id)
    except (TranscriptsDisabled, NoTranscriptFound, VideoUnavailable):
        return None

    try:
        transcript = transcript_list.find_transcript(["en"])
        text = " ".join(snippet.text for snippet in transcript.fetch()).strip()
        if text:
            return text, "youtube_captions", transcript.language_code
    except NoTranscriptFound:
        pass

    for transcript in transcript_list:
        if not transcript.is_translatable:
            continue
        try:
            text = " ".join(snippet.text for snippet in transcript.translate("en").fetch()).strip()
        except Exception:
            continue
        if text:
            return text, "youtube_captions_translated", transcript.language_code
    return None


async def fetch_captions(video_id: str) -> tuple[str, str, str] | None:
    """Tiers 1-2: YouTube's own captions, English or translated-to-English.
    Returns (text, source, language) or None if no usable captions exist.
    Runs off the event loop — youtube-transcript-api is a blocking HTTP client."""
    try:
        return await asyncio.to_thread(_fetch_captions_sync, video_id)
    except Exception:
        logger.warning("Caption fetch failed for %s", video_id, exc_info=True)
        return None


_cookiefile_path_cache: str | None = None


def _cookiefile_path() -> str | None:
    """Writes settings.yt_dlp_cookies (a cookies.txt file's raw content, from
    a Railway env var) to disk once per process — yt-dlp's cookiefile option
    needs an actual path, not the content itself. None (no cookies passed,
    today's behavior) when unset. Not thread-safe against concurrent first
    calls, but backfill_transcripts only ever processes one video at a time."""
    global _cookiefile_path_cache
    if not settings.yt_dlp_cookies:
        return None
    if _cookiefile_path_cache is None:
        fd, path = tempfile.mkstemp(prefix="yt_cookies_", suffix=".txt")
        with os.fdopen(fd, "w") as f:
            f.write(settings.yt_dlp_cookies)
        _cookiefile_path_cache = path
    return _cookiefile_path_cache


def _download_audio_sync(video_id: str) -> str:
    import yt_dlp

    tmp_dir = tempfile.mkdtemp(prefix="transcribe_")
    ydl_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": os.path.join(tmp_dir, "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    cookiefile = _cookiefile_path()
    if cookiefile:
        ydl_opts["cookiefile"] = cookiefile
    if settings.yt_dlp_pot_provider_url:
        ydl_opts["extractor_args"] = {
            "youtubepot-bgutilhttp": {"base_url": [settings.yt_dlp_pot_provider_url]}
        }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
    files = os.listdir(tmp_dir)
    if not files:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError("yt-dlp produced no audio file")
    return os.path.join(tmp_dir, files[0])


async def transcribe_with_whisper(video_id: str) -> tuple[str, str | None] | None:
    """Tier 3: download audio, run it through Whisper's translate task (audio
    -> English text, regardless of source language). Only called when tiers
    1-2 found no captions and OPENAI_API_KEY is set. Returns (text, source_language)."""
    from openai import AsyncOpenAI

    audio_path = await asyncio.to_thread(_download_audio_sync, video_id)
    try:
        client = AsyncOpenAI(api_key=settings.openai_api_key)
        with open(audio_path, "rb") as f:
            result = await client.audio.translations.create(
                model="whisper-1", file=f, response_format="verbose_json"
            )
        text = (result.text or "").strip()
        if not text:
            return None
        return text, getattr(result, "language", None)
    finally:
        shutil.rmtree(os.path.dirname(audio_path), ignore_errors=True)


async def ensure_transcript(
    db: AsyncSession, video_id: str, allow_whisper: bool = True
) -> Transcript:
    """Run the cascade for one video and upsert the result. Always re-attempts
    when called directly — backfill_transcripts is what skips already-ok rows.
    allow_whisper=False stops after captions (tiers 1-2) — for callers on a
    user-facing request that can't afford Whisper's download+transcribe
    latency (see app/explain.py)."""
    now = datetime.now(UTC)

    captions = await fetch_captions(video_id)
    if captions is not None:
        text, source, language = captions
        values = {
            "video_id": video_id, "status": "ok", "source": source,
            "language": language, "text": text, "error": None, "fetched_at": now,
        }
    elif settings.openai_api_key and allow_whisper:
        try:
            whisper_result = await transcribe_with_whisper(video_id)
            whisper_error = None
        except Exception as e:
            logger.exception("Whisper transcription failed for %s", video_id)
            whisper_result = None
            whisper_error = repr(e)[:ERROR_MAX_LEN]

        if whisper_result is not None:
            text, language = whisper_result
            values = {
                "video_id": video_id, "status": "ok", "source": "whisper",
                "language": language, "text": text, "error": None, "fetched_at": now,
            }
        else:
            values = {
                "video_id": video_id, "status": "failed", "source": None,
                "language": None, "text": None,
                "error": whisper_error or "whisper produced no transcript",
                "fetched_at": now,
            }
    else:
        if not allow_whisper:
            reason = "no YouTube captions available; Whisper skipped for this request"
        else:
            reason = "no YouTube captions available; OPENAI_API_KEY unset"
        values = {
            "video_id": video_id, "status": "unavailable", "source": None,
            "language": None, "text": None,
            "error": reason,
            "fetched_at": now,
        }

    stmt = pg_insert(Transcript).values(**values)
    stmt = stmt.on_conflict_do_update(index_elements=[Transcript.video_id], set_=values)
    await db.execute(stmt)
    await db.commit()
    row_stmt = select(Transcript).where(Transcript.video_id == video_id)
    return (await db.execute(row_stmt)).scalar_one()


async def _ensure_transcript_safe(db: AsyncSession, video_id: str) -> Transcript | None:
    """ensure_transcript, but a single video's failure (DB error, unexpected
    exception from a tier) can't sink the whole batch — mirrors refresh_all's
    per-channel isolation in app/ingest.py."""
    try:
        return await ensure_transcript(db, video_id)
    except SQLAlchemyError:
        await db.rollback()
        logger.exception("Transcript upsert failed for %s", video_id)
    except Exception:
        logger.exception("Transcript cascade failed unexpectedly for %s", video_id)
    return None


async def _candidate_video_ids(db: AsyncSession, limit: int) -> list[str]:
    """Outlier-flagged videos, or videos with at least one "Why?" click, that
    don't already have a status="ok" transcript."""
    latest_score = (
        select(OutlierScore)
        .distinct(OutlierScore.video_id, OutlierScore.method)
        .order_by(OutlierScore.video_id, OutlierScore.method, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest_score)
    outlier_video_ids = select(score.video_id).where(score.is_outlier.is_(True))
    interest_video_ids = select(ExplainerInterest.video_id).distinct()

    stmt = (
        select(Video.id)
        .distinct()
        .outerjoin(Transcript, Transcript.video_id == Video.id)
        .where(
            or_(Video.id.in_(outlier_video_ids), Video.id.in_(interest_video_ids)),
            or_(Transcript.id.is_(None), Transcript.status != "ok"),
        )
        .limit(limit)
    )
    return (await db.execute(stmt)).scalars().all()


async def backfill_transcripts(
    db: AsyncSession, cfg: AppSettings, limit: int | None = None
) -> dict:
    """Find candidate videos and run the cascade for up to `limit` of them
    (defaults to cfg.transcription_max_per_run — the cost cap)."""
    cap = limit if limit is not None else cfg.transcription_max_per_run
    video_ids = await _candidate_video_ids(db, cap)

    by_status: dict[str, int] = {}
    by_source: dict[str, int] = {}
    errored = 0
    for i, video_id in enumerate(video_ids):
        if i > 0:
            # yt-dlp's own sleep_interval/max_sleep_interval only pace
            # items within a single multi-URL invocation — never applicable
            # here, since _download_audio_sync gets a fresh YoutubeDL() per
            # video (always "item 1 of 1" from yt-dlp's perspective). Real
            # pacing has to happen at this loop level instead: without it,
            # a full batch fires back-to-back, which is the exact bot-like
            # burst pattern that got the cookies account's session
            # flagged/logged out once already.
            await asyncio.sleep(random.uniform(3, 8))
        transcript = await _ensure_transcript_safe(db, video_id)
        if transcript is None:
            errored += 1
            continue
        by_status[transcript.status] = by_status.get(transcript.status, 0) + 1
        if transcript.source:
            by_source[transcript.source] = by_source.get(transcript.source, 0) + 1

    report = {
        "candidates": len(video_ids),
        "by_status": by_status,
        "by_source": by_source,
        "errored": errored,
    }
    logger.info("Transcription backfill complete: %s", report)
    return report
