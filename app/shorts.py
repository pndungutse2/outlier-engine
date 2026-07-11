"""YouTube Shorts assembly — turns the same share-card PNGs app/social.py
renders for the Instagram carousel into a silent vertical slideshow video,
via ffmpeg. Deliberately no new card-rendering logic: each square
1080x1080 card is letterboxed onto a 1080x1920 canvas in the identical
void background color, so there's no visible seam — reuses everything
already built and verified for Instagram instead of a separate
vertical-native renderer. No music/voiceover in this version; YouTube
accepts a silent Short fine, that's just a known v1 limitation.
"""

import asyncio
import io
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image

from app.social import _VOID, render_follow_card, render_overview_card, render_share_card

SHORT_W, SHORT_H = 1080, 1920
SECONDS_PER_SLIDE = 3.5


class ShortsAssemblyError(Exception):
    """ffmpeg failed to assemble the slideshow."""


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


async def render_short_video(slides: list[dict], items: list[dict]) -> bytes:
    """Renders each slide (the same slide list carousel_slides() builds
    for Instagram), letterboxes it to 1080x1920, and concatenates them
    into a silent MP4 via ffmpeg's concat demuxer, each frame held for
    SECONDS_PER_SLIDE."""
    items_by_niche = {it["niche"]: it for it in items}
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        frame_paths = []
        for i, slide in enumerate(slides):
            png_bytes = _render_slide_png(slide, items_by_niche, items)
            frame = _letterbox(png_bytes)
            frame_path = tmp_path / f"frame_{i:02d}.png"
            frame.save(frame_path)
            frame_paths.append(frame_path)

        list_path = tmp_path / "frames.txt"
        # No trailing repeat of the last file — verified empirically against
        # this ffmpeg build (7.1.5) that the commonly-cited "repeat the last
        # frame with no duration" trick actually adds a full phantom extra
        # segment here (3 slides at 3.5s each came out 14s, not 10.5s); a
        # plain file/duration pair per slide gives the correct total.
        lines = []
        for p in frame_paths:
            lines.append(f"file '{p.name}'")
            lines.append(f"duration {SECONDS_PER_SLIDE}")
        list_path.write_text("\n".join(lines))

        out_path = tmp_path / "short.mp4"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-vf", "fps=30,format=yuv420p",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(out_path),
            cwd=tmp_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise ShortsAssemblyError(
                f"ffmpeg failed (exit {proc.returncode}): {stderr.decode(errors='replace')[-2000:]}"
            )
        return out_path.read_bytes()


def build_short_title(items: list[dict]) -> str:
    date_str = datetime.now(UTC).strftime("%B %-d")
    n = len(items)
    sector_word = "sector" if n == 1 else "sectors"
    return f"Today's Biggest YouTube Breakouts — {date_str} ({n} {sector_word}) #Shorts"
