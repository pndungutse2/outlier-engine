"""YouTube Shorts assembly — turns the same share-card PNGs app/social.py
renders for the Instagram carousel into a vertical slideshow video, via
ffmpeg. Deliberately no new card-rendering logic: each square 1080x1080
card is letterboxed onto a 1080x1920 canvas in the identical void
background color, so there's no visible seam — reuses everything already
built and verified for Instagram instead of a separate vertical-native
renderer.

Narration (app/narration.py, OpenAI TTS) is optional: when
OPENAI_API_KEY is set, each slide gets a spoken line and its on-screen
duration is sized to match that line's real length; when it isn't, every
slide just holds for SECONDS_PER_SLIDE and the video is silent — the same
behavior this module had before narration existed.
"""

import asyncio
import io
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import narration
from app.models import AppSettings
from app.social import (
    _VOID,
    build_social_caption,
    carousel_slides,
    render_follow_card,
    render_overview_card,
    render_share_card,
    top_outlier_per_niche,
)
from app.youtube_upload import upload_short

SHORT_W, SHORT_H = 1080, 1920
SECONDS_PER_SLIDE = 3.5  # fallback duration when narration is unavailable

# When narrated, a slide holds for its spoken line's length plus this much
# trailing quiet — long enough to read the card without feeling rushed,
# short enough that a one-word slide (the follow CTA) doesn't drag.
MIN_SLIDE_DURATION = 2.5
SLIDE_PADDING = 0.6


class ShortsAssemblyError(Exception):
    """ffmpeg failed to assemble the slideshow."""


class NoOutliersToPost(Exception):
    """No current outlier in any niche — nothing to build a Short from."""


def _letterbox(png_bytes: bytes) -> Image.Image:
    card = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    canvas = Image.new("RGB", (SHORT_W, SHORT_H), _VOID)
    y = (SHORT_H - card.height) // 2
    canvas.paste(card, (0, y))
    return canvas


def _render_slide_png(slide: dict, items_by_niche: dict, items: list[dict]) -> bytes:
    if slide["key"] == "follow":
        return render_follow_card()
    if slide["key"] == "overview":
        return render_overview_card(items)
    return render_share_card(items_by_niche[slide["niche"]])


async def _run_ffmpeg(*args: str, cwd: Path) -> None:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise ShortsAssemblyError(
            f"ffmpeg failed (exit {proc.returncode}): {stderr.decode(errors='replace')[-2000:]}"
        )


async def _probe_duration(path: Path) -> float:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise ShortsAssemblyError(f"ffprobe failed: {stderr.decode(errors='replace')[-500:]}")
    return float(stdout.decode().strip())


def _concat_list(lines: list[str]) -> str:
    return "\n".join(lines)


async def render_short_video(slides: list[dict], items: list[dict]) -> bytes:
    """Renders each slide (the same slide list carousel_slides() builds
    for Instagram), letterboxes it to 1080x1920, and concatenates them
    via ffmpeg's concat demuxer. Adds a narrated audio track when
    narration.is_configured() — each slide's duration then matches its
    spoken line instead of the fixed SECONDS_PER_SLIDE fallback."""
    items_by_niche = {it["niche"]: it for it in items}
    narrated = narration.is_configured()

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        video_lines: list[str] = []
        audio_lines: list[str] = []

        for i, slide in enumerate(slides):
            png_bytes = _render_slide_png(slide, items_by_niche, items)
            frame = _letterbox(png_bytes)
            frame_path = tmp_path / f"frame_{i:02d}.png"
            frame.save(frame_path)

            if narrated:
                text = narration.slide_narration_text(slide, items, items_by_niche)
                narr_bytes = await narration.synthesize(text)
                narr_path = tmp_path / f"narr_{i:02d}.mp3"
                narr_path.write_bytes(narr_bytes)
                narr_dur = await _probe_duration(narr_path)
                slide_dur = max(MIN_SLIDE_DURATION, narr_dur + SLIDE_PADDING)
                silence_dur = slide_dur - narr_dur

                sil_path = tmp_path / f"sil_{i:02d}.mp3"
                await _run_ffmpeg(
                    "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
                    "-t", f"{silence_dur:.3f}", "-q:a", "9", str(sil_path),
                    cwd=tmp_path,
                )
                audio_lines += [f"file '{narr_path.name}'", f"file '{sil_path.name}'"]
            else:
                slide_dur = SECONDS_PER_SLIDE

            video_lines += [f"file '{frame_path.name}'", f"duration {slide_dur}"]

        # No trailing repeat of the last file — verified empirically against
        # this ffmpeg build (7.1.5) that the commonly-cited "repeat the last
        # frame with no duration" trick actually adds a full phantom extra
        # segment here; a plain file/duration pair per slide gives the
        # correct total instead.
        video_list_path = tmp_path / "frames.txt"
        video_list_path.write_text(_concat_list(video_lines))

        silent_path = tmp_path / "silent.mp4"
        await _run_ffmpeg(
            "-f", "concat", "-safe", "0", "-i", video_list_path.name,
            "-vf", "fps=30,format=yuv420p",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            silent_path.name,
            cwd=tmp_path,
        )

        if not narrated:
            return silent_path.read_bytes()

        audio_list_path = tmp_path / "audio.txt"
        audio_list_path.write_text(_concat_list(audio_lines))
        audio_path = tmp_path / "narration.m4a"
        await _run_ffmpeg(
            "-f", "concat", "-safe", "0", "-i", audio_list_path.name,
            "-c:a", "aac", audio_path.name,
            cwd=tmp_path,
        )

        final_path = tmp_path / "short.mp4"
        await _run_ffmpeg(
            "-i", silent_path.name, "-i", audio_path.name,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-shortest",
            final_path.name,
            cwd=tmp_path,
        )
        return final_path.read_bytes()


def build_short_title(items: list[dict]) -> str:
    date_str = datetime.now(UTC).strftime("%B %-d")
    n = len(items)
    sector_word = "sector" if n == 1 else "sectors"
    return f"Today's Biggest YouTube Breakouts — {date_str} ({n} {sector_word}) #Shorts"


async def post_short_now(db: AsyncSession) -> dict:
    """Assembles today's top-outlier-per-niche carousel into a Short and
    uploads it to YouTube — the single implementation shared by the
    manual admin button (POST /admin/social-caption/post-short), the
    manual /jobs/post-short trigger, and the scheduler's automatic run,
    so all three stay in sync instead of drifting apart. Raises
    NoOutliersToPost / ShortsAssemblyError / YouTubeNotConfigured /
    YouTubeUploadError — every caller already knows how to turn those
    into its own error response.

    Records AppSettings.last_shorts_upload_at on success regardless of
    which caller triggered it — a manual post today should count as
    "already posted today" for the scheduler's own due-check too, so it
    doesn't fire again a few minutes later and upload a near-duplicate
    of what a human just posted by hand."""
    items = await top_outlier_per_niche(db)
    if not items:
        raise NoOutliersToPost()
    slides = carousel_slides(items)
    title = build_short_title(items)
    description = build_social_caption(items)
    video_bytes = await render_short_video(slides, items)
    result = await upload_short(video_bytes, title, description)

    cfg = (await db.execute(select(AppSettings).where(AppSettings.id == 1))).scalar_one_or_none()
    if cfg is not None:
        cfg.last_shorts_upload_at = datetime.now(UTC)
        await db.commit()
    return result
