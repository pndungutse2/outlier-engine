"""Long-form, script-driven video assembly — the landscape/analytical
counterpart to app/shorts.py's automatic vertical Shorts. Where Shorts
auto-pick today's top outlier and assemble a slideshow, this takes a
hand-written script (a YAML file — see scripts/longform/ — a list of
sections, each a narration line plus a visual cue) and renders it as a
real 1920x1080 video. Reuses app/social.py's/app/diagrams.py's Pillow
renderers and the same ffmpeg concat-demuxer assembly app/shorts.py
already proved out — just a wider canvas, and no automatic content
selection: the operator supplies the narrative.

Two visual types (chart_real_outlier, chart_decay_curve) are backed by
real, live-fetched data rather than anything in the YAML — see
_fetch_data_context. Their narration lines in the YAML are Python
str.format() templates filled in with whatever real numbers were
actually found (e.g. "{ratio:.0f} times its own subscriber base"),
never fabricated to match a script's original claim if live data comes
in different from what was drafted.

No background music for v1 — a 9-11 minute analytical video is a
different pacing job than a 20-second Short, and no script written so
far calls for a bed under the whole thing.
"""

import io
import tempfile
from pathlib import Path

from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from app import narration
from app.diagrams import (
    LONG_H,
    LONG_W,
    render_comparison_diagram,
    render_dashboard_summary,
    render_quote_card,
    render_three_tier_diagram,
)
from app.digest import _niche_title
from app.ffmpeg_utils import concat_list, probe_duration, run_ffmpeg
from app.social import (
    _VOID,
    decay_chart_frames,
    decaying_generalist_example,
    growth_chart_frames,
    qualifying_outlier_examples,
)

MIN_SECTION_DURATION = 3.0
SECTION_PADDING = 0.8
CHART_N_FRAMES = 22
CHART_RAMP_SECONDS = 2.0


class LongformAssemblyError(Exception):
    """ffmpeg failed to assemble the long-form video."""


class LongformNarrationRequired(Exception):
    """Unlike Shorts, there's no sensible silent fallback here — every
    section's on-screen duration is defined by its spoken line, so
    OPENAI_API_KEY must be set to render at all."""


class LongformDataUnavailable(Exception):
    """A script section's visual needs a real, currently-qualifying
    example (chart_real_outlier, chart_decay_curve) and none exists in
    the tracked data right now. Raised instead of rendering a fabricated
    substitute or crashing on a None/out-of-range lookup — every visual
    and narration line in this pipeline is grounded in real numbers, so
    if the data doesn't currently support a beat, the render fails
    loudly rather than silently faking it."""


def _pillarbox(png_bytes: bytes) -> Image.Image:
    """Centers a square 1080x1080 card (growth_chart_frames/
    decay_chart_frames, both built for Shorts) into the 1920x1080
    landscape canvas with void bars left/right — the horizontal analog
    of app/shorts.py's _letterbox, which centers the same square card
    into a taller vertical canvas instead."""
    card = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    canvas = Image.new("RGB", (LONG_W, LONG_H), _VOID)
    x = (LONG_W - card.width) // 2
    canvas.paste(card, (x, 0))
    return canvas


def _native(png_bytes: bytes) -> Image.Image:
    """diagrams.py renderers already produce native 1920x1080 — no
    pillarboxing needed, just decode."""
    return Image.open(io.BytesIO(png_bytes)).convert("RGB")


async def _fetch_data_context(db: AsyncSession) -> dict:
    """Real data for the two live-data visual types, fetched once up
    front rather than per-section — both are real DB queries, no reason
    to repeat them if a script references the same example twice."""
    outlier_examples = await qualifying_outlier_examples(db)
    decay_example = await decaying_generalist_example(db)
    return {"outlier_examples": outlier_examples, "decay_example": decay_example}


def _render_visual(visual: dict, ctx: dict) -> list[bytes]:
    """Returns a list of frame PNGs for one section — one frame for a
    static visual, many for an animated chart. Raises KeyError/IndexError
    naturally if a script references live data that doesn't exist (e.g.
    index 2 when only 2 outlier examples were found) — callers should
    author scripts against what _fetch_data_context actually returns,
    same discipline as any other real-data-driven content in this app."""
    kind = visual["type"]
    if kind == "quote_card":
        return [render_quote_card(visual["text"], visual.get("eyebrow"))]
    if kind == "diagram_three_tier":
        return [render_three_tier_diagram(visual["tiers"])]
    if kind == "diagram_comparison":
        return [
            render_comparison_diagram(
                visual["left_label"], visual["left_desc"],
                visual["right_label"], visual["right_desc"],
            )
        ]
    if kind == "dashboard_summary":
        return [render_dashboard_summary(visual.get("stats", {}))]
    if kind == "chart_real_outlier":
        examples = ctx["outlier_examples"]
        if visual["index"] >= len(examples):
            raise LongformDataUnavailable(
                f"chart_real_outlier index {visual['index']} requested but only "
                f"{len(examples)} real qualifying outlier example(s) exist right now"
            )
        example = examples[visual["index"]]
        # "Anonymized" per the script's own framing — channel/title
        # replaced with generic text, real numbers (view count, ratio,
        # niche) kept, since the numbers are the point.
        item = {
            "niche": example["niche"],
            "title": f"A creator in {_niche_title(example['niche'])}",
            "channel": f"{example['subscriber_count']:,} subscribers",
            "video_id": example["video_id"],
            "score": example["score"],
        }
        snapshots = _fake_snapshots_for_chart(example)
        return growth_chart_frames(snapshots, item, n_frames=CHART_N_FRAMES)
    if kind == "chart_decay_curve":
        example = ctx["decay_example"]
        if example is None:
            raise LongformDataUnavailable(
                "chart_decay_curve requested but no real channel currently shows "
                "a rising-subs/falling-views pattern in tracked data"
            )
        label = f"SECTOR // {example['niche'].upper()}"
        return decay_chart_frames(example["trend"], label, n_frames=CHART_N_FRAMES)
    raise ValueError(f"unknown visual type: {kind!r}")


def _fake_snapshots_for_chart(example: dict):
    """growth_chart_frames wants real StatSnapshot rows (it only reads
    .view_count) to animate a video's own history; qualifying_outlier_
    examples only returns the current view count, not the full history,
    since the "proof" here is the ratio to subscriber count, not a
    time series. A short synthetic ramp from a small fraction of the
    current count up to the real, current view_count gives the same
    "still climbing" animation shape without fabricating history data
    that was never actually fetched."""

    class _Snap:
        def __init__(self, view_count: int):
            self.view_count = view_count

    final = example["view_count"]
    steps = [final * f for f in (0.05, 0.15, 0.35, 0.65, 1.0)]
    return [_Snap(round(v)) for v in steps]


async def render_longform_video(db: AsyncSession, script: dict) -> bytes:
    """script: {"sections": [{"narration": str, "visual": dict}, ...]}
    — see scripts/longform/*.yaml for real examples. Renders each
    section's visual, synthesizes its narration (a template filled with
    real fetched data for the two live-data visual types), sizes the
    section to the narration length, and assembles via the same ffmpeg
    concat-demuxer approach app/shorts.py already uses."""
    if not narration.is_configured():
        raise LongformNarrationRequired("OPENAI_API_KEY must be set to render long-form video")

    ctx = await _fetch_data_context(db)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        video_lines: list[str] = []
        audio_lines: list[str] = []
        frame_idx = 0

        for i, section in enumerate(script["sections"]):
            visual = section["visual"]
            frames = _render_visual(visual, ctx)
            is_chart = visual["type"] in ("chart_real_outlier", "chart_decay_curve")
            decode = _pillarbox if is_chart else _native

            text = section["narration"]
            if visual["type"] == "chart_real_outlier":
                text = text.format(**ctx["outlier_examples"][visual["index"]])
            elif visual["type"] == "chart_decay_curve" and ctx["decay_example"]:
                text = text.format(**ctx["decay_example"])

            narr_bytes = await narration.synthesize(text)
            narr_path = tmp_path / f"narr_{i:03d}.mp3"
            narr_path.write_bytes(narr_bytes)
            narr_dur = await probe_duration(narr_path, error_cls=LongformAssemblyError)
            section_dur = max(MIN_SECTION_DURATION, narr_dur + SECTION_PADDING)
            silence_dur = section_dur - narr_dur

            sil_path = tmp_path / f"sil_{i:03d}.mp3"
            await run_ffmpeg(
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
                "-t", f"{silence_dur:.3f}", "-q:a", "9", str(sil_path),
                cwd=tmp_path, error_cls=LongformAssemblyError,
            )
            audio_lines += [f"file '{narr_path.name}'", f"file '{sil_path.name}'"]

            frame_paths = []
            for png_bytes in frames:
                frame = decode(png_bytes)
                frame_path = tmp_path / f"frame_{frame_idx:03d}.png"
                frame.save(frame_path)
                frame_idx += 1
                frame_paths.append(frame_path)

            if len(frame_paths) == 1:
                video_lines += [f"file '{frame_paths[0].name}'", f"duration {section_dur:.3f}"]
            else:
                ramp_total = min(CHART_RAMP_SECONDS, section_dur * 0.6)
                per_frame = ramp_total / (len(frame_paths) - 1)
                hold_dur = section_dur - ramp_total
                for fp in frame_paths[:-1]:
                    video_lines += [f"file '{fp.name}'", f"duration {per_frame:.3f}"]
                video_lines += [f"file '{frame_paths[-1].name}'", f"duration {hold_dur:.3f}"]

        video_list_path = tmp_path / "frames.txt"
        video_list_path.write_text(concat_list(video_lines))
        silent_path = tmp_path / "silent.mp4"
        await run_ffmpeg(
            "-f", "concat", "-safe", "0", "-i", video_list_path.name,
            "-vf", f"fps=30,format=yuv420p,scale={LONG_W}:{LONG_H}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            silent_path.name,
            cwd=tmp_path, error_cls=LongformAssemblyError,
        )

        audio_list_path = tmp_path / "audio.txt"
        audio_list_path.write_text(concat_list(audio_lines))
        voice_path = tmp_path / "narration.m4a"
        await run_ffmpeg(
            "-f", "concat", "-safe", "0", "-i", audio_list_path.name,
            "-c:a", "aac", voice_path.name,
            cwd=tmp_path, error_cls=LongformAssemblyError,
        )

        final_path = tmp_path / "longform.mp4"
        await run_ffmpeg(
            "-i", silent_path.name, "-i", voice_path.name,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-shortest",
            final_path.name,
            cwd=tmp_path, error_cls=LongformAssemblyError,
        )
        return final_path.read_bytes()
