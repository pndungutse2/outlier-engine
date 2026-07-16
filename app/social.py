"""Instagram-caption generator for manual social posting — the promotional
half of app/digest.py's /state pages. Pulls the single top current outlier
per tracked niche and formats it as one ready-to-paste caption. Operator
copies it from an admin page; nothing here auto-posts or schedules
anything — this is raw material, generated on demand, not automation.
"""

import html
import io
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.digest import MIN_VIEWS_TO_FEATURE, _niche_title
from app.models import Channel, ChannelSnapshot, OutlierScore, StatSnapshot, Video

LANDING_URL = "oie.onavani.com"

# Instagram only meaningfully rewards a handful of hashtags — past ~5, more
# tags reads as stuffing rather than reach, and the fixed four-tag block this
# used to append (on top of one tag per niche) could blow well past that on
# any day with several niches breaking out. Two broad, moderately-searched
# creator/YouTube tags (not mega-saturated ones like #youtube, which bury a
# post in seconds) plus room for the niches that actually mattered today —
# the top-scoring niches, not every tracked niche indiscriminately.
MAX_HASHTAGS = 5
BROAD_TAGS = ["#youtubegrowth", "#creatoreconomy"]

# Instagram turns ANY "#" immediately followed by a letter/number into a
# real, clickable hashtag — a video title like "New Drop #3" or a channel
# name with a stray "#" would silently add tags outside the curated set
# above, eating into the 5-tag budget without anyone noticing.
_STRAY_HASH_RE = re.compile(r"#(?=\w)")


async def top_outlier_per_niche(db: AsyncSession, method: str = "velocity_v1") -> list[dict]:
    """The single highest-scoring current outlier in each tracked niche
    that also clears MIN_VIEWS_TO_FEATURE — "who's winning right now,"
    not a full top-N, and not just whichever video has the most inflated
    ratio against its own (possibly near-zero) baseline. Built on the
    same latest-score-per-video subquery every other dashboard read
    uses, then window-ranked by niche to keep only the #1 row among
    videos that clear the view floor — so a niche whose raw top scorer
    fails the floor still gets its next-best real contender, not
    nothing. A niche with no outlier clearing the floor just doesn't
    appear — nothing real to report is nothing to post."""
    latest = (
        select(OutlierScore)
        .where(OutlierScore.method == method)
        .distinct(OutlierScore.video_id)
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest)
    latest_snap = (
        select(StatSnapshot.video_id, StatSnapshot.view_count)
        .distinct(StatSnapshot.video_id)
        .order_by(StatSnapshot.video_id, StatSnapshot.captured_at.desc())
        .subquery()
    )
    ranked = (
        select(
            Channel.niche.label("niche"),
            Video.id.label("video_id"),
            Video.title.label("title"),
            Channel.title.label("channel"),
            score.score.label("score"),
            func.row_number()
            .over(partition_by=Channel.niche, order_by=score.score.desc())
            .label("rn"),
        )
        .join(score, score.video_id == Video.id)
        .join(Channel, Channel.id == Video.channel_id)
        .join(latest_snap, latest_snap.c.video_id == Video.id)
        .where(score.is_outlier.is_(True), latest_snap.c.view_count >= MIN_VIEWS_TO_FEATURE)
        .subquery()
    )
    stmt = select(ranked).where(ranked.c.rn == 1).order_by(ranked.c.score.desc())
    rows = (await db.execute(stmt)).all()
    return [
        {
            "niche": r.niche,
            "video_id": r.video_id,
            "title": r.title,
            "channel": r.channel,
            "url": f"https://youtube.com/watch?v={r.video_id}",
            "score": round(r.score, 1),
        }
        for r in rows
    ]


def _hashtag(niche: str) -> str:
    return "#" + niche.replace("-", "")


def _sanitize(text: str) -> str:
    """Strip stray '#'s from freeform text (titles, channel names) before
    it goes into a caption, so nothing outside the deliberately-chosen
    hashtag block turns into an accidental tag. Deletes the character
    rather than escaping it — "Drop #3" reads fine as "Drop 3" in prose,
    an escaped "#" would just look broken."""
    return _STRAY_HASH_RE.sub("", text)


def _select_hashtags(items: list[dict]) -> list[str]:
    """Exactly MAX_HASHTAGS or fewer: the fixed broad-reach pair, then
    niche tags for whichever niches actually had the biggest stories today
    (items is already score-ranked), not one tag per tracked niche
    regardless of relevance — cramming in every niche dilutes reach for
    all of them instead of concentrating it."""
    niche_tags = []
    seen = set()
    for item in items:
        tag = _hashtag(item["niche"])
        if tag not in seen:
            seen.add(tag)
            niche_tags.append(tag)
    remaining = max(MAX_HASHTAGS - len(BROAD_TAGS), 0)
    return BROAD_TAGS + niche_tags[:remaining]


def build_social_caption(items: list[dict]) -> str:
    """Deterministic, template-built caption text — no LLM call, since this
    only ever runs when an operator opens the admin page to grab a post,
    never on a public or bot-reachable path."""
    if not items:
        return "Nothing breaking out across tracked niches right now — check back later."
    date_str = datetime.now(UTC).strftime("%B %-d")
    lines = [f"\U0001f4c8 Who's breaking out right now — {date_str}", ""]
    for item in items:
        title = _sanitize(item["title"])
        channel = _sanitize(item["channel"])
        lines.append(
            f'\U0001f3c6 {_niche_title(item["niche"])}: "{title}" — '
            f"{channel}, {item['score']:.0f}x their normal pace"
        )
    lines.append("")
    lines.append(
        "Tracked live, updated continuously — see what's breaking out before "
        f"everyone else does. Link in bio ({LANDING_URL})."
    )
    lines.append("")
    lines.append(" ".join(_select_hashtags(items)))
    return "\n".join(lines)


# ---------- share-card image ----------
# A caption alone isn't an Instagram post — IG requires attached media. This
# renders the single biggest story (items[0]; top_outlier_per_niche already
# sorts by score) as a 1080x1080 PNG, styled to match the site's dark
# mission-control identity, so posting is "download image, paste caption"
# instead of manually screenshotting the dashboard each time.
#
# Pillow direct-to-PNG, not a headless-browser screenshot — the card is a
# handful of text blocks and lines, well within ImageDraw, and doesn't need
# a full Chromium dependency in production the way a real page render would.
_FONT_DIR = "/usr/share/fonts/truetype/liberation"
_CARD_SIZE = 1080
_VOID = (5, 7, 13)
_CYAN = (78, 225, 255)
_VIOLET = (159, 145, 255)
_TEXT = (232, 236, 247)
_TEXT_DIM = (135, 146, 171)

# Emoji/pictographs — common in real YouTube titles — render as tofu boxes
# with Liberation's glyph set (no bundled emoji font), which looks broken
# in a static image. The full, un-stripped title still appears in the text
# caption; this only simplifies the rasterized version.
_EMOJI_RE = re.compile(
    "["
    "\U0001f300-\U0001faff"
    "\U00002600-\U000027bf"
    "\U0001f1e6-\U0001f1ff"
    "\U0000fe0f"  # variation selector-16 (forces emoji presentation)
    "]+",
    flags=re.UNICODE,
)


def _card_font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(f"{_FONT_DIR}/{name}", size)


def _new_card() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("RGB", (_CARD_SIZE, _CARD_SIZE), _VOID)
    return img, ImageDraw.Draw(img, "RGBA")


def _draw_corner_brackets(draw: ImageDraw.ImageDraw, pad: int, bracket: int = 46) -> None:
    """Top-left and bottom-right only — the same restrained two-corner HUD
    framing used on every panel across the site, not four (busy at this
    scale) and not zero (loses the "this is a tracked signal" framing)."""
    draw.line(
        [(pad, pad + bracket), (pad, pad), (pad + bracket, pad)], fill=(*_CYAN, 130), width=5
    )
    draw.line(
        [(_CARD_SIZE - pad - bracket, _CARD_SIZE - pad), (_CARD_SIZE - pad, _CARD_SIZE - pad),
         (_CARD_SIZE - pad, _CARD_SIZE - pad - bracket)],
        fill=(*_CYAN, 130), width=5,
    )


def _draw_footer(draw: ImageDraw.ImageDraw, pad: int, text: str | None = None) -> None:
    footer_font = _card_font("LiberationMono-Regular.ttf", 24)
    draw.text(
        (pad, _CARD_SIZE - pad - 20),
        text or f"{LANDING_URL} — tracked live, updated continuously",
        font=footer_font, fill=(*_TEXT_DIM, 255),
    )


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _wrap_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
    max_lines: int,
) -> list[str]:
    """Greedy word-wrap using actual glyph measurement (font metrics vary
    enough across weights/sizes that a fixed characters-per-line guess
    would misjudge it). Wraps the full text first, then truncates to
    max_lines with an ellipsis shrunk to fit — simpler and more obviously
    correct than trying to detect truncation mid-wrap."""
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if current and draw.textlength(candidate, font=font) > max_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)

    if len(lines) <= max_lines:
        return lines

    lines = lines[:max_lines]
    last = lines[-1]
    while draw.textlength(last + "…", font=font) > max_width and len(last) > 1:
        last = last[:-1].rstrip()
    lines[-1] = last + "…"
    return lines


def render_share_card(item: dict) -> bytes:
    """1080x1080 PNG for one niche's top story. item is one row from
    top_outlier_per_niche() — {niche, title, channel, score, ...}. One
    slide of the carousel built by render_carousel_slides() below.

    Content block height varies with title length (1-3 wrapped lines), so
    it's positioned in two passes: figure out how tall the whole block is
    first, then center it in the space between the top bracket and the
    footer — anchoring everything to a fixed top offset instead left a
    conspicuous empty gap at the bottom on short titles."""
    img, draw = _new_card()
    pad = 80
    _draw_corner_brackets(draw, pad)

    label_font = _card_font("LiberationMono-Bold.ttf", 26)
    score_font = _card_font("LiberationMono-Bold.ttf", 168)
    sub_font = _card_font("LiberationMono-Bold.ttf", 26)
    title_font = _card_font("LiberationSans-Bold.ttf", 46)
    channel_font = _card_font("LiberationSans-Regular.ttf", 32)

    niche_label = f"SECTOR // {item['niche'].upper()}"
    score = item["score"]
    score_text = f"{score:.0f}×" if score >= 10 else f"{score:.1f}×"
    title = _EMOJI_RE.sub("", _sanitize(item["title"])).strip()
    title_lines = _wrap_lines(draw, title, title_font, _CARD_SIZE - pad * 2, max_lines=3)
    channel = _EMOJI_RE.sub("", _sanitize(item["channel"])).strip()

    label_h, gap_a = 34, 30
    score_h, gap_b = 175, 30
    sub_h, gap_c = 34, 40
    title_line_h, gap_d = 58, 18
    channel_h = 40
    block_height = (
        label_h + gap_a + score_h + gap_b + sub_h + gap_c
        + len(title_lines) * title_line_h + gap_d + channel_h
    )

    top_bound = pad + 46 + 30
    bottom_bound = _CARD_SIZE - pad - 70  # leaves room for the footer line
    y = top_bound + max(0, (bottom_bound - top_bound - block_height) // 2)

    draw.text((pad, y), niche_label, font=label_font, fill=(*_VIOLET, 255))
    y += label_h + gap_a

    # Cheap glow: a few low-alpha offset copies under the sharp text, rather
    # than a true Gaussian blur layer — visually close enough for a bold
    # monospace numeral and much simpler than compositing a blurred layer.
    for dx, dy, a in [(-4, 0, 22), (4, 0, 22), (0, -4, 22), (0, 4, 22)]:
        draw.text((pad + dx, y + dy), score_text, font=score_font, fill=(*_CYAN, a))
    draw.text((pad, y), score_text, font=score_font, fill=(*_CYAN, 255))
    y += score_h + gap_b

    draw.text(
        (pad, y), "FASTER THAN THIS CHANNEL'S NORMAL PACE", font=sub_font, fill=(*_TEXT_DIM, 255)
    )
    y += sub_h + gap_c

    for line in title_lines:
        draw.text((pad, y), line, font=title_font, fill=(*_TEXT, 255))
        y += title_line_h
    y += gap_d

    draw.text((pad, y), channel, font=channel_font, fill=(*_TEXT_DIM, 255))

    _draw_footer(draw, pad)
    return _png_bytes(img)


# Below this snapshot count, a real line has too few points to read as a
# curve rather than noise — app/shorts.py falls back to render_share_card
# instead of calling growth_chart_frames() at all. Tunable once real
# production snapshot density (not this repo's sparse local seed data) is
# visible.
MIN_SNAPSHOTS_FOR_CHART = 4


def growth_chart_frames(
    snapshots: list[StatSnapshot], item: dict, n_frames: int = 22
) -> list[bytes]:
    """Animates a video's own real view-count history as a growing line,
    ending on the same "X× baseline" payoff render_share_card shows
    statically — app/shorts.py's replacement for that static card on the
    Short's hero slide, when there's enough real history to animate (see
    MIN_SNAPSHOTS_FOR_CHART). snapshots is that video's own StatSnapshot
    rows, oldest first; values are normalized to their own min/max, not
    compared across videos, so even a modest real climb reads as a
    full-height line. The score number ticks up in sync with the line so
    the animation reads as one continuous reveal even when the line
    itself only has a few real points to work with."""
    values = [s.view_count for s in snapshots]
    lo, hi = min(values), max(values)
    span = max(hi - lo, 1)  # guards a genuinely flat history — never divide by zero

    niche_label = f"SECTOR // {item['niche'].upper()}"
    title = _EMOJI_RE.sub("", _sanitize(item["title"])).strip()
    channel = _EMOJI_RE.sub("", _sanitize(item["channel"])).strip()
    final_score = item["score"]

    pad = 80
    chart_top, chart_bottom = 180, 560
    chart_left, chart_right = pad, _CARD_SIZE - pad

    label_font = _card_font("LiberationMono-Bold.ttf", 26)
    score_font = _card_font("LiberationMono-Bold.ttf", 120)
    title_font = _card_font("LiberationSans-Bold.ttf", 42)
    channel_font = _card_font("LiberationSans-Regular.ttf", 30)

    title_lines: list[str] | None = None
    frames = []
    for i in range(n_frames):
        t = i / (n_frames - 1) if n_frames > 1 else 1.0
        img, draw = _new_card()
        _draw_corner_brackets(draw, pad)
        draw.text((pad, pad + 20), niche_label, font=label_font, fill=(*_VIOLET, 255))

        n_shown = max(2, round(t * (len(values) - 1)) + 1)
        shown = values[:n_shown]
        xs = [
            chart_left + (chart_right - chart_left) * (j / (len(values) - 1))
            for j in range(n_shown)
        ]
        ys = [chart_bottom - (chart_bottom - chart_top) * ((v - lo) / span) for v in shown]
        points = list(zip(xs, ys, strict=True))

        fill_poly = [(chart_left, chart_bottom), *points, (points[-1][0], chart_bottom)]
        draw.polygon(fill_poly, fill=(*_CYAN, 28))
        draw.line(points, fill=(*_CYAN, 255), width=6, joint="curve")
        lx, ly = points[-1]
        draw.ellipse([lx - 10, ly - 10, lx + 10, ly + 10], fill=(*_CYAN, 255))

        score_now = 1 + t * (final_score - 1)
        score_text = f"{score_now:.0f}×" if score_now >= 10 else f"{score_now:.1f}×"
        score_y = chart_bottom + 30
        for dx, dy, a in [(-3, 0, 20), (3, 0, 20), (0, -3, 20), (0, 3, 20)]:
            draw.text(
                (pad + dx, score_y + dy), score_text, font=score_font, fill=(*_CYAN, a)
            )
        draw.text((pad, score_y), score_text, font=score_font, fill=(*_CYAN, 255))

        if title_lines is None:
            title_lines = _wrap_lines(draw, title, title_font, _CARD_SIZE - pad * 2, max_lines=2)
        y = score_y + 150
        for line in title_lines:
            draw.text((pad, y), line, font=title_font, fill=(*_TEXT, 255))
            y += 50
        draw.text((pad, y + 10), channel, font=channel_font, fill=(*_TEXT_DIM, 255))

        _draw_footer(draw, pad)
        frames.append(_png_bytes(img))
    return frames


# Small, tracked channels genuinely outperforming their own subscriber
# count — the long-form pipeline's (app/longform.py) "proof" beat.
# Bounded to a plausible "small channel" range so this surfaces the
# same *kind* of story the script describes (a small channel
# outperforming its own audience), not an already-large channel that
# happens to also clear the ratio.
MIN_SUBS_FOR_QUALIFYING_EXAMPLE = 100
MAX_SUBS_FOR_QUALIFYING_EXAMPLE = 50_000

# The script's own framing claims "20x, 50x, sometimes 100x" — checked
# against real production data before picking this default, and that
# claim doesn't hold up against what's actually tracked right now: the
# real maximum among small (100-50k sub) channels tops out around 9x,
# not 20x+. A 20x floor would return zero real candidates and leave
# this beat with nothing true to show. 5x is chosen to match what
# genuinely exists in the data today — the rendered chart always shows
# the real ratio found, never a hardcoded "20x," so the narration
# should describe whatever real number this returns, not the script's
# original claim, unless the tracked data changes.
DEFAULT_MIN_RATIO = 5.0


async def qualifying_outlier_examples(
    db: AsyncSession, min_ratio: float = DEFAULT_MIN_RATIO, limit: int = 3
) -> list[dict]:
    """Real videos whose latest view count is at least min_ratio times
    their own (small) channel's subscriber count. Returns the raw video/
    channel/niche data — callers that need to present these
    "anonymized," per the script's own framing, are responsible for
    dropping the channel name/title before rendering; this function
    doesn't scrub anything itself, since some callers may legitimately
    want the real identity (e.g. an admin reviewing candidates)."""
    latest_snap = (
        select(StatSnapshot.video_id, StatSnapshot.view_count)
        .distinct(StatSnapshot.video_id)
        .order_by(StatSnapshot.video_id, StatSnapshot.captured_at.desc())
        .subquery()
    )
    stmt = (
        select(
            Video.id.label("video_id"),
            Video.title.label("title"),
            Channel.id.label("channel_id"),
            Channel.title.label("channel"),
            Channel.niche.label("niche"),
            Channel.subscriber_count.label("subscriber_count"),
            latest_snap.c.view_count.label("view_count"),
        )
        .join(Channel, Channel.id == Video.channel_id)
        .join(latest_snap, latest_snap.c.video_id == Video.id)
        .where(
            Channel.subscriber_count >= MIN_SUBS_FOR_QUALIFYING_EXAMPLE,
            Channel.subscriber_count <= MAX_SUBS_FOR_QUALIFYING_EXAMPLE,
        )
    )
    rows = (await db.execute(stmt)).all()
    candidates = []
    for r in rows:
        ratio = r.view_count / r.subscriber_count
        if ratio >= min_ratio:
            candidates.append(
                {
                    "video_id": r.video_id,
                    "title": r.title,
                    "channel_id": r.channel_id,
                    "channel": r.channel,
                    "niche": r.niche,
                    "subscriber_count": r.subscriber_count,
                    "view_count": r.view_count,
                    "score": round(ratio, 1),  # matches growth_chart_frames's "item" shape
                }
            )
    candidates.sort(key=lambda c: -c["score"])
    return candidates[:limit]


DECAY_RECENT_DAYS = 30
DECAY_PRIOR_DAYS = 30


async def decaying_generalist_example(db: AsyncSession) -> dict | None:
    """A real tracked channel whose subscriber count is rising while its
    average recent-video views are falling — the "mid-tier generalist"
    contrast beat (app/longform.py). None if no currently-tracked
    channel shows this real pattern over the DECAY_RECENT_DAYS/
    DECAY_PRIOR_DAYS windows — callers must handle that gracefully, not
    assume a decay example always exists."""
    now = datetime.now(UTC)
    recent_start = now - timedelta(days=DECAY_RECENT_DAYS)
    prior_start = recent_start - timedelta(days=DECAY_PRIOR_DAYS)

    snap_stmt = (
        select(
            ChannelSnapshot.channel_id,
            ChannelSnapshot.captured_at,
            ChannelSnapshot.subscriber_count,
        )
        .where(
            ChannelSnapshot.captured_at >= prior_start,
            ChannelSnapshot.subscriber_count.is_not(None),
        )
        .order_by(ChannelSnapshot.channel_id, ChannelSnapshot.captured_at)
    )
    subs_by_channel: dict[str, list[tuple[datetime, int]]] = defaultdict(list)
    for channel_id, captured_at, subs in (await db.execute(snap_stmt)).all():
        subs_by_channel[channel_id].append((captured_at, subs))

    latest_snap = (
        select(StatSnapshot.video_id, StatSnapshot.view_count)
        .distinct(StatSnapshot.video_id)
        .order_by(StatSnapshot.video_id, StatSnapshot.captured_at.desc())
        .subquery()
    )
    view_stmt = (
        select(Video.channel_id, Video.published_at, latest_snap.c.view_count)
        .join(latest_snap, latest_snap.c.video_id == Video.id)
        .where(Video.published_at >= prior_start)
    )
    views_by_channel: dict[str, list[tuple[datetime, int]]] = defaultdict(list)
    for channel_id, published_at, view_count in (await db.execute(view_stmt)).all():
        views_by_channel[channel_id].append((published_at, view_count))

    best: dict | None = None
    best_decline = 0.0
    for channel_id, snaps in subs_by_channel.items():
        if len(snaps) < 2:
            continue
        subs_recent = [s for t, s in snaps if t >= recent_start]
        subs_prior = [s for t, s in snaps if t < recent_start]
        if not subs_recent or not subs_prior:
            continue
        sub_growth = subs_recent[-1] - subs_prior[0]
        if sub_growth <= 0:
            continue  # not rising — not the contrast this beat needs

        views = views_by_channel.get(channel_id, [])
        views_recent = [v for t, v in views if t >= recent_start]
        views_prior = [v for t, v in views if t < recent_start]
        if len(views_recent) < 2 or len(views_prior) < 2:
            continue
        avg_recent = sum(views_recent) / len(views_recent)
        avg_prior = sum(views_prior) / len(views_prior)
        if avg_recent >= avg_prior:
            continue  # views aren't actually falling — not this pattern

        decline = (avg_prior - avg_recent) / avg_prior
        if decline > best_decline:
            channel = await db.get(Channel, channel_id)
            best_decline = decline
            best = {
                "channel_id": channel_id,
                "niche": channel.niche if channel else None,
                "subscriber_count": subs_recent[-1],
                "sub_growth": sub_growth,
                "avg_views_recent": round(avg_recent),
                "avg_views_prior": round(avg_prior),
                "decline_pct": round(decline * 100, 1),
                "trend": [round(v) for _, v in sorted(views, key=lambda x: x[0])],
            }
    return best


def decay_chart_frames(trend: list[float], label: str, n_frames: int = 22) -> list[bytes]:
    """Mirrors growth_chart_frames's animation mechanic (line grows/
    reveals in sync with a ticking number) for a declining trend instead
    of a rising one — the "mid-tier generalist" contrast beat. trend is
    a real, already-time-ordered sequence of average views per video;
    values are normalized to their own min/max, same reasoning as
    growth_chart_frames (a real decline should read as a full-height
    drop regardless of the channel's absolute scale)."""
    lo, hi = min(trend), max(trend)
    span = max(hi - lo, 1)

    pad = 80
    chart_top, chart_bottom = 180, 560
    chart_left, chart_right = pad, _CARD_SIZE - pad

    label_font = _card_font("LiberationMono-Bold.ttf", 26)
    value_font = _card_font("LiberationMono-Bold.ttf", 90)
    sub_font = _card_font("LiberationSans-Regular.ttf", 30)

    frames = []
    for i in range(n_frames):
        t = i / (n_frames - 1) if n_frames > 1 else 1.0
        img, draw = _new_card()
        _draw_corner_brackets(draw, pad)
        draw.text((pad, pad + 20), label.upper(), font=label_font, fill=(*_VIOLET, 255))

        n_shown = max(2, round(t * (len(trend) - 1)) + 1)
        shown = trend[:n_shown]
        xs = [
            chart_left + (chart_right - chart_left) * (j / (len(trend) - 1))
            for j in range(n_shown)
        ]
        ys = [chart_bottom - (chart_bottom - chart_top) * ((v - lo) / span) for v in shown]
        points = list(zip(xs, ys, strict=True))

        fill_poly = [(chart_left, chart_bottom), *points, (points[-1][0], chart_bottom)]
        draw.polygon(fill_poly, fill=(*_CYAN, 28))
        draw.line(points, fill=(*_CYAN, 255), width=6, joint="curve")
        lx, ly = points[-1]
        draw.ellipse([lx - 10, ly - 10, lx + 10, ly + 10], fill=(*_CYAN, 255))

        value_now = trend[0] + t * (trend[-1] - trend[0])
        draw.text(
            (pad, chart_bottom + 30), f"{value_now:,.0f}", font=value_font, fill=(*_CYAN, 255)
        )
        draw.text(
            (pad, chart_bottom + 140), "AVG VIEWS PER VIDEO", font=sub_font,
            fill=(*_TEXT_DIM, 255),
        )

        _draw_footer(draw, pad)
        frames.append(_png_bytes(img))
    return frames


def render_overview_card(items: list[dict]) -> bytes:
    """1080x1080 cover slide for the carousel — not a repeat of any single
    niche's card, but an index of what's inside: how many sectors are
    breaking out right now and each one's headline number, so a swiper
    knows what they're about to scroll through."""
    img, draw = _new_card()
    pad = 80
    _draw_corner_brackets(draw, pad)

    eyebrow_font = _card_font("LiberationMono-Bold.ttf", 26)
    count_font = _card_font("LiberationMono-Bold.ttf", 140)
    count_label_font = _card_font("LiberationMono-Bold.ttf", 28)
    row_font = _card_font("LiberationSans-Regular.ttf", 32)
    row_score_font = _card_font("LiberationMono-Bold.ttf", 32)

    n = len(items)
    shown = items[:8]
    overflow = n - len(shown)

    row_h = 54
    block_height = 34 + 30 + 150 + 24 + 34 + 40 + len(shown) * row_h + (28 if overflow else 0)
    top_bound = pad + 46 + 30
    bottom_bound = _CARD_SIZE - pad - 70
    y = top_bound + max(0, (bottom_bound - top_bound - block_height) // 2)

    draw.text((pad, y), "OUTLIER INTELLIGENCE ENGINE", font=eyebrow_font, fill=(*_VIOLET, 255))
    y += 34 + 30

    count_text = str(n)
    for dx, dy, a in [(-3, 0, 20), (3, 0, 20), (0, -3, 20), (0, 3, 20)]:
        draw.text((pad + dx, y + dy), count_text, font=count_font, fill=(*_CYAN, a))
    draw.text((pad, y), count_text, font=count_font, fill=(*_CYAN, 255))
    y += 150 + 24

    sector_word = "SECTOR" if n == 1 else "SECTORS"
    draw.text(
        (pad, y), f"{sector_word} BREAKING OUT RIGHT NOW", font=count_label_font,
        fill=(*_TEXT_DIM, 255),
    )
    y += 34 + 40

    for it in shown:
        label = _niche_title(it["niche"])
        score = it["score"]
        score_text = f"{score:.0f}×" if score >= 10 else f"{score:.1f}×"
        draw.text((pad, y), label, font=row_font, fill=(*_TEXT, 255))
        score_w = draw.textlength(score_text, font=row_score_font)
        draw.text(
            (_CARD_SIZE - pad - score_w, y + 3), score_text, font=row_score_font,
            fill=(*_CYAN, 255),
        )
        y += row_h
    if overflow:
        draw.text(
            (pad, y), f"+ {overflow} more", font=row_font, fill=(*_TEXT_DIM, 255)
        )

    _draw_footer(draw, pad, "swipe for each sector's breakout →")
    return _png_bytes(img)


def render_follow_card() -> bytes:
    """1080x1080 closing slide for the carousel — no live data, just the
    CTA. The scroll payoff: after N sector slides, tell the swiper what
    to do next."""
    img, draw = _new_card()
    pad = 80
    _draw_corner_brackets(draw, pad)

    headline_font = _card_font("LiberationSans-Bold.ttf", 56)
    sub_font = _card_font("LiberationSans-Regular.ttf", 30)

    headline_lines = ["FOLLOW FOR DAILY", "BREAKOUT REPORTS"]
    sub_lines = _wrap_lines(
        draw, "New signals detected every day, across every tracked sector.",
        sub_font, _CARD_SIZE - pad * 2, max_lines=2,
    )

    mark_h, gap_a = 74, 40
    headline_line_h, gap_b = 66, 26
    sub_line_h = 40
    block_height = (
        mark_h + gap_a + len(headline_lines) * headline_line_h + gap_b
        + len(sub_lines) * sub_line_h
    )
    top_bound = pad + 46 + 30
    bottom_bound = _CARD_SIZE - pad - 70
    y = top_bound + max(0, (bottom_bound - top_bound - block_height) // 2)

    # Brand mark, drawn as a vector diamond rather than a text glyph —
    # Liberation Sans has no dingbat/geometric-shape coverage, so "◈" as a
    # font character rendered as an empty tofu box.
    cx, cy, r = pad + mark_h // 2, y + mark_h // 2, mark_h // 2
    draw.polygon(
        [(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)],
        outline=(*_CYAN, 255), width=4,
    )
    y += mark_h + gap_a

    for line in headline_lines:
        draw.text((pad, y), line, font=headline_font, fill=(*_TEXT, 255))
        y += headline_line_h
    y += gap_b

    for line in sub_lines:
        draw.text((pad, y), line, font=sub_font, fill=(*_TEXT_DIM, 255))
        y += sub_line_h

    _draw_footer(draw, pad)
    return _png_bytes(img)


# Instagram's own hard cap on carousel size (10 items — see
# app/instagram.py's matching constant). Reserving one slot each for the
# overview and follow slides leaves room for this many niche slides;
# `items` is already score-ranked, so a trim keeps the niches that
# mattered most today, same precedent as _select_hashtags' cap.
_MAX_CAROUSEL_ITEMS = 10


def carousel_slides(items: list[dict]) -> list[dict]:
    """The full ordered slide list for the Instagram carousel: an overview
    cover, one slide per niche (score-ranked, matching `items`'s order),
    then a follow CTA — the "zoom out, zoom into each sector, ask for the
    follow" shape a scrolling carousel post actually wants, not just a
    single image."""
    niche_slides = [
        {"key": it["niche"], "label": _niche_title(it["niche"]), "niche": it["niche"]}
        for it in items[: _MAX_CAROUSEL_ITEMS - 2]
    ]
    return (
        [{"key": "overview", "label": "Overview", "niche": None}]
        + niche_slides
        + [{"key": "follow", "label": "Follow", "niche": None}]
    )


def render_social_caption_page(caption: str, items: list[dict]) -> str:
    """Admin-only utility page — a big copyable textarea plus a reference
    table of what went into it, so a mis-scored/stale entry is obvious
    before posting, not after."""
    rows_html = "".join(
        f"<tr><td>{html.escape(_niche_title(item['niche']))}</td>"
        f'<td><a href="{item["url"]}" target="_blank" rel="noopener">'
        f"{html.escape(item['title'])}</a></td>"
        f"<td>{html.escape(item['channel'])}</td>"
        f"<td>{item['score']:.1f}×</td>"
        f'<td><a href="/admin/videos/{item["video_id"]}/download">Download</a></td></tr>'
        for item in items
    )
    caption_escaped = html.escape(caption)
    slides = carousel_slides(items)

    def _slide_src(s: dict) -> str:
        if s["key"] == "overview":
            return "/admin/social-caption/card.png?slide=overview"
        if s["key"] == "follow":
            return "/admin/social-caption/card.png?slide=follow"
        return f"/admin/social-caption/card.png?niche={s['niche']}"

    gallery_html = "".join(
        f'<div class="slide">'
        f'<img src="{_slide_src(s)}" alt="{html.escape(s["label"])} slide" '
        f'width="240" height="240" />'
        f'<div class="slide-label">{i + 1}. {html.escape(s["label"])}</div>'
        f'<a class="dl-btn small" href="{_slide_src(s)}" '
        f'download="outlier-slide-{i + 1}-{s["key"]}.png">Download</a>'
        f"</div>"
        for i, s in enumerate(slides)
    )
    gallery_note = (
        f"{len(slides)} slides — post as an Instagram carousel in this order. "
        "Regenerates from live data on every load."
        if items
        else "No current outliers — only the follow slide is available."
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Social caption generator | Outlier Intelligence Engine admin</title>
<style>
  :root {{
    --void: #05070d; --panel: #0e1424; --text: #e8ecf7; --text-dim: #8792ab;
    --border: rgba(140,160,220,0.14); --border-strong: rgba(140,160,220,0.28);
    --cyan: #4ee1ff; --cyan-dim: rgba(78,225,255,0.35);
    --mono: ui-monospace, "SFMono-Regular", "Cascadia Code", "Roboto Mono", Consolas, monospace;
  }}
  * {{ box-sizing: border-box; }}
  /* Must win over #video-preview-wrap's own display:flex — an id selector
     otherwise outranks the browser's default (low-specificity) handling
     of the hidden attribute, so the preview would show before it's ever
     loaded. Same rule dashboard.html/settings.html already carry. */
  [hidden] {{ display: none !important; }}
  body {{ margin: 0; background: var(--void); color: var(--text);
    font-family: -apple-system, "Segoe UI", system-ui, sans-serif;
    -webkit-font-smoothing: antialiased; }}
  .wrap {{ max-width: 720px; margin: 0 auto; padding: 32px 20px 60px; }}
  h1 {{ font-size: 15px; font-weight: 800; letter-spacing: .05em; text-transform: uppercase;
    margin: 0 0 4px; }}
  .sub {{ font-size: 13px; color: var(--text-dim); margin-bottom: 4px; }}
  textarea {{ width: 100%; box-sizing: border-box; min-height: 220px; font: 13.5px/1.6 var(--mono);
    color: var(--text); background: var(--panel); padding: 14px; border-radius: 10px;
    border: 1px solid var(--border-strong); resize: vertical; margin-top: 18px; }}
  button, .dl-btn {{ display: inline-block; margin-top: 10px; background: var(--cyan);
    color: #02131a; border: none; font-weight: 700; font-size: 13px; padding: 10px 18px;
    border-radius: 7px; cursor: pointer; text-decoration: none; }}
  button:hover, .dl-btn:hover {{ filter: brightness(1.08); }}
  #copied {{ margin-left: 10px; font-size: 13px; color: #39ff88; opacity: 0;
    transition: opacity .2s; }}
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
  #video-preview {{ width: 220px; border-radius: 10px; border: 1px solid var(--border-strong);
    background: var(--void); }}
  .gallery-note {{ font-size: 13px; color: var(--text-dim); margin: 18px 0 10px; }}
  .gallery {{ display: flex; gap: 14px; overflow-x: auto; padding-bottom: 8px; }}
  .slide {{ flex: none; width: 200px; background: var(--panel); border: 1px solid var(--border);
    border-radius: 10px; padding: 10px; text-align: center; }}
  .slide img {{ width: 100%; height: 180px; object-fit: cover; border-radius: 7px;
    border: 1px solid var(--border-strong); display: block; }}
  .slide-label {{ font-size: 12px; color: var(--text-dim); margin: 8px 0 6px;
    font-family: var(--mono); }}
  .dl-btn.small {{ margin-top: 0; padding: 6px 12px; font-size: 12px; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 28px; font-size: 13px; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }}
  th {{ color: var(--text-dim); font-weight: 600; text-transform: uppercase; font-size: 11px;
    letter-spacing: .04em; font-family: var(--mono); }}
  a {{ color: var(--cyan); }}
</style>
</head>
<body>
  <div class="wrap">
    <h1>Social caption generator</h1>
    <div class="sub">Today's #1 breakout per tracked niche, ready to paste into Instagram.</div>
    <div class="gallery-note">{gallery_note}</div>
    <div class="gallery">{gallery_html}</div>
    <textarea id="caption" readonly>{caption_escaped}</textarea>
    <div>
      <button onclick="navigator.clipboard.writeText(document.getElementById('caption').value);
        document.getElementById('copied').style.opacity=1;
        setTimeout(() =&gt; document.getElementById('copied').style.opacity=0, 1500);">
        Copy caption</button>
      <span id="copied">Copied!</span>
    </div>
    <div class="post-row">
      <button id="post-btn" class="post-btn" type="button" onclick="postToInstagram()">
        Post to Instagram</button>
      <span id="post-status" class="post-status"></span>
    </div>
    <div class="post-row">
      <button id="preview-video-btn" class="dl-btn" type="button" onclick="loadVideoPreview()">
        Load video preview</button>
      <span id="preview-video-status" class="post-status"></span>
      <div id="video-preview-wrap" hidden>
        <video id="video-preview" controls playsinline></video>
        <a id="video-download" class="dl-btn small" download="outlier-short-preview.mp4">
          Download video</a>
      </div>
    </div>
    <div class="post-row">
      <button id="post-short-btn" class="post-btn" type="button" onclick="postShortToYouTube()">
        Post Short to YouTube</button>
      <span id="post-short-status" class="post-status"></span>
    </div>
    <table>
      <tr><th>Niche</th><th>Video</th><th>Channel</th><th>Score</th><th></th></tr>
      {rows_html}
    </table>
  </div>
<script>
async function loadVideoPreview() {{
  const btn = document.getElementById("preview-video-btn");
  const status = document.getElementById("preview-video-status");
  const wrap = document.getElementById("video-preview-wrap");
  const original = btn.textContent;
  btn.disabled = true; btn.textContent = "Rendering…";
  status.textContent = ""; status.className = "post-status";
  try {{
    const r = await fetch("/admin/social-caption/short.mp4");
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

async function postToInstagram() {{
  const ok = confirm("Post this carousel + caption to Instagram right now? This can't be undone.");
  if (!ok) return;
  const btn = document.getElementById("post-btn");
  const status = document.getElementById("post-status");
  const original = btn.textContent;
  btn.disabled = true; btn.textContent = "Posting…";
  status.textContent = ""; status.className = "post-status";
  try {{
    const r = await fetch("/admin/social-caption/post", {{ method: "POST" }});
    const body = await r.json();
    if (!r.ok) throw new Error(body.detail || ("HTTP " + r.status));
    status.textContent = "Posted — " + (body.permalink || ("post id " + body.post_id));
    status.className = "post-status ok";
  }} catch (e) {{
    status.textContent = "Failed: " + e.message;
    status.className = "post-status bad";
  }} finally {{
    btn.disabled = false; btn.textContent = original;
  }}
}}

async function postShortToYouTube() {{
  const msg = "Assemble today's carousel into a video and upload it to "
    + "YouTube as an unlisted Short right now? This can take a minute "
    + "(video encode + upload) and can't be undone.";
  if (!confirm(msg)) return;
  const btn = document.getElementById("post-short-btn");
  const status = document.getElementById("post-short-status");
  const original = btn.textContent;
  btn.disabled = true; btn.textContent = "Posting… (may take a minute)";
  status.textContent = ""; status.className = "post-status";
  try {{
    const r = await fetch("/admin/social-caption/post-short", {{ method: "POST" }});
    const body = await r.json();
    if (!r.ok) throw new Error(body.detail || ("HTTP " + r.status));
    status.textContent = "Uploaded (unlisted) — " + body.url;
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
