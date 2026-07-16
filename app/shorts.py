"""YouTube Shorts assembly — turns the same share-card PNGs app/social.py
renders for the Instagram carousel into a vertical slideshow video, via
ffmpeg. Deliberately no new card-rendering logic for most slides: each
square 1080x1080 card is letterboxed onto a 1080x1920 canvas in the
identical void background color, so there's no visible seam — reuses
everything already built and verified for Instagram instead of a
separate vertical-native renderer. The one exception is the hero slide
(the single highest-scoring item) — see growth_chart_frames() below.

Narration (app/narration.py, OpenAI TTS) is optional: when
OPENAI_API_KEY is set, each slide gets a spoken line and its on-screen
duration is sized to match that line's real length; when it isn't, every
slide just holds for SECONDS_PER_SLIDE. Background music (app/music.py)
is separately optional — mixed in under narration when both are
available, or under a silent video when only music is configured; a
Short with neither renders exactly as it did before either existed.
"""

import asyncio
import io
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import music, narration
from app.models import AppSettings, StatSnapshot
from app.social import (
    _VOID,
    MIN_SNAPSHOTS_FOR_CHART,
    build_social_caption,
    carousel_slides,
    growth_chart_frames,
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

# Hero slide (see render_short_video): how many frames the growth-chart
# animation renders, and how much of the slide's total duration the ramp
# itself takes before holding on the final frame — capped to a fraction
# of the slide's actual duration so a very short (unnarrated) slide
# doesn't get a ramp longer than the slide itself.
CHART_N_FRAMES = 22
CHART_RAMP_SECONDS = 1.5

MUSIC_VOLUME_DB = -22  # under the narration, present but not competing with it
MUSIC_INTRO_SECONDS = 3  # music plays only this long, then silence — an intro sting, not a bed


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


async def _hero_chart_frames(db: AsyncSession, item: dict) -> list[bytes] | None:
    """None when there isn't enough real history to animate — the caller
    falls back to the ordinary static card, same as it always has."""
    stmt = (
        select(StatSnapshot)
        .where(StatSnapshot.video_id == item["video_id"])
        .order_by(StatSnapshot.captured_at)
    )
    snapshots = (await db.execute(stmt)).scalars().all()
    if len(snapshots) < MIN_SNAPSHOTS_FOR_CHART:
        return None
    return growth_chart_frames(snapshots, item, n_frames=CHART_N_FRAMES)


async def render_short_video(db: AsyncSession, slides: list[dict], items: list[dict]) -> bytes:
    """Renders each slide (the same slide list carousel_slides() builds
    for Instagram), letterboxes it to 1080x1920, and concatenates them
    via ffmpeg's concat demuxer. The hero slide (items[0] — the single
    highest-scoring item, since items is score-sorted and carousel_slides()
    preserves that order) gets an animated growth-chart treatment instead
    of a static card when there's enough real StatSnapshot history for
    it (see _hero_chart_frames); every other slide is unchanged. Adds a
    narrated audio track when narration.is_configured() — each slide's
    duration then matches its spoken line instead of the fixed
    SECONDS_PER_SLIDE fallback — and mixes in background music under
    that (or under silence, if unnarrated) when music.is_configured()."""
    items_by_niche = {it["niche"]: it for it in items}
    narrated = narration.is_configured()
    hero_niche = items[0]["niche"] if items else None

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        video_lines: list[str] = []
        audio_lines: list[str] = []
        frame_idx = 0

        for i, slide in enumerate(slides):
            chart_frames = None
            if slide["niche"] is not None and slide["niche"] == hero_niche:
                chart_frames = await _hero_chart_frames(db, items_by_niche[slide["niche"]])

            frame_paths = []
            for png_bytes in chart_frames or [_render_slide_png(slide, items_by_niche, items)]:
                frame = _letterbox(png_bytes)
                frame_path = tmp_path / f"frame_{frame_idx:02d}.png"
                frame.save(frame_path)
                frame_idx += 1
                frame_paths.append(frame_path)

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

            if len(frame_paths) == 1:
                video_lines += [f"file '{frame_paths[0].name}'", f"duration {slide_dur}"]
            else:
                # Animated hero slide: a short ramp across most of the
                # frames, then hold on the final (fully-grown) frame for
                # whatever's left of the slide's total duration — capped
                # so a short, unnarrated slide never gets a ramp longer
                # than the slide itself.
                ramp_total = min(CHART_RAMP_SECONDS, slide_dur * 0.6)
                per_frame = ramp_total / (len(frame_paths) - 1)
                hold_dur = slide_dur - ramp_total
                for fp in frame_paths[:-1]:
                    video_lines += [f"file '{fp.name}'", f"duration {per_frame:.3f}"]
                video_lines += [f"file '{frame_paths[-1].name}'", f"duration {hold_dur:.3f}"]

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

        music_configured = music.is_configured()
        if not narrated and not music_configured:
            return silent_path.read_bytes()

        voice_path = None
        if narrated:
            audio_list_path = tmp_path / "audio.txt"
            audio_list_path.write_text(_concat_list(audio_lines))
            voice_path = tmp_path / "narration.m4a"
            await _run_ffmpeg(
                "-f", "concat", "-safe", "0", "-i", audio_list_path.name,
                "-c:a", "aac", voice_path.name,
                cwd=tmp_path,
            )

        music_path = None
        if music_configured:
            total_dur = await _probe_duration(silent_path)
            intro_dur = min(MUSIC_INTRO_SECONDS, total_dur)
            track = music.pick_track()
            music_path = tmp_path / "music.m4a"
            # -t placed before -i makes it an INPUT option (trims/loops
            # the track to intro_dur seconds of source audio) rather
            # than an output duration cap — the latter would silently
            # override apad's padding and cut the whole file back down
            # to intro_dur, verified the hard way against the real
            # track. Only the first intro_dur seconds are real track
            # audio; apad then pads the rest with silence out to the
            # full video length — an intro sting, not a bed under the
            # whole narration.
            await _run_ffmpeg(
                "-stream_loop", "-1", "-t", f"{intro_dur:.3f}", "-i", str(track),
                "-af", f"volume={MUSIC_VOLUME_DB}dB,apad=whole_dur={total_dur:.3f}",
                "-c:a", "aac", music_path.name,
                cwd=tmp_path,
            )

        if voice_path is not None and music_path is not None:
            final_audio = tmp_path / "mixed.m4a"
            await _run_ffmpeg(
                "-i", voice_path.name, "-i", music_path.name,
                "-filter_complex", "amix=inputs=2:duration=first:dropout_transition=0:normalize=0",
                "-c:a", "aac", final_audio.name,
                cwd=tmp_path,
            )
        elif voice_path is not None:
            final_audio = voice_path
        else:
            final_audio = music_path

        final_path = tmp_path / "short.mp4"
        await _run_ffmpeg(
            "-i", silent_path.name, "-i", final_audio.name,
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
    video_bytes = await render_short_video(db, slides, items)
    result = await upload_short(video_bytes, title, description)

    cfg = (await db.execute(select(AppSettings).where(AppSettings.id == 1))).scalar_one_or_none()
    if cfg is not None:
        cfg.last_shorts_upload_at = datetime.now(UTC)
        await db.commit()
    return result
