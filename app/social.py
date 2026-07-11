"""Instagram-caption generator for manual social posting — the promotional
half of app/digest.py's /state pages. Pulls the single top current outlier
per tracked niche and formats it as one ready-to-paste caption. Operator
copies it from an admin page; nothing here auto-posts or schedules
anything — this is raw material, generated on demand, not automation.
"""

import html
import re
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.digest import _niche_title
from app.models import Channel, OutlierScore, Video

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
    """The single highest-scoring current outlier in each tracked niche —
    "who's winning right now," not a full top-N. Built on the same
    latest-score-per-video subquery every other dashboard read uses, then
    window-ranked by niche to keep only the #1 row. A niche with no
    current outlier just doesn't appear — nothing to report is nothing
    to post."""
    latest = (
        select(OutlierScore)
        .where(OutlierScore.method == method)
        .distinct(OutlierScore.video_id)
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest)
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
        .where(score.is_outlier.is_(True))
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


def render_social_caption_page(caption: str, items: list[dict]) -> str:
    """Admin-only utility page — a big copyable textarea plus a reference
    table of what went into it, so a mis-scored/stale entry is obvious
    before posting, not after."""
    rows_html = "".join(
        f"<tr><td>{html.escape(_niche_title(item['niche']))}</td>"
        f'<td><a href="{item["url"]}" target="_blank" rel="noopener">'
        f"{html.escape(item['title'])}</a></td>"
        f"<td>{html.escape(item['channel'])}</td>"
        f"<td>{item['score']:.1f}×</td></tr>"
        for item in items
    )
    caption_escaped = html.escape(caption)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Social caption generator | Outlier Intelligence Engine admin</title>
<style>
  body {{ margin: 0; background: #f9f9f7; color: #0b0b0b;
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }}
  .wrap {{ max-width: 680px; margin: 0 auto; padding: 32px 20px 60px; }}
  h1 {{ font-size: 18px; margin: 0 0 4px; }}
  .sub {{ font-size: 13px; color: #898781; margin-bottom: 20px; }}
  textarea {{ width: 100%; box-sizing: border-box; min-height: 260px; font: 14px/1.6
    system-ui, sans-serif; padding: 14px; border-radius: 10px;
    border: 1px solid rgba(11,11,11,0.15); resize: vertical; }}
  button {{ margin-top: 10px; background: #2a78d6; color: #fff; border: none;
    font-weight: 600; font-size: 13.5px; padding: 10px 18px; border-radius: 8px;
    cursor: pointer; }}
  button:hover {{ filter: brightness(1.08); }}
  #copied {{ margin-left: 10px; font-size: 13px; color: #2a9d5c; opacity: 0;
    transition: opacity .2s; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 28px; font-size: 13px; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid rgba(11,11,11,0.08); }}
  th {{ color: #898781; font-weight: 600; text-transform: uppercase; font-size: 11px;
    letter-spacing: .04em; }}
  a {{ color: #2a78d6; }}
</style>
</head>
<body>
  <div class="wrap">
    <h1>Social caption generator</h1>
    <div class="sub">Today's #1 breakout per tracked niche, ready to paste into Instagram.</div>
    <textarea id="caption" readonly>{caption_escaped}</textarea>
    <div>
      <button onclick="navigator.clipboard.writeText(document.getElementById('caption').value);
        document.getElementById('copied').style.opacity=1;
        setTimeout(() =&gt; document.getElementById('copied').style.opacity=0, 1500);">
        Copy caption</button>
      <span id="copied">Copied!</span>
    </div>
    <table>
      <tr><th>Niche</th><th>Video</th><th>Channel</th><th>Score</th></tr>
      {rows_html}
    </table>
  </div>
</body>
</html>"""
