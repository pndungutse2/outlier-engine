"""Landscape (1920x1080) visual renderers for the long-form video
pipeline (app/longform.py) — the analytical-narrative counterpart to
app/social.py's square 1080x1080 Shorts/Instagram cards. Reuses
app/social.py's color palette, font conventions, and corner-bracket
framing so long-form videos read as the same brand, just at a wider
canvas that a script's diagrams/quotes actually need room for.

Deliberately a small, fixed set of diagram types (not a generic
diagram-description DSL) — matches whatever a hand-written script like
"Fewer Followers Is the New Power Move" actually calls for. Add a new
render_* function here for a new diagram shape a future script needs,
rather than trying to make one function describe everything.
"""

import io

from PIL import Image, ImageDraw

from app.social import _CYAN, _TEXT, _TEXT_DIM, _VIOLET, _VOID, _card_font, _wrap_lines

LONG_W, LONG_H = 1920, 1080


def _new_canvas() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGB", (LONG_W, LONG_H), _VOID)
    return img, ImageDraw.Draw(img, "RGBA")


def _draw_corner_brackets(draw: ImageDraw.ImageDraw, pad: int, bracket: int = 46) -> None:
    """Same restrained two-corner HUD framing as app/social.py's square
    cards, re-derived for the wider canvas's actual corners."""
    draw.line(
        [(pad, pad + bracket), (pad, pad), (pad + bracket, pad)], fill=(*_CYAN, 130), width=5
    )
    draw.line(
        [(LONG_W - pad - bracket, LONG_H - pad), (LONG_W - pad, LONG_H - pad),
         (LONG_W - pad, LONG_H - pad - bracket)],
        fill=(*_CYAN, 130), width=5,
    )


def _draw_footer(draw: ImageDraw.ImageDraw, pad: int, text: str) -> None:
    footer_font = _card_font("LiberationMono-Regular.ttf", 22)
    draw.text((pad, LONG_H - pad - 18), text, font=footer_font, fill=(*_TEXT_DIM, 255))


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_quote_card(text: str, eyebrow: str | None = None) -> bytes:
    """A single pull-quote/headline, centered — the "one big idea" beat
    a script drops between data sections."""
    img, draw = _new_canvas()
    pad = 120
    _draw_corner_brackets(draw, pad)

    quote_font = _card_font("LiberationSans-Bold.ttf", 58)
    lines = _wrap_lines(draw, text, quote_font, LONG_W - pad * 2, max_lines=5)
    line_h = 74
    block_h = len(lines) * line_h
    y = (LONG_H - block_h) // 2

    if eyebrow:
        eyebrow_font = _card_font("LiberationMono-Bold.ttf", 26)
        draw.text((pad, y - 70), eyebrow.upper(), font=eyebrow_font, fill=(*_VIOLET, 255))

    for line in lines:
        draw.text((pad, y), line, font=quote_font, fill=(*_TEXT, 255))
        y += line_h

    _draw_footer(draw, pad, "oie.onavani.com — tracked live, updated continuously")
    return _png_bytes(img)


def render_three_tier_diagram(tiers: list[dict]) -> bytes:
    """tiers: exactly 3 dicts, top to bottom — {"label", "sublabel",
    "highlight": bool}. The highlighted tier (the one the data actually
    favors) gets the cyan accent band; the other two stay dim — visual
    hierarchy doing the same job the script's "gold arrow" did, in this
    site's actual palette."""
    img, draw = _new_canvas()
    pad = 100
    _draw_corner_brackets(draw, pad)

    label_font = _card_font("LiberationMono-Bold.ttf", 40)
    sub_font = _card_font("LiberationSans-Regular.ttf", 30)

    band_h = 240
    gap = 30
    top = (LONG_H - (band_h * 3 + gap * 2)) // 2
    band_w = LONG_W - pad * 2

    for i, tier in enumerate(tiers[:3]):
        y = top + i * (band_h + gap)
        accent = _CYAN if tier.get("highlight") else _TEXT_DIM
        border_a = 220 if tier.get("highlight") else 90
        draw.rectangle(
            [pad, y, pad + band_w, y + band_h], outline=(*accent, border_a), width=3
        )
        draw.text((pad + 40, y + 40), tier["label"].upper(), font=label_font, fill=(*accent, 255))
        draw.text(
            (pad + 40, y + 40 + 56), tier.get("sublabel", ""), font=sub_font, fill=(*_TEXT, 220)
        )

    _draw_footer(draw, pad, "oie.onavani.com — tracked live, updated continuously")
    return _png_bytes(img)


def render_comparison_diagram(
    left_label: str, left_desc: str, right_label: str, right_desc: str
) -> bytes:
    """Two side-by-side labeled boxes with a connecting arrow — "old way
    vs. new way," or any other before/after pairing a script needs. The
    right box (the "now" side) gets the cyan accent."""
    img, draw = _new_canvas()
    pad = 100
    _draw_corner_brackets(draw, pad)

    label_font = _card_font("LiberationMono-Bold.ttf", 32)
    desc_font = _card_font("LiberationSans-Regular.ttf", 28)

    box_w = (LONG_W - pad * 2 - 160) // 2
    box_h = 420
    y = (LONG_H - box_h) // 2
    left_x = pad
    right_x = pad + box_w + 160

    for x, label, desc, accent, alpha in [
        (left_x, left_label, left_desc, _TEXT_DIM, 90),
        (right_x, right_label, right_desc, _CYAN, 220),
    ]:
        draw.rectangle([x, y, x + box_w, y + box_h], outline=(*accent, alpha), width=3)
        draw.text((x + 36, y + 36), label.upper(), font=label_font, fill=(*accent, 255))
        desc_lines = _wrap_lines(draw, desc, desc_font, box_w - 72, max_lines=4)
        dy = y + 36 + 56
        for line in desc_lines:
            draw.text((x + 36, dy), line, font=desc_font, fill=(*_TEXT, 220))
            dy += 38

    arrow_y = y + box_h // 2
    arrow_x1 = left_x + box_w + 20
    arrow_x2 = right_x - 20
    draw.line([(arrow_x1, arrow_y), (arrow_x2, arrow_y)], fill=(*_CYAN, 200), width=4)
    draw.polygon(
        [(arrow_x2, arrow_y - 14), (arrow_x2 + 22, arrow_y), (arrow_x2, arrow_y + 14)],
        fill=(*_CYAN, 200),
    )

    _draw_footer(draw, pad, "oie.onavani.com — tracked live, updated continuously")
    return _png_bytes(img)


def render_dashboard_summary(stats: dict) -> bytes:
    """Real live counts (niches/channels/videos tracked) as a data card
    — the honest stand-in for a literal screen recording, which this
    pipeline has no way to produce (no browser automation available).
    Not decoration: every number here is a real, current count."""
    img, draw = _new_canvas()
    pad = 100
    _draw_corner_brackets(draw, pad)

    eyebrow_font = _card_font("LiberationMono-Bold.ttf", 28)
    count_font = _card_font("LiberationMono-Bold.ttf", 110)
    label_font = _card_font("LiberationMono-Regular.ttf", 26)

    draw.text(
        (pad, pad + 20), "OUTLIER INTELLIGENCE ENGINE — LIVE", font=eyebrow_font,
        fill=(*_VIOLET, 255),
    )

    entries = [
        (stats.get("niches", 0), "NICHES TRACKED"),
        (stats.get("channels", 0), "CHANNELS TRACKED"),
        (stats.get("videos", 0), "VIDEOS SCORED"),
    ]
    col_w = (LONG_W - pad * 2) // 3
    y = pad + 160
    for i, (count, label) in enumerate(entries):
        x = pad + i * col_w
        count_text = f"{count:,}"
        for dx, dy, a in [(-3, 0, 20), (3, 0, 20), (0, -3, 20), (0, 3, 20)]:
            draw.text((x + dx, y + dy), count_text, font=count_font, fill=(*_CYAN, a))
        draw.text((x, y), count_text, font=count_font, fill=(*_CYAN, 255))
        draw.text((x, y + 140), label, font=label_font, fill=(*_TEXT_DIM, 255))

    _draw_footer(draw, pad, "oie.onavani.com — tracked live, updated continuously")
    return _png_bytes(img)
