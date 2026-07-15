"""Public, unauthenticated "state of the niche" pages — content-marketing
loop over data the dashboard already computes. renderInsights and
renderPatternsStory (app/static/dashboard.html) turn /api/dashboard's JSON
into plain-language story copy entirely client-side; that's invisible to
search crawlers and social share-link unfurlers, which don't run JS. This
module is a direct Python port of the same narrative logic — same phrasing
variants, same pickVariant-driven rotation — so the story text is actually
present in the server-rendered HTML response.

Keep this in sync with dashboard.html's renderInsights/renderPatternsStory
by hand — there's no shared source between the JS and this Python port.
"""

import asyncio
import html
import logging
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import NicheMoodInsight
from app.patterns import trending_keywords

logger = logging.getLogger("uvicorn.error")

PATTERN_MIN_GAP = 0.05

# Below this many real views, a high score is far more likely a stale
# baseline artifact (a channel whose normal videos get near-nothing, so
# even a modest real view count reads as an 800x "breakout") than a
# genuine story worth leading with — same reasoning and same number as
# app/social.py's top_outlier_per_niche(), which imports this constant
# rather than duplicating it. Verified against real production data: a
# channel whose baseline had gone stale after a content-genre pivot was
# flagged 6 times from 905 to 25,844 real views at 18-800x scores,
# indistinguishable by score alone from genuine multi-million-view
# breakouts sitting in that same score range.
MIN_VIEWS_TO_FEATURE = 50_000


def pick_variant(seed: str, options: list):
    """Same hash as dashboard.html's pickVariant (hash*31 + charCode, & to
    32 bits) — deterministic, not random, so the same underlying data
    always picks the same phrasing rather than flickering on every
    (crawler-driven) re-request."""
    h = 0
    for c in seed:
        h = (h * 31 + ord(c)) & 0xFFFFFFFF
    return options[h % len(options)]


def _rarity_phrase(ratio: float) -> str:
    """How the top score compares to this niche's typical breakout,
    turned into a sentence fragment — the magnitude that decides whether
    "extraordinary" is an honest word or an overclaim."""
    if ratio >= 5:
        return (
            "This is the kind of outlier that shows up a few times a season, "
            "not a few times a week."
        )
    if ratio >= 2:
        return "That's a real standout, not just a good day."
    return "A solid breakout for this niche."


def narrate_insights(
    data: dict, benchmark: float | None, method: str = "velocity_v1"
) -> dict:
    """Returns {hook, lead, breadth, med_age}. hook is a short, one-line
    sentence built around the top video's actual number (not a generic
    frame like "the video everyone's talking about"); lead is the fuller
    grounded paragraph, including — when benchmark is available — a
    comparison against this niche's own typical breakout, so "189x" reads
    as "21x a typical breakout" instead of a bare, incomparable figure;
    breadth explains the lead's context (how crowded the field is, why,
    what that means) rather than competing with it for the reader's
    attention. All values are already-safe HTML strings."""
    scores = [s for s in data["scores"] if s["method"] == method]
    if not scores:
        return {
            "hook": "Nothing's breaking out here right now.",
            "lead": "Check back soon — this niche is still quiet.",
            "breadth": "",
            "med_age": 0,
        }

    # The lead names one specific video as the day's story — that pick
    # needs MIN_VIEWS_TO_FEATURE real views behind it, or a channel whose
    # baseline has gone stale reads as "today's breakout" purely from a
    # near-zero normal, not a real one (see the constant's own comment).
    # Breadth counts below are deliberately NOT filtered the same way —
    # those describe how many things are flagged in aggregate, a
    # different, still-valid signal from naming one as the headline.
    sorted_scores = sorted(scores, key=lambda s: s["score"], reverse=True)
    featurable = [s for s in sorted_scores if (s.get("view_count") or 0) >= MIN_VIEWS_TO_FEATURE]
    if not featurable:
        return {
            "hook": "Nothing with real reach breaking out here right now.",
            "lead": "Check back soon — nothing's cleared enough real views to call a breakout yet.",
            "breadth": "",
            "med_age": 0,
        }
    top = featurable[0]
    outliers = [s for s in scores if s["is_outlier"]]
    near = [s for s in scores if s["score"] >= 3 and not s["is_outlier"]]
    ages = sorted(s["age_days"] for s in scores)
    med_age = ages[len(ages) // 2] if ages else 0

    title_link = (
        f'<a href="{html.escape(top["url"])}" target="_blank" rel="noopener">'
        f'"{html.escape(top["title"])}"</a>'
    )
    channel = html.escape(top["channel"])
    niche = data.get("niche") or ""

    if not top["is_outlier"]:
        mult = f"{top['score']:.1f}"
        hook = (
            f"The closest thing to a breakout here right now is running at "
            f"<b>{mult}×</b> normal."
        )
        lead = (
            f"{title_link} on <b>{channel}</b> is running hotter than usual — "
            f"<b>{mult}×</b> its own normal pace — though it hasn't fully broken out yet."
        )
        return {"hook": hook, "lead": lead, "breadth": "", "med_age": med_age}

    mult = f"{top['score']:.0f}"
    hook_variants = [
        lambda: f"A video on <b>{channel}</b> is moving <b>{mult} times</b> faster than "
        f"that channel ever does.",
        lambda: f"Something on <b>{channel}</b> just went <b>{mult}×</b> its own normal pace.",
        lambda: f"<b>{mult}×</b> normal, on a channel that doesn't usually see numbers "
        f"like this — that's today's story.",
    ]
    hook = pick_variant(top["video_id"] + mult, hook_variants)()

    scale_sentence = ""
    if benchmark and benchmark > 0:
        ratio = top["score"] / benchmark
        bench_str = f"{benchmark:.0f}" if benchmark >= 10 else f"{benchmark:.1f}"
        scale_sentence = (
            f" For scale: a typical breakout in this niche is <b>{bench_str}×</b>. "
            f"{_rarity_phrase(ratio)}"
        )

    explained = top.get("explanation_status") == "ok"
    why_text = "read the AI explanation" if explained else "why is this breaking out?"
    why_link = f'<a href="/dashboard?niche={html.escape(niche)}">{why_text} →</a>'

    lead_variants = [
        lambda: f"That's the story right now: {title_link} from <b>{channel}</b> is "
        f"currently pulling views at <b>{mult}×</b> its own baseline.{scale_sentence} {why_link}",
        lambda: f"{title_link} on <b>{channel}</b> is pulling in views at <b>{mult}×</b> "
        f"that channel's normal pace right now.{scale_sentence} {why_link}",
    ]
    lead = pick_variant(top["video_id"] + mult + "lead", lead_variants)()

    breadth = ""
    n_out = len(outliers) - 1  # excluding the featured video itself
    n_near = len(near)
    if n_out > 0:
        day_word = "day" if med_age == 1 else "days"
        heat = "The niche is unusually hot." if n_out >= 6 else "It's not the only one."
        near_clause = (
            f", with another <b>{n_near:,}</b> trending toward breakout territory" if n_near else ""
        )
        breadth_variants = [
            lambda: f"{heat} Beyond the leader, <b>{n_out:,}</b> other videos across our "
            f"tracked channels are outperforming their own baselines right now{near_clause}. "
            f"That's a crowded field — and the age data explains it: today's median "
            f"breakout is about <b>{med_age} {day_word}</b> old, which means most of "
            f"these aren't day-one explosions but slow burns the algorithm keeps "
            f"re-feeding. The practical read: a video that starts quietly here isn't "
            f"dead for two weeks.",
        ]
        breadth = pick_variant(f"breadth{n_out}{n_near}{med_age}", breadth_variants)()
    elif n_near > 0:
        verb = "is" if n_near == 1 else "are"
        breadth = (
            f"<b>{n_near:,}</b> more {verb} trending toward breakout territory, but "
            f"nothing else has broken out yet — this is a genuinely rare moment for the niche."
        )

    return {"hook": hook, "lead": lead, "breadth": breadth, "med_age": med_age}


def _magnitude_word(gap_points: float) -> str:
    """Calibrates language to actual effect size — a 6-point lift and a
    40-point lift shouldn't read with the same confidence. Overclaiming a
    modest difference once costs the reader's trust for every report
    after it."""
    if gap_points >= 20:
        return "striking"
    if gap_points >= 10:
        return "notable"
    return "modest but consistent"


def narrate_patterns(
    title_patterns: dict | None, keyword_trends: list | None, mood: str | None
) -> dict | None:
    """Returns {"text": str, "sig_pattern_count": int} — title-pattern gaps
    and trending topics woven into one flowing paragraph, magnitude-
    calibrated, plus the mood sentence when available. sig_pattern_count
    lets the caller pick the closing action line without re-deriving
    significance. None when there's nothing to say, mirroring the
    dashboard's own empty state."""
    has_title = bool(title_patterns) and title_patterns.get("sample_size", 0) > 0
    sig_patterns = []
    if has_title:
        for p in title_patterns["patterns"]:
            gap = p["breakout_rate"] - p["baseline_rate"]
            if abs(gap) >= PATTERN_MIN_GAP:
                sig_patterns.append({**p, "gap": gap})
        sig_patterns.sort(key=lambda p: abs(p["gap"]), reverse=True)

    top_keywords = (keyword_trends or [])[:6]

    if not sig_patterns and not top_keywords:
        return None

    parts = []
    if sig_patterns:
        featured = sig_patterns[:3]
        phrases = []
        for p in featured:
            up = p["gap"] > 0
            pct = round(p["breakout_rate"] * 100)
            base_pct = round(p["baseline_rate"] * 100)
            if up:
                phrases.append(
                    f"{p['label']} {pct}% of the time versus {base_pct}% for everything else"
                )
            else:
                phrases.append(
                    f"{p['label']} only {pct}% of the time, against {base_pct}% baseline"
                )
        magnitude = _magnitude_word(max(abs(p["gap"]) for p in featured) * 100)
        joined = "; and " .join(phrases) if len(phrases) > 1 else phrases[0]
        stacked = ""
        if len(featured) >= 2 and sum(1 for p in featured if p["gap"] > 0) >= 2:
            stacked = (
                " Neither is a magic trick on its own — but stacked, they suggest "
                "specificity is being rewarded."
            )
        parts.append(
            f"What the winners have in common this week: the pattern here is "
            f"<b>{magnitude}</b> — breakout titles {joined}.{stacked}"
        )

    if top_keywords:
        names = ", ".join(html.escape(k["term"]) for k in top_keywords[:4])
        mood_sentence = f" {mood}" if mood else ""
        parts.append(
            f"The conversation itself has a clear center of gravity: <b>{names}</b> "
            f"keep surfacing across this week's breakout transcripts.{mood_sentence}"
        )

    return {"text": " ".join(parts), "sig_pattern_count": len(sig_patterns)}


def _action_line(insights: dict, patterns_narrative: dict | None) -> str:
    """One concrete, data-driven takeaway — a report the reader can act on
    is one they come back to weekly. Keyed to whichever signal was
    actually strongest for this niche, not a single sentence reused
    everywhere."""
    med_age = insights.get("med_age", 0)
    if med_age >= 10:
        return (
            "If you make content here: the window favors patience — check back on "
            "anything you published in the last two weeks before calling it dead."
        )
    if patterns_narrative and patterns_narrative.get("sig_pattern_count", 0) > 0:
        return (
            "If you make content here: the title patterns above aren't cosmetic — "
            "lean into whichever one is furthest from baseline."
        )
    if patterns_narrative:
        return (
            "If you make content here: the topics above are where attention is "
            "right now — that's the window, while it's open."
        )
    return (
        "If you make content here: nothing's forcing a specific angle this week — "
        "consistency is the safer bet than chasing a pattern that isn't there yet."
    )


_TAG_RE = re.compile(r"<[^>]+>")

# str.title() capitalizes every word the same way — "data-science-ml" comes
# out "Data Science Ml", not "...ML". Small, explicit list rather than a
# generic "short words are acronyms" heuristic, which would wrongly catch
# real short words if one ever showed up in a niche slug.
_ACRONYMS = {"ai", "ml", "seo", "ui", "ux"}


def _niche_title(niche: str) -> str:
    return " ".join(
        w.upper() if w in _ACRONYMS else w.capitalize() for w in niche.split("-")
    )


def render_state_page(
    niche: str,
    data: dict,
    insights: dict,
    patterns: dict | None,
) -> str:
    """Full HTML string for GET /state/{niche} — plain string building, no
    templating dependency, matching the pattern already used for
    /unsubscribe's and /auth/verify's hardcoded HTML responses (app/api.py).
    Structured as a report (dateline, hook, lead, breadth, patterns,
    action, methodology footer), not a dashboard-with-sentences: the two
    product hooks ride content (the why-link inline in the lead, the
    dashboard link on the methodology line) rather than sitting in
    separate banner CTAs."""
    stats = data["stats"]
    description = _TAG_RE.sub("", insights["hook"] + " " + insights["lead"])[:200]

    patterns_html = ""
    if patterns:
        patterns_html = f'<p class="lead">{patterns["text"]}</p>'

    action_line = _action_line(insights, patterns)

    niche_title = _niche_title(niche)
    page_title = f"{niche_title} on YouTube — breakout report | Outlier Intelligence Engine"
    page_url = f"https://app.onavani.com/state/{html.escape(niche)}"
    dateline = datetime.now(UTC).strftime("%A, %B %-d")
    channels_n = stats["channels"]
    ch_word = "channel" if channels_n == 1 else "channels"

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html.escape(page_title)}</title>
<meta name="description" content="{html.escape(description)}" />
<meta property="og:type" content="website" />
<meta property="og:title" content="{html.escape(page_title)}" />
<meta property="og:description" content="{html.escape(description)}" />
<meta property="og:url" content="{page_url}" />
<meta name="theme-color" content="#05070d" />
<meta name="twitter:card" content="summary" />
<meta name="twitter:title" content="{html.escape(page_title)}" />
<meta name="twitter:description" content="{html.escape(description)}" />
<style>
  :root {{
    --void: #05070d; --panel: #0e1424; --line: rgba(140,160,220,0.14);
    --line-strong: rgba(140,160,220,0.28); --cyan: #4ee1ff; --cyan-dim: rgba(78,225,255,0.35);
    --violet: #8b7cff; --good: #39ff88; --text: #e8ecf7; --text-dim: #8792ab;
    --text-faint: #4d5670;
    --mono: ui-monospace, "SFMono-Regular", "Cascadia Code", "Roboto Mono", Consolas, monospace;
    --sans: -apple-system, "Segoe UI", system-ui, sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: var(--void); color: var(--text); font-family: var(--sans);
    -webkit-font-smoothing: antialiased; }}
  .sweep {{ position: fixed; top: -220px; right: -220px; width: 480px; height: 480px;
    border-radius: 50%; z-index: 0; pointer-events: none; opacity: .45;
    background: conic-gradient(from 0deg, rgba(78,225,255,0.16), transparent 26%, transparent 100%);
    animation: spin 16s linear infinite; }}
  @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
  @media (prefers-reduced-motion: reduce) {{ .sweep {{ animation: none; }} }}
  .wrap {{ position: relative; z-index: 1; max-width: 700px; margin: 0 auto;
    padding: 44px 20px 60px; }}
  .hud {{ position: relative; background: var(--panel); border: 1px solid var(--line);
    border-radius: 10px; padding: 30px 30px 26px; }}
  .hud::before, .hud::after {{
    content: ""; position: absolute; width: 16px; height: 16px; pointer-events: none; }}
  .hud::before {{ top: -1px; left: -1px;
    border-top: 2px solid var(--cyan-dim); border-left: 2px solid var(--cyan-dim); }}
  .hud::after {{ bottom: -1px; right: -1px;
    border-bottom: 2px solid var(--cyan-dim); border-right: 2px solid var(--cyan-dim); }}
  .eyebrow {{ font-family: var(--mono); font-size: 11px; letter-spacing: .12em;
    text-transform: uppercase; color: var(--violet); display: flex; align-items: center;
    gap: 8px; margin-bottom: 6px; }}
  .live-dot {{ width: 6px; height: 6px; border-radius: 50%; background: var(--good);
    box-shadow: 0 0 0 0 rgba(57,255,136,.6); animation: pulse 2.2s ease-out infinite; }}
  @keyframes pulse {{
    0% {{ box-shadow: 0 0 0 0 rgba(57,255,136,.55); }}
    70% {{ box-shadow: 0 0 0 8px rgba(57,255,136,0); }}
    100% {{ box-shadow: 0 0 0 0 rgba(57,255,136,0); }}
  }}
  @media (prefers-reduced-motion: reduce) {{ .live-dot {{ animation: none; }} }}
  h1 {{ font-size: 15px; font-weight: 600; color: var(--text-dim); margin: 0 0 22px;
    font-family: var(--mono); letter-spacing: .02em; }}
  .hook {{ font-size: 22px; font-weight: 700; line-height: 1.4; margin: 0 0 18px;
    text-wrap: balance; }}
  .hook b {{ color: var(--cyan); text-shadow: 0 0 20px rgba(78,225,255,.35); }}
  p {{ font-size: 15px; line-height: 1.68; margin: 0 0 18px; color: var(--text-dim); }}
  .lead b {{ font-weight: 600; color: var(--text); }}
  a {{ color: var(--cyan); }}
  .action {{ font-family: var(--mono); font-size: 13.5px; line-height: 1.7; color: var(--text);
    padding: 14px 16px; background: rgba(78,225,255,0.05); border: 1px solid var(--cyan-dim);
    border-radius: 8px; margin: 8px 0 22px; }}
  .action::before {{ content: "\\25B8\\00A0\\00A0"; color: var(--cyan); }}
  .footer {{ font-family: var(--mono); font-size: 11.5px; color: var(--text-faint);
    padding-top: 16px; border-top: 1px solid var(--line); }}
  .footer a {{ color: var(--cyan); font-weight: 600; }}
  .footer b {{ color: var(--text-dim); }}
</style>
</head>
<body>
  <div class="sweep"></div>
  <div class="wrap">
    <div class="hud">
      <div class="eyebrow"><span class="live-dot"></span>Sector report // {html.escape(niche)}</div>
      <h1>{html.escape(niche_title)} on YouTube — {dateline} · refreshed continuously</h1>
      <p class="hook">{insights["hook"]}</p>
      <p class="lead">{insights["lead"]}</p>
      {f'<p class="lead">{insights["breadth"]}</p>' if insights["breadth"] else ""}
      {patterns_html}
      <p class="action">{action_line}</p>
      <div class="footer">Scored continuously across <b>{channels_n:,}</b>
        {html.escape(niche_title)} {ch_word} · velocity = views/day vs. this
        channel's own normal ·
        <a href="/dashboard?niche={html.escape(niche)}">Open the dashboard →</a></div>
    </div>
  </div>
</body>
</html>"""


# ---------- niche mood (LLM, weekly-cached) ----------
# Serializes generation per niche — same reasoning and same pattern as
# app/explain.py's _explain_locks: without this, concurrent requests for
# an uncached week would each run the full LLM call independently.
_mood_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

MOOD_MODEL_NAME = "gpt-4o-mini"

MOOD_SYSTEM_PROMPT = (
    "You analyze trending topics across a YouTube niche's breakout videos, "
    "for a content-marketing report read by creators and marketers. Given "
    "this week's and last week's most common topic phrases, say in ONE "
    "sentence whether the niche is in a recurring/evergreen pattern (the "
    "same themes keep coming back) or reacting to something specific right "
    "now (a cluster of new, unrelated-to-last-week topics) — and name what "
    "that pattern or topic actually is. Do not invent specifics beyond what "
    "the topic lists show. If the lists are too short or too similar to say "
    "anything meaningful, say so plainly instead of guessing."
)


def _week_start(today: date | None = None) -> date:
    today = today or datetime.now(UTC).date()
    return today - timedelta(days=today.weekday())  # Monday of this week


def _format_mood_prompt(niche: str, this_week: list[dict], last_week: list[dict]) -> str:
    this_terms = ", ".join(k["term"] for k in this_week) or "(nothing trending)"
    last_terms = ", ".join(k["term"] for k in last_week) or "(nothing trending)"
    return (
        f"Niche: {niche}\n"
        f"This week's top topics: {this_terms}\n"
        f"Last week's top topics: {last_terms}\n"
    )


async def _call_mood_llm(niche: str, this_week: list[dict], last_week: list[dict]) -> str:
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=settings.openai_api_key)
    resp = await client.chat.completions.create(
        model=MOOD_MODEL_NAME,
        messages=[
            {"role": "system", "content": MOOD_SYSTEM_PROMPT},
            {"role": "user", "content": _format_mood_prompt(niche, this_week, last_week)},
        ],
        max_tokens=120,
        temperature=0.4,
    )
    return (resp.choices[0].message.content or "").strip()


async def niche_mood(db: AsyncSession, method: str, niche: str) -> str | None:
    """One sentence judging whether this niche's trending topics are a
    recurring pattern or a reaction to something new — cached per
    (niche, week) in NicheMoodInsight, so a week's worth of page views and
    crawler hits cost at most one real OpenAI call. Returns None (not a
    placeholder) when OPENAI_API_KEY is unset, matching the empty-string-
    disables convention everywhere else in this app, or when generation
    fails — a missing mood sentence degrades the report gracefully, it
    doesn't break the page."""
    if not settings.openai_api_key:
        return None

    period_start = _week_start()
    cached = (
        await db.execute(
            select(NicheMoodInsight).where(
                NicheMoodInsight.niche == niche, NicheMoodInsight.period_start == period_start
            )
        )
    ).scalar_one_or_none()
    if cached is not None:
        return cached.mood_text

    async with _mood_locks[niche]:
        cached = (
            await db.execute(
                select(NicheMoodInsight).where(
                    NicheMoodInsight.niche == niche,
                    NicheMoodInsight.period_start == period_start,
                )
            )
        ).scalar_one_or_none()
        if cached is not None:
            return cached.mood_text

        # Only fetched on an actual cache miss (once per niche per week) —
        # no separate cache needed for these, unlike the dashboard's own
        # trending_keywords usage which is hit on every 30s poll.
        this_week = await trending_keywords(db, method, niche, days=7, days_end=0)
        last_week = await trending_keywords(db, method, niche, days=14, days_end=7)
        if not this_week and not last_week:
            return None  # nothing to compare — don't spend a call saying so

        try:
            text = await _call_mood_llm(niche, this_week, last_week)
            if not text:
                return None
        except Exception:
            logger.exception("Niche mood generation failed for %s", niche)
            return None

        stmt = pg_insert(NicheMoodInsight).values(
            niche=niche, period_start=period_start, mood_text=text
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["niche", "period_start"], set_={"mood_text": text}
        )
        try:
            await db.execute(stmt)
            await db.commit()
        except SQLAlchemyError:
            await db.rollback()
            logger.exception("Niche mood insert failed for %s", niche)
        return text
