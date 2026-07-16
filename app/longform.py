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

import html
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


# Field requirements per visual type — the single source of truth for
# both _render_visual's dispatch and validate_script's pre-flight check,
# so a bad edit through the /admin/longform editor is caught immediately
# (400 with a clear message) instead of an hour into a real render.
_VISUAL_REQUIRED_FIELDS = {
    "quote_card": ["text"],
    "diagram_three_tier": ["tiers"],
    "diagram_comparison": ["left_label", "left_desc", "right_label", "right_desc"],
    "dashboard_summary": [],
    "chart_real_outlier": ["index"],
    "chart_decay_curve": [],
}

# Placeholders available in narration text, per visual type — matches
# the real dict keys qualifying_outlier_examples/decaying_generalist_
# example return (see app/social.py). Only these two visual types get
# their narration through str.format(); any other type's narration is
# spoken verbatim, so a stray "{" there is almost always a typo, not an
# intentional placeholder.
_OUTLIER_PLACEHOLDER_KEYS = {
    "video_id", "title", "channel_id", "channel", "niche", "subscriber_count",
    "view_count", "score",
}
_DECAY_PLACEHOLDER_KEYS = {
    "channel_id", "niche", "subscriber_count", "sub_growth", "avg_views_recent",
    "avg_views_prior", "decline_pct", "trend",
}


def validate_script(script: dict) -> None:
    """Raises ValueError with a specific, section-numbered message on the
    first problem found — used both by the /admin/longform script editor
    (so a bad save is rejected immediately) and defensively before any
    render. Doesn't hit the database or make any real check that data
    exists (that's LongformDataUnavailable's job, at render time) — this
    only checks the script is internally well-formed."""
    if not isinstance(script, dict):
        raise ValueError("script must be a YAML mapping (title/description/sections)")
    sections = script.get("sections")
    if not isinstance(sections, list) or not sections:
        raise ValueError("script must have a non-empty 'sections' list")

    for i, section in enumerate(sections):
        where = f"section {i + 1}"
        if not isinstance(section, dict):
            raise ValueError(f"{where}: must be a mapping with narration/visual")
        narration_text = section.get("narration")
        if not isinstance(narration_text, str) or not narration_text.strip():
            raise ValueError(f"{where}: 'narration' must be non-empty text")
        visual = section.get("visual")
        if not isinstance(visual, dict) or "type" not in visual:
            raise ValueError(f"{where}: 'visual' must be a mapping with a 'type'")
        kind = visual["type"]
        if kind not in _VISUAL_REQUIRED_FIELDS:
            known = ", ".join(sorted(_VISUAL_REQUIRED_FIELDS))
            raise ValueError(f"{where}: unknown visual type {kind!r} — known types: {known}")
        for field in _VISUAL_REQUIRED_FIELDS[kind]:
            if field not in visual:
                raise ValueError(f"{where}: visual type {kind!r} requires '{field}'")
        if kind == "diagram_three_tier" and len(visual.get("tiers") or []) != 3:
            raise ValueError(f"{where}: diagram_three_tier needs exactly 3 'tiers'")
        if kind == "chart_real_outlier" and not isinstance(visual.get("index"), int):
            raise ValueError(f"{where}: chart_real_outlier's 'index' must be an integer")

        placeholder_keys = (
            _OUTLIER_PLACEHOLDER_KEYS if kind == "chart_real_outlier"
            else _DECAY_PLACEHOLDER_KEYS if kind == "chart_decay_curve"
            else None
        )
        if placeholder_keys is not None:
            dummy = dict.fromkeys(placeholder_keys, 0)
            try:
                narration_text.format(**dummy)
            except KeyError as e:
                raise ValueError(f"{where}: narration uses unknown placeholder {{{e}}}") from e
        elif "{" in narration_text:
            raise ValueError(
                f"{where}: visual type {kind!r} doesn't fill in {{placeholders}} — "
                "narration will be spoken literally, including the braces"
            )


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
    concat-demuxer approach app/shorts.py already uses.

    A section whose visual needs a real qualifying example that doesn't
    currently exist (LongformDataUnavailable) is skipped entirely rather
    than failing the whole render — e.g. chart_decay_curve needs 60 days
    of channel_snapshots history that may not have accumulated yet. The
    rest of the video still renders; only raises if every section ends
    up skipped, since a video with nothing in it is a real failure."""
    if not narration.is_configured():
        raise LongformNarrationRequired("OPENAI_API_KEY must be set to render long-form video")
    validate_script(script)

    ctx = await _fetch_data_context(db)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        video_lines: list[str] = []
        audio_lines: list[str] = []
        frame_idx = 0
        rendered_sections = 0

        for i, section in enumerate(script["sections"]):
            visual = section["visual"]
            try:
                frames = _render_visual(visual, ctx)
            except LongformDataUnavailable:
                continue
            rendered_sections += 1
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

        if rendered_sections == 0:
            raise LongformDataUnavailable(
                "no section could be rendered — every visual needed real data "
                "that isn't currently available"
            )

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


def render_longform_page(script: dict) -> str:
    """Admin-only utility page — same manual "load preview, actually watch
    it, then post" shape as app/social.py's render_social_caption_page,
    for a video that's a much bigger commitment than a Short."""
    title = html.escape(script.get("title", "Untitled"))
    description = html.escape(script.get("description", "").strip())
    n_sections = len(script.get("sections", []))
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Long-form video generator | Outlier Intelligence Engine admin</title>
<style>
  :root {{
    --void: #05070d; --panel: #0e1424; --text: #e8ecf7; --text-dim: #8792ab;
    --border: rgba(140,160,220,0.14); --border-strong: rgba(140,160,220,0.28);
    --cyan: #4ee1ff; --cyan-dim: rgba(78,225,255,0.35);
    --mono: ui-monospace, "SFMono-Regular", "Cascadia Code", "Roboto Mono", Consolas, monospace;
  }}
  * {{ box-sizing: border-box; }}
  [hidden] {{ display: none !important; }}
  body {{ margin: 0; background: var(--void); color: var(--text);
    font-family: -apple-system, "Segoe UI", system-ui, sans-serif;
    -webkit-font-smoothing: antialiased; }}
  .wrap {{ max-width: 720px; margin: 0 auto; padding: 32px 20px 60px; }}
  h1 {{ font-size: 15px; font-weight: 800; letter-spacing: .05em; text-transform: uppercase;
    margin: 0 0 4px; }}
  .sub {{ font-size: 13px; color: var(--text-dim); margin-bottom: 4px; }}
  .note {{ font-size: 13px; color: var(--text-dim); line-height: 1.6; margin: 18px 0; }}
  .script-card {{ background: var(--panel); border: 1px solid var(--border-strong);
    border-radius: 10px; padding: 16px 18px; margin-top: 18px; }}
  .script-card h2 {{ font-size: 15px; margin: 0 0 6px; }}
  .script-card .desc {{ font-size: 13.5px; color: var(--text-dim); line-height: 1.6; }}
  .script-card .meta {{ font-size: 12px; color: var(--text-dim); font-family: var(--mono);
    margin-top: 10px; }}
  #script-override-badge {{ color: var(--cyan); }}
  .editor-row {{ margin-top: 24px; padding-top: 20px; border-top: 1px solid var(--border); }}
  #script-editor {{ width: 100%; box-sizing: border-box; min-height: 320px;
    font: 12.5px/1.6 var(--mono); color: var(--text); background: var(--panel);
    padding: 14px; border-radius: 10px; border: 1px solid var(--border-strong);
    resize: vertical; margin-top: 10px; }}
  .reset-btn {{ background: transparent; border: 1px solid var(--border-strong);
    color: var(--text); }}
  .reset-btn:hover {{ filter: brightness(1.3); }}
  button, .dl-btn {{ display: inline-block; margin-top: 10px; background: var(--cyan);
    color: #02131a; border: none; font-weight: 700; font-size: 13px; padding: 10px 18px;
    border-radius: 7px; cursor: pointer; text-decoration: none; }}
  button:hover, .dl-btn:hover {{ filter: brightness(1.08); }}
  .post-row {{ margin-top: 12px; }}
  .post-row:first-of-type {{ margin-top: 24px; padding-top: 20px;
    border-top: 1px solid var(--border); }}
  .post-btn {{ background: transparent; border: 1px solid #ff6473; color: #ff6473; }}
  .post-btn:hover {{ background: #ff6473; color: var(--void); filter: none; }}
  .post-status {{ margin-left: 10px; font-size: 13px; }}
  .post-status.ok {{ color: #39ff88; }}
  .post-status.bad {{ color: #ff6473; }}
  #video-preview-wrap {{ margin-top: 12px; display: flex; flex-direction: column;
    align-items: flex-start; gap: 10px; }}
  #video-preview {{ width: 360px; border-radius: 10px; border: 1px solid var(--border-strong);
    background: var(--void); }}
  a {{ color: var(--cyan); }}
</style>
</head>
<body>
  <div class="wrap">
    <h1>Long-form video generator</h1>
    <div class="sub">Script-driven, real TTS narration + real tracked-data charts.
      A much bigger commitment than a Short — always watch the preview first.</div>
    <p class="note">No scheduler, no automated posting. Rendering takes a few
      minutes (one TTS call + chart render per section, then an ffmpeg encode).
      A section whose chart needs real data that isn't available yet (e.g. not
      enough channel-history to show a declining trend) is silently skipped
      rather than faked — the rest of the video still renders.</p>

    <div class="script-card">
      <h2>{title}</h2>
      <div class="desc">{description}</div>
      <div class="meta">{n_sections} sections<span id="script-override-badge"></span></div>
    </div>

    <div class="editor-row">
      <div class="sub">Script (YAML) — edit and save to change the video, no redeploy needed.
        Saved edits persist in the database (survive redeploys); resetting reverts to the
        file baked into the deploy.</div>
      <textarea id="script-editor" spellcheck="false"></textarea>
      <div>
        <button id="save-script-btn" type="button" onclick="saveScript()">Save script</button>
        <button id="reset-script-btn" class="reset-btn" type="button" onclick="resetScript()">
          Reset to default</button>
        <span id="script-status" class="post-status"></span>
      </div>
    </div>

    <div class="post-row">
      <button id="preview-video-btn" type="button" onclick="loadVideoPreview()">
        Load video preview</button>
      <span id="preview-video-status" class="post-status"></span>
      <div id="video-preview-wrap" hidden>
        <video id="video-preview" controls playsinline></video>
        <a id="video-download" class="dl-btn" download="longform-preview.mp4">
          Download video</a>
      </div>
    </div>

    <div class="post-row">
      <button id="post-btn" class="post-btn" type="button" onclick="postToYouTube()">
        Post to YouTube</button>
      <span id="post-status" class="post-status"></span>
    </div>
  </div>
<script>
async function loadScript() {{
  const status = document.getElementById("script-status");
  try {{
    const r = await fetch("/admin/longform/script");
    const body = await r.json();
    if (!r.ok) throw new Error(body.detail || ("HTTP " + r.status));
    document.getElementById("script-editor").value = body.yaml;
    document.getElementById("script-override-badge").textContent =
      body.is_default ? "" : " · edited";
  }} catch (e) {{
    status.textContent = "Failed to load script: " + e.message;
    status.className = "post-status bad";
  }}
}}
loadScript();

async function saveScript() {{
  const btn = document.getElementById("save-script-btn");
  const status = document.getElementById("script-status");
  const original = btn.textContent;
  btn.disabled = true; btn.textContent = "Saving…";
  status.textContent = ""; status.className = "post-status";
  try {{
    const yamlText = document.getElementById("script-editor").value;
    const r = await fetch("/admin/longform/script", {{
      method: "PUT",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{ yaml: yamlText }}),
    }});
    const body = await r.json();
    if (!r.ok) throw new Error(body.detail || ("HTTP " + r.status));
    status.textContent = "Saved — reload the video preview to hear/see the change.";
    status.className = "post-status ok";
    document.getElementById("script-override-badge").textContent = " · edited";
  }} catch (e) {{
    status.textContent = "Not saved: " + e.message;
    status.className = "post-status bad";
  }} finally {{
    btn.disabled = false; btn.textContent = original;
  }}
}}

async function resetScript() {{
  if (!confirm("Discard the saved edit and revert to the original script file?")) return;
  const status = document.getElementById("script-status");
  status.textContent = ""; status.className = "post-status";
  try {{
    const r = await fetch("/admin/longform/script/reset", {{ method: "POST" }});
    const body = await r.json();
    if (!r.ok) throw new Error(body.detail || ("HTTP " + r.status));
    document.getElementById("script-editor").value = body.yaml;
    document.getElementById("script-override-badge").textContent = "";
    status.textContent = "Reverted to default.";
    status.className = "post-status ok";
  }} catch (e) {{
    status.textContent = "Failed: " + e.message;
    status.className = "post-status bad";
  }}
}}

async function loadVideoPreview() {{
  const btn = document.getElementById("preview-video-btn");
  const status = document.getElementById("preview-video-status");
  const wrap = document.getElementById("video-preview-wrap");
  const original = btn.textContent;
  btn.disabled = true; btn.textContent = "Rendering… (a few minutes)";
  status.textContent = ""; status.className = "post-status";
  try {{
    const r = await fetch("/admin/longform/preview.mp4");
    if (!r.ok) {{
      const body = await r.json().catch(() => ({{}}));
      throw new Error(body.detail || ("HTTP " + r.status));
    }}
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    document.getElementById("video-preview").src = url;
    document.getElementById("video-download").href = url;
    wrap.hidden = false;
  }} catch (e) {{
    status.textContent = "Failed: " + e.message;
    status.className = "post-status bad";
  }} finally {{
    btn.disabled = false; btn.textContent = original;
  }}
}}

async function postToYouTube() {{
  const msg = "Render and upload this full long-form video to YouTube right now? "
    + "This takes several minutes and can't be undone. Always watch the preview "
    + "first — this does not show you the video before uploading it.";
  if (!confirm(msg)) return;
  const btn = document.getElementById("post-btn");
  const status = document.getElementById("post-status");
  const original = btn.textContent;
  btn.disabled = true; btn.textContent = "Posting… (several minutes)";
  status.textContent = ""; status.className = "post-status";
  try {{
    const r = await fetch("/admin/longform/post", {{ method: "POST" }});
    const body = await r.json();
    if (!r.ok) throw new Error(body.detail || ("HTTP " + r.status));
    status.textContent = "Uploaded (private) — " + body.url;
    status.className = "post-status ok";
  }} catch (e) {{
    status.textContent = "Failed: " + e.message;
    status.className = "post-status bad";
  }} finally {{
    btn.disabled = false; btn.textContent = original;
  }}
}}
</script>
</body>
</html>"""
