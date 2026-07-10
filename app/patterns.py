"""Content pattern mining — the read path over data other pipelines already
collect. Two independent signals, both scoped to the latest scoring run per
video for a given method (same "current state" definition the leaderboard
uses, not "was ever an outlier"):

  - title_pattern_stats: structural traits in a title (numbers, questions,
    brackets, length) that correlate with breaking out, vs. the scored
    corpus as a whole. Pure string checks over Video.title — no new data.
  - trending_keywords: which words show up disproportionately often across
    recent breakout videos' transcripts. Frequency-based, ranked by how
    many distinct videos use a term (not raw token count, so one
    long-winded video can't dominate). No NLP library — a plain stopword
    filter is enough for "what are people talking about," and keeps this
    dependency-free.
"""

import re
from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models import Channel, OutlierScore, Transcript, Video

_NUMBER_RE = re.compile(r"\d")
_BRACKET_RE = re.compile(r"[\[(]")
_WORD_RE = re.compile(r"[a-z']+")
_SENTENCE_SPLIT_RE = re.compile(r"[.!?]+")

# A phrase shared by only 1-2 videos isn't a trend, it's coincidence — it
# only outranks everything else because the pool of candidate phrases in a
# small/niche-mixed sample is thin. Requiring a real floor, not just top-N
# by count, keeps a coincidental overlap from being promoted to "trending."
MIN_KEYWORD_VIDEO_COUNT = 3

PATTERN_CHECKS = [
    ("has_number", "contain a number"),
    ("has_question", "end in a question"),
    ("has_brackets", "use brackets or parentheses"),
    ("has_allcaps_word", "have an ALL-CAPS word"),
]


def _title_flags(title: str) -> dict:
    words = title.split()
    return {
        "has_number": bool(_NUMBER_RE.search(title)),
        "has_question": "?" in title,
        "has_brackets": bool(_BRACKET_RE.search(title)),
        "has_allcaps_word": any(len(w) >= 3 and w.isupper() for w in words),
        "word_count": len(words),
    }


def _rate(flags: list[dict], key: str) -> float:
    return sum(1 for f in flags if f[key]) / len(flags) if flags else 0.0


def _avg_word_count(flags: list[dict]) -> float:
    return (sum(f["word_count"] for f in flags) / len(flags)) if flags else 0.0


async def title_pattern_stats(db: AsyncSession, method: str, niche: str | None = None) -> dict:
    """Latest-per-video title, joined to whether that video is currently
    flagged an outlier for `method` — compares pattern rates between the
    two groups."""
    latest = (
        select(OutlierScore)
        .distinct(OutlierScore.video_id)
        .where(OutlierScore.method == method)
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest)
    stmt = (
        select(Video.title, score.is_outlier)
        .join(score, score.video_id == Video.id)
        .join(Channel, Channel.id == Video.channel_id)
    )
    if niche is not None:
        stmt = stmt.where(Channel.niche == niche)
    rows = (await db.execute(stmt)).all()

    if not rows:
        return {"sample_size": 0, "outlier_count": 0, "patterns": []}

    all_flags = [_title_flags(title) for title, _ in rows]
    outlier_flags = [_title_flags(title) for title, is_outlier in rows if is_outlier]

    patterns = [
        {
            "key": key,
            "label": label,
            "breakout_rate": round(_rate(outlier_flags, key), 3),
            "baseline_rate": round(_rate(all_flags, key), 3),
        }
        for key, label in PATTERN_CHECKS
    ]
    return {
        "sample_size": len(rows),
        "outlier_count": len(outlier_flags),
        "patterns": patterns,
        "avg_word_count_breakout": round(_avg_word_count(outlier_flags), 1),
        "avg_word_count_baseline": round(_avg_word_count(all_flags), 1),
    }


# Small, embedded, deliberately not exhaustive — good enough to filter noise
# out of a "what are people talking about" ranking without a real NLP
# dependency. Extend if a specific noisy word keeps showing up.
STOPWORDS = frozenset("""
a about above after again against all am an and any are aren't as at be
because been before being below between both but by can't cannot could
couldn't did didn't do does doesn't doing don't down during each few for
from further had hadn't has hasn't have haven't having he he'd he'll he's
her here here's hers herself him himself his how how's i i'd i'll i'm i've
if in into is isn't it it's its itself just let's me more most mustn't my
myself no nor not of off on once only or other ought our ours ourselves out
over own same shan't she she'd she'll she's should shouldn't so some such
than that that's the their theirs them themselves then there there's these
they they'd they'll they're they've this those through to too under until
up very was wasn't we we'd we'll we're we've were weren't what what's when
when's where where's which while who who's whom why why's with won't would
wouldn't you you'd you'll you're you've your yours yourself yourselves
like get got going go really know think one two also want new
""".split()) | frozenset("""
gonna wanna gotta alright yeah yep yup okay ok oh um uh well right now
back first second last next still even every everybody everyone
everything someone something somewhere anybody anyone anything anywhere
nobody nothing always never ever sometimes often usually actually
basically literally kind sort stuff thing things lot maybe probably
guess mean means meant come came coming put made make making said
saying says take took taking look looking looks see seeing seen sees
much many way ways going went thats theres youre ive dont didnt wasnt
im hes shes weve theyre cant wont isnt arent whats gotta little bit kinda
sorta pretty really super very quite huge big small good bad great nice
can will may might shall must say says said saying use uses used using
find finds found finding give gives given giving point points pointed
pointing makes another either away behind people time let lets love
tell tells telling man guy guys yes talk talking sorry god ago year
years month months old clears throat
""".split())


async def trending_keywords(
    db: AsyncSession,
    method: str,
    niche: str | None = None,
    days: int = 7,
    days_end: int = 0,
    limit: int = 15,
) -> list[dict]:
    """Two-word phrases ("clean code", "side hustle") that show up across
    the most distinct recent-breakout transcripts, stopwords filtered.
    Ranked by distinct-video count, not raw frequency, so one verbose video
    can't dominate the list, and floored at MIN_KEYWORD_VIDEO_COUNT so a
    phrase only two videos happen to share doesn't get promoted just for
    outranking an even thinner field. Bigrams, not single words — "code"
    alone could mean anything; "clean code" or "coding interview" actually
    says something. Built from the filtered token stream in original
    order, so only adjacent (non-stopword, non-stopword) pairs form a
    phrase.

    days/days_end bound the window as [now - days, now - days_end) — the
    defaults (7, 0) give "the trailing week"; (14, 7) gives "the week
    before that," letting a caller compare two periods (see
    app/digest.py's niche_mood, which needs this-week-vs-last-week)
    without a different query shape."""
    now = datetime.now(UTC)
    window_start = now - timedelta(days=days)
    window_end = now - timedelta(days=days_end)
    latest = (
        select(OutlierScore)
        .distinct(OutlierScore.video_id)
        .where(OutlierScore.method == method, OutlierScore.is_outlier.is_(True))
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest)
    stmt = (
        select(Transcript.text)
        .join(score, score.video_id == Transcript.video_id)
        .join(Video, Video.id == Transcript.video_id)
        .join(Channel, Channel.id == Video.channel_id)
        .where(
            Transcript.status == "ok",
            score.scored_at >= window_start,
            score.scored_at < window_end,
        )
    )
    if niche is not None:
        stmt = stmt.where(Channel.niche == niche)
    texts = (await db.execute(stmt)).scalars().all()

    video_counts: Counter[str] = Counter()
    for text in texts:
        if not text:
            continue
        # Pair within each sentence from the *unfiltered* token stream, not
        # across sentence boundaries and not from an already stopword-
        # stripped list — either shortcut bridges words that were never
        # actually adjacent ("funds are honestly" -> "funds honestly"; "...
        # index funds. Index funds are..." -> "funds index" across the
        # period), producing phrases nobody actually said.
        bigrams = set()
        for sentence in _SENTENCE_SPLIT_RE.split(text.lower()):
            tokens = _WORD_RE.findall(sentence)
            for a, b in zip(tokens, tokens[1:], strict=False):
                if len(a) > 2 and len(b) > 2 and a not in STOPWORDS and b not in STOPWORDS:
                    bigrams.add(f"{a} {b}")
        video_counts.update(bigrams)

    return [
        {"term": term, "video_count": count}
        for term, count in video_counts.most_common()
        if count >= MIN_KEYWORD_VIDEO_COUNT
    ][:limit]


async def niche_score_benchmark(
    db: AsyncSession, method: str, niche: str, days: int = 30
) -> float | None:
    """Median score among this niche's real outliers over the trailing
    window — "a typical breakout here is 9x" context for a headline
    number, so 189x reads as "21x a typical breakout" instead of a bare,
    incomparable figure. Median over a percentile like p75/p90 on purpose:
    simpler to state and defend than picking a percentile that happens to
    make a good sentence. None when the niche has no outliers in the
    window (small/quiet niche) — the caller must degrade gracefully
    rather than fabricate a comparison."""
    cutoff = datetime.now(UTC) - timedelta(days=days)
    stmt = (
        select(func.percentile_cont(0.5).within_group(OutlierScore.score))
        .select_from(OutlierScore)
        .join(Video, Video.id == OutlierScore.video_id)
        .join(Channel, Channel.id == Video.channel_id)
        .where(
            OutlierScore.method == method,
            OutlierScore.is_outlier.is_(True),
            OutlierScore.scored_at >= cutoff,
            Channel.niche == niche,
        )
    )
    return (await db.execute(stmt)).scalar_one_or_none()
