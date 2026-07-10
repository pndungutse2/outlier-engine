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

import html
import re

PATTERN_MIN_GAP = 0.05


def pick_variant(seed: str, options: list):
    """Same hash as dashboard.html's pickVariant (hash*31 + charCode, & to
    32 bits) — deterministic, not random, so the same underlying data
    always picks the same phrasing rather than flickering on every
    (crawler-driven) re-request."""
    h = 0
    for c in seed:
        h = (h * 31 + ord(c)) & 0xFFFFFFFF
    return options[h % len(options)]


def narrate_insights(data: dict, method: str = "velocity_v1") -> dict:
    """Python port of renderInsights (dashboard.html). Returns
    {lead: str, lines: [str]} — already-safe HTML strings (title/channel
    escaped), ready to drop into a page template."""
    scores = [s for s in data["scores"] if s["method"] == method]
    if not scores:
        return {
            "lead": "Nothing's breaking out in this niche right now — check back soon.",
            "lines": [],
        }

    sorted_scores = sorted(scores, key=lambda s: s["score"], reverse=True)
    top = sorted_scores[0]
    outliers = sum(1 for s in scores if s["is_outlier"])
    near = sum(1 for s in scores if s["score"] >= 3 and not s["is_outlier"])
    ages = sorted(s["age_days"] for s in scores)
    med_age = ages[len(ages) // 2] if ages else 0
    channels_n = data["stats"]["channels"]

    title_link = (
        f'<a href="{html.escape(top["url"])}" target="_blank" rel="noopener">'
        f'<b>"{html.escape(top["title"])}"</b></a>'
    )
    channel = html.escape(top["channel"])

    if top["is_outlier"]:
        mult = f"{top['score']:.0f}"
        variants = [
            lambda: f"Right now, the biggest story is {title_link} on <b>{channel}</b>'s "
            f"channel — it's pulling in <b>{mult}× more</b> than that channel normally "
            f"gets. That's not just a good video. That's a breakout.",
            lambda: f"<b>{channel}</b> usually doesn't see numbers like this. {title_link} "
            f"is currently running at <b>{mult}×</b> their normal pace — a genuine breakout.",
            lambda: f"Something's happening on <b>{channel}</b>'s channel: {title_link} is "
            f"outperforming their usual numbers by <b>{mult}×</b>. That's the kind of "
            f"spike worth paying attention to.",
            lambda: f"The video everyone's talking about right now: {title_link} on "
            f"<b>{channel}</b>. It's at <b>{mult}×</b> that channel's normal pace — a "
            f"real breakout, not just a lucky day.",
        ]
        lead = pick_variant(top["video_id"] + mult, variants)()
    else:
        mult = f"{top['score']:.1f}"
        variants = [
            lambda: f"The closest thing to a breakout right now is {title_link} on "
            f"<b>{channel}</b>'s channel, at <b>{mult}×</b> its usual pace — not quite "
            f"there yet, but worth watching.",
            lambda: f"{title_link} on <b>{channel}</b> is running hotter than usual — "
            f"<b>{mult}×</b> their normal pace — though it hasn't fully broken out yet.",
            lambda: f"Keep an eye on {title_link} from <b>{channel}</b>: it's at "
            f"<b>{mult}×</b> normal right now, edging toward a real breakout.",
        ]
        lead = pick_variant(top["video_id"] + mult, variants)()

    lines = []
    if outliers > 1:
        day_word = "day" if med_age == 1 else "days"
        variants = [
            lambda: f"It's not the only one — <b>{outliers:,}</b> videos across the "
            f"channels we track are breaking out the same way right now, each "
            f"performing far beyond what's normal for its own channel. The typical "
            f"breakout right now is about <b>{med_age} {day_word}</b> old.",
            lambda: f"<b>{outliers:,}</b> other videos are having the same kind of moment "
            f"right now — each one far outpacing what's normal for its channel. Most "
            f"of today's breakouts are around <b>{med_age} {day_word}</b> old.",
            lambda: f"This kind of spike is happening a lot right now: <b>{outliers:,}</b> "
            f"videos total are breaking out across the channels we track, typically "
            f"about <b>{med_age} {day_word}</b> in.",
        ]
        lines.append(pick_variant(f"out{outliers}{med_age}", variants)())
    if near > 0:
        video_word = "video" if near == 1 else "videos"
        verb_word = "is" if near == 1 else "are"
        variants = [
            lambda: f"Another <b>{near:,}</b> {video_word} {verb_word} heating up and "
            f"could cross into breakout territory soon.",
            lambda: f"<b>{near:,}</b> more {verb_word} climbing fast and might break "
            f"out next.",
            lambda: f"Worth watching: <b>{near:,}</b> additional {video_word} {verb_word} "
            f"trending toward a breakout.",
        ]
        lines.append(pick_variant(f"near{near}", variants)())
    ch_word = "channel" if channels_n == 1 else "channels"
    variants = [
        lambda: f"We're continuously scoring <b>{channels_n:,}</b> {ch_word}, so nothing "
        f"breaks out without you hearing about it.",
        lambda: f"Across <b>{channels_n:,}</b> {ch_word} under continuous watch, "
        f"breakouts don't slip past unnoticed.",
        lambda: f"<b>{channels_n:,}</b> {ch_word}, scored continuously — so you're "
        f"always the first to know.",
    ]
    lines.append(pick_variant(f"ch{channels_n}", variants)())

    return {"lead": lead, "lines": lines}


def _secondary_pattern_line(seed: str, p: dict) -> str:
    """A single non-lead pattern's supporting line. Pulled out of
    narrate_patterns' loop rather than building the variant lambdas inline
    there — each lambda only reads up/pct/base_pct/label at call time, not
    definition time, so closing over a *loop* variable is fragile even when
    (as here) every lambda happens to get invoked before the next
    iteration reassigns it. A real function per call sidesteps the
    footgun entirely instead of relying on that ordering."""
    up = p["gap"] > 0
    pct = round(p["breakout_rate"] * 100)
    base_pct = round(p["baseline_rate"] * 100)
    label = p["label"]
    variants = [
        lambda: f"They're also {'more' if up else 'less'} likely to <b>{label}</b> "
        f"(<b>{pct}%</b> vs <b>{base_pct}%</b> baseline).",
        lambda: f"Also worth noting: <b>{pct}%</b> of breakouts <b>{label}</b> — "
        f"{'up' if up else 'down'} from <b>{base_pct}%</b> normally.",
    ]
    return pick_variant(seed + p["key"], variants)()


def narrate_patterns(title_patterns: dict | None, keyword_trends: list | None) -> dict | None:
    """Python port of renderPatternsStory's core narrative (dashboard.html),
    minus the niche-gate — the caller only ever invokes this for one
    already-selected niche, so pooling isn't a concern here the way it is
    for the dashboard's "all niches" default view. Returns None when
    nothing clears the significance bar, mirroring the JS empty state, so
    the page can skip the section entirely rather than force empty prose."""
    has_title = bool(title_patterns) and title_patterns.get("sample_size", 0) > 0
    sig_patterns = []
    if has_title:
        for p in title_patterns["patterns"]:
            gap = p["breakout_rate"] - p["baseline_rate"]
            if abs(gap) >= PATTERN_MIN_GAP:
                sig_patterns.append({**p, "gap": gap})
        sig_patterns.sort(key=lambda p: abs(p["gap"]), reverse=True)

    word_gap_significant = has_title and abs(
        title_patterns["avg_word_count_breakout"] - title_patterns["avg_word_count_baseline"]
    ) >= 1

    top_keywords = (keyword_trends or [])[:6]

    if not sig_patterns and not word_gap_significant and not top_keywords:
        return None

    seed = "pat" + str(
        title_patterns["sample_size"] + title_patterns["outlier_count"] if has_title else 0
    ) + "|".join(k["term"] for k in top_keywords)

    lead_pattern = sig_patterns[0] if sig_patterns else None
    if lead_pattern:
        up = lead_pattern["gap"] > 0
        pct = round(lead_pattern["breakout_rate"] * 100)
        base_pct = round(lead_pattern["baseline_rate"] * 100)
        label = lead_pattern["label"]
        variants = [
            lambda: f"Breakout titles are {'far more' if up else 'notably less'} likely "
            f"to <b>{label}</b> — <b>{pct}%</b> do, versus <b>{base_pct}%</b> across "
            f"everything else.",
            lambda: f"One pattern stands out: <b>{pct}%</b> of breakout titles "
            f"<b>{label}</b>, compared to just <b>{base_pct}%</b> normally.",
            lambda: f"A real signal here — breakout titles "
            f"{'far more' if up else 'much less'} often <b>{label}</b>: <b>{pct}%</b> "
            f"vs <b>{base_pct}%</b> baseline.",
        ]
        lead = pick_variant(seed + lead_pattern["key"], variants)()
    elif top_keywords:
        term = html.escape(top_keywords[0]["term"])
        variants = [
            lambda: f"This week's breakouts keep circling back to <b>{term}</b>.",
            lambda: f"One theme keeps showing up in breakout videos right now: "
            f"<b>{term}</b>.",
            lambda: f"A recurring thread in this week's breakouts: <b>{term}</b>.",
        ]
        lead = pick_variant(seed, variants)()
    else:
        lead = (
            "No strong title patterns yet — breakout titles look about the same as "
            "everything else so far."
        )

    lines = []
    secondary_patterns = sig_patterns[1:] if lead_pattern else []
    for p in secondary_patterns:
        lines.append(_secondary_pattern_line(seed, p))

    if word_gap_significant:
        longer = (
            title_patterns["avg_word_count_breakout"] > title_patterns["avg_word_count_baseline"]
        )
        bwc = title_patterns["avg_word_count_breakout"]
        bwb = title_patterns["avg_word_count_baseline"]
        variants = [
            lambda: f"Breakout titles also run {'longer' if longer else 'shorter'} — "
            f"<b>{bwc} words</b> on average, versus <b>{bwb}</b> normally.",
            lambda: f"Length matters too: breakouts average <b>{bwc} words</b> per "
            f"title (<b>{bwb}</b> baseline).",
        ]
        lines.append(pick_variant(seed + "words", variants)())

    remaining_keywords = top_keywords if lead_pattern else top_keywords[1:]
    if remaining_keywords:
        names = ", ".join(f'<b>{html.escape(k["term"])}</b>' for k in remaining_keywords[:4])
        variants = [
            lambda: f"What they're actually about: {names} keep coming up across this "
            f"week's breakouts.",
            lambda: f"Recurring themes: {names}.",
            lambda: f"Dig into the topics and a few keep repeating: {names}.",
        ]
        lines.append(pick_variant(seed + "kw", variants)())

    return {"lead": lead, "lines": lines}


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


def render_state_page(niche: str, data: dict, insights: dict, patterns: dict | None) -> str:
    """Full HTML string for GET /state/{niche} — plain string building, no
    templating dependency, matching the pattern already used for
    /unsubscribe's and /auth/verify's hardcoded HTML responses (app/api.py)."""
    stats = data["stats"]
    description = _TAG_RE.sub("", insights["lead"])[:200]

    insight_lines_html = "".join(f"<li>{line}</li>" for line in insights["lines"])

    patterns_html = ""
    if patterns:
        pattern_lines_html = "".join(f"<li>{line}</li>" for line in patterns["lines"])
        patterns_html = f"""
    <section class="card">
      <h2>What breakout content has in common</h2>
      <p class="lead">{patterns["lead"]}</p>
      {f"<ul>{pattern_lines_html}</ul>" if pattern_lines_html else ""}
    </section>"""

    niche_title = _niche_title(niche)
    page_title = f"{niche_title} on YouTube — breakout report | Outlier Intelligence Engine"
    page_url = f"https://app.onavani.com/state/{niche}"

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
<meta name="twitter:card" content="summary" />
<meta name="twitter:title" content="{html.escape(page_title)}" />
<meta name="twitter:description" content="{html.escape(description)}" />
<style>
  body {{ margin: 0; background: #f9f9f7; color: #0b0b0b;
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif; }}
  .wrap {{ max-width: 720px; margin: 0 auto; padding: 40px 20px 72px; }}
  h1 {{ font-size: 22px; margin: 0 0 6px; }}
  .subline {{ font-size: 13px; color: #898781; margin-bottom: 28px; }}
  .card {{ background: #fcfcfb; border: 1px solid rgba(11,11,11,0.10); border-radius: 12px;
    padding: 20px 22px; margin-bottom: 18px; }}
  .card h2 {{ font-size: 13px; font-weight: 600; text-transform: uppercase;
    letter-spacing: .04em; color: #898781; margin: 0 0 10px; }}
  .lead {{ font-size: 16px; line-height: 1.5; margin: 0 0 12px; }}
  .lead b {{ font-weight: 700; }}
  ul {{ margin: 0; padding: 0 0 0 18px; }}
  li {{ font-size: 13.5px; line-height: 1.6; margin-bottom: 6px; color: #52514e; }}
  li b {{ color: #0b0b0b; font-weight: 600; }}
  a {{ color: #2a78d6; }}
  .cta {{ display: inline-block; margin-top: 10px; background: #2a78d6; color: #fff;
    text-decoration: none; font-weight: 600; font-size: 13.5px; padding: 10px 18px;
    border-radius: 8px; }}
  .cta:hover {{ filter: brightness(1.08); }}
</style>
</head>
<body>
  <div class="wrap">
    <h1>{html.escape(niche_title)} on YouTube</h1>
    <div class="subline">Live breakout tracking, updated continuously ·
      {stats["channels"]:,} channels tracked</div>
    <section class="card">
      <h2>What's happening right now</h2>
      <p class="lead">{insights["lead"]}</p>
      {f"<ul>{insight_lines_html}</ul>" if insight_lines_html else ""}
    </section>{patterns_html}
    <a class="cta" href="/dashboard?niche={niche}">See the full live dashboard →</a>
  </div>
</body>
</html>"""
