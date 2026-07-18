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

import asyncio
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models import Channel, OutlierScore, Topic, TopicTrend, Transcript, Video, VideoTopic

# OutlierScore is append-only (a new row every scheduler run, never
# updated in place) — a "latest score per video" query with no recency
# bound gets slower every day forever as history accumulates, regardless
# of indexing (see app/api.py's identical SCORE_RANKING_LOOKBACK_DAYS and
# its docstring for the measured evidence — this is the same fix applied
# here since title_pattern_stats runs this exact pattern unconditionally,
# twice, on every dashboard load, with no cache of its own). 30 days
# comfortably covers the default 6h refresh_interval_hours.
SCORE_RANKING_LOOKBACK_DAYS = 30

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


async def title_pattern_stats(
    db: AsyncSession, method: str, niche: str | None = None, channel_id: str | None = None
) -> dict:
    """Latest-per-video title, joined to whether that video is currently
    flagged an outlier for `method` — compares pattern rates between the
    two groups. channel_id (roadmap M7) reuses this exact same comparison
    at a different grain — "what works for this channel specifically"
    instead of the whole niche — by adding one more filter, not new
    logic; sample sizes will naturally run smaller per-channel than
    per-niche, which is why the caller (the dashboard's channel insights
    modal) has its own low-sample guard rather than this function
    fabricating a floor."""
    score_cutoff = datetime.now(UTC) - timedelta(days=SCORE_RANKING_LOOKBACK_DAYS)
    latest = (
        select(OutlierScore)
        .distinct(OutlierScore.video_id)
        .where(OutlierScore.method == method, OutlierScore.scored_at > score_cutoff)
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest)
    stmt = select(Video.title, score.is_outlier).join(score, score.video_id == Video.id)
    if niche is not None:
        stmt = stmt.join(Channel, Channel.id == Video.channel_id).where(Channel.niche == niche)
    if channel_id is not None:
        stmt = stmt.where(Video.channel_id == channel_id)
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


async def _topic_video_matches(
    db: AsyncSession, method: str, niche: str | None, days: int, days_end: int
) -> dict[str, set[str]]:
    """The scan behind trending_keywords(), returning the raw term -> set
    of video ids that actually mentioned it rather than just aggregate
    counts. Split out so trending_keywords()'s counts and
    record_weekly_topic_trends()'s Video->Topic edges (roadmap M5) are
    always built from the exact same pass — a video can never get an edge
    to a topic count it didn't actually contribute to."""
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
        select(Transcript.video_id, Transcript.text)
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
    rows = (await db.execute(stmt)).all()

    term_videos: dict[str, set[str]] = defaultdict(set)
    for video_id, text in rows:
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
        for bigram in bigrams:
            term_videos[bigram].add(video_id)
    return term_videos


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
    says something.

    days/days_end bound the window as [now - days, now - days_end) — the
    defaults (7, 0) give "the trailing week"; (14, 7) gives "the week
    before that," letting a caller compare two periods (see
    app/digest.py's niche_mood, which needs this-week-vs-last-week)
    without a different query shape."""
    term_videos = await _topic_video_matches(db, method, niche, days, days_end)
    # sorted() on dict items, stable, ties in original scan order — matches
    # Counter.most_common()'s own behavior exactly (this used to run on a
    # Counter directly; now the counts come from set sizes instead).
    ranked = sorted(term_videos.items(), key=lambda kv: len(kv[1]), reverse=True)
    return [
        {"term": term, "video_count": len(videos)}
        for term, videos in ranked
        if len(videos) >= MIN_KEYWORD_VIDEO_COUNT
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


# ---------- topic persistence (roadmap M3/M4) ----------
# trending_keywords() above is a live, ephemeral read — recomputed from raw
# transcript text on every 6h cache miss, discarded immediately after. This
# section turns that same output into a persisted entity (Topic) with its
# own weekly history (TopicTrend), which is what makes a per-topic trend
# chart (M3) and cross-niche correlation (M4) possible at all. Deliberately
# a separate concern from trending_keywords() itself, which stays exactly
# what it was: the live "what's trending right now" read.

# Serializes per-(niche, method) persistence — same reasoning as
# app/digest.py's _mood_locks: without this, concurrent requests for an
# uncached week would each try to write the same week's rows independently.
_topic_trend_locks: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)


def _week_start(today: date | None = None) -> date:
    """Duplicated from app/digest.py rather than imported — digest.py
    already imports trending_keywords from this module, so importing the
    other direction would be circular. Two lines; not worth restructuring
    either module's imports to share it."""
    today = today or datetime.now(UTC).date()
    return today - timedelta(days=today.weekday())  # Monday of this week


async def _get_or_create_topic(db: AsyncSession, term: str) -> int:
    stmt = pg_insert(Topic).values(term=term)
    stmt = stmt.on_conflict_do_update(index_elements=["term"], set_={"term": stmt.excluded.term})
    stmt = stmt.returning(Topic.id)
    return (await db.execute(stmt)).scalar_one()


async def record_weekly_topic_trends(
    db: AsyncSession, niche: str, method: str, keywords: list[dict]
) -> None:
    """Persists this week's already-computed trending_keywords() result as
    TopicTrend rows, and — roadmap M5 — the Video->Topic edges (which
    specific videos earned each term) alongside it. Idempotent and cheap
    on repeat calls within the same week: the existence check below turns
    every call after the first one that week into a single indexed
    SELECT, not a rewrite — safe to call on every dashboard cache
    refresh, the same way app/digest.py's niche_mood() is. Takes the
    keyword list as a parameter instead of recomputing it, since every
    real caller (the dashboard's own keyword_trends computation) already
    has it in hand — the video-level matches behind M5's edges are the
    one thing not already in hand, so those get a dedicated (rare —
    gated by the same once-per-week check) rescan below."""
    if not keywords:
        return
    period_start = _week_start()
    exists = await db.execute(
        select(TopicTrend.id)
        .where(
            TopicTrend.niche == niche,
            TopicTrend.method == method,
            TopicTrend.period_start == period_start,
        )
        .limit(1)
    )
    if exists.scalar_one_or_none() is not None:
        return

    async with _topic_trend_locks[(niche, method)]:
        exists = await db.execute(
            select(TopicTrend.id)
            .where(
                TopicTrend.niche == niche,
                TopicTrend.method == method,
                TopicTrend.period_start == period_start,
            )
            .limit(1)
        )
        if exists.scalar_one_or_none() is not None:
            return
        term_videos = await _topic_video_matches(db, method, niche, days=7, days_end=0)
        for kw in keywords:
            topic_id = await _get_or_create_topic(db, kw["term"])
            db.add(
                TopicTrend(
                    topic_id=topic_id,
                    niche=niche,
                    method=method,
                    period_start=period_start,
                    video_count=kw["video_count"],
                )
            )
            for video_id in term_videos.get(kw["term"], ()):
                edge_stmt = pg_insert(VideoTopic).values(video_id=video_id, topic_id=topic_id)
                edge_stmt = edge_stmt.on_conflict_do_nothing(
                    index_elements=[VideoTopic.video_id, VideoTopic.topic_id]
                )
                await db.execute(edge_stmt)
        await db.commit()


async def topic_trend_histories(
    db: AsyncSession, niche: str, method: str, terms: list[str], weeks: int = 8
) -> dict[str, list[dict]]:
    """Batched trend-history lookup for several topics at once (one query,
    not one per topic) — built for enriching a keyword_trends list with a
    sparkline's worth of history each. Returns only what's actually been
    recorded since M3 shipped; a topic's history will be short (or empty)
    until enough weekly snapshots accumulate — there's no retroactive
    backfill of weeks before this feature existed, same limitation as
    roadmap M2's channel-growth history."""
    if not terms:
        return {}
    cutoff = _week_start() - timedelta(weeks=weeks - 1)
    stmt = (
        select(Topic.term, TopicTrend.period_start, TopicTrend.video_count)
        .join(TopicTrend, TopicTrend.topic_id == Topic.id)
        .where(
            Topic.term.in_(terms),
            TopicTrend.niche == niche,
            TopicTrend.method == method,
            TopicTrend.period_start >= cutoff,
        )
        .order_by(TopicTrend.period_start)
    )
    rows = (await db.execute(stmt)).all()
    result: dict[str, list[dict]] = defaultdict(list)
    for term, period_start, video_count in rows:
        result[term].append({"period_start": period_start.isoformat(), "video_count": video_count})
    return dict(result)


async def cross_niche_topics(
    db: AsyncSession, method: str = "velocity_v1", min_niches: int = 2, limit: int = 10
) -> list[dict]:
    """Topics trending in >= min_niches distinct niches this week — a
    stronger, more actionable signal than any single niche's own trending
    list (roadmap M4). A direct query over TopicTrend (M3), grouped by
    topic across niches within one period_start instead of by niche across
    weeks — the same persisted data serving a second purpose, not a
    separate collection pass. Empty until enough niches have had a
    dashboard/state-page visit this week to trigger M3's persistence for
    each of them — there's no dedicated background job forcing this."""
    period_start = _week_start()
    stmt = (
        select(
            Topic.term,
            func.count(func.distinct(TopicTrend.niche)).label("niche_count"),
            func.array_agg(func.distinct(TopicTrend.niche)).label("niches"),
            func.sum(TopicTrend.video_count).label("total_video_count"),
        )
        .join(TopicTrend, TopicTrend.topic_id == Topic.id)
        .where(TopicTrend.method == method, TopicTrend.period_start == period_start)
        .group_by(Topic.id, Topic.term)
        .having(func.count(func.distinct(TopicTrend.niche)) >= min_niches)
        .order_by(
            func.count(func.distinct(TopicTrend.niche)).desc(),
            func.sum(TopicTrend.video_count).desc(),
        )
        .limit(limit)
    )
    rows = (await db.execute(stmt)).all()
    return [
        {
            "term": r.term,
            "niche_count": r.niche_count,
            "niches": sorted(r.niches),
            "total_video_count": r.total_video_count,
        }
        for r in rows
    ]


async def similar_channels(db: AsyncSession, channel_id: str, limit: int = 5) -> list[dict]:
    """Roadmap M5 — crude Knowledge Graph channel similarity: shared niche
    plus real topic overlap via the Video->Topic edges above, not a
    learned embedding. Deliberately simple — a couple of indexed
    junction-table queries answer "channels like this one" fine at this
    scale; reaching for a vector DB or a graph database here would be
    solving a scale problem this product doesn't have yet (see the
    roadmap's System 3 note). Ranked same-niche first, then by shared
    topic count — a same-niche channel with zero measured topic overlap
    still outranks a different-niche channel with some, since niche is
    the stronger prior when topic history is this new."""
    source = (
        await db.execute(select(Channel).where(Channel.id == channel_id))
    ).scalar_one_or_none()
    if source is None:
        return []

    topic_ids_stmt = (
        select(VideoTopic.topic_id)
        .join(Video, Video.id == VideoTopic.video_id)
        .where(Video.channel_id == channel_id)
        .distinct()
    )
    topic_ids = (await db.execute(topic_ids_stmt)).scalars().all()

    shared_topics_by_channel: dict[str, list[str]] = defaultdict(list)
    if topic_ids:
        rows = (
            await db.execute(
                select(Video.channel_id, Topic.term)
                .join(VideoTopic, VideoTopic.video_id == Video.id)
                .join(Topic, Topic.id == VideoTopic.topic_id)
                .where(VideoTopic.topic_id.in_(topic_ids), Video.channel_id != channel_id)
                .distinct()
            )
        ).all()
        for cid, term in rows:
            shared_topics_by_channel[cid].append(term)

    niche_stmt = select(Channel.id).where(Channel.niche == source.niche, Channel.id != channel_id)
    niche_channel_ids = (await db.execute(niche_stmt)).scalars().all()

    candidate_ids = set(shared_topics_by_channel) | set(niche_channel_ids)
    if not candidate_ids:
        return []

    channel_stmt = select(Channel).where(Channel.id.in_(candidate_ids))
    channel_rows = (await db.execute(channel_stmt)).scalars().all()

    results = [
        {
            "id": c.id,
            "title": c.title,
            "niche": c.niche,
            "same_niche": c.niche == source.niche,
            "shared_topics": sorted(set(shared_topics_by_channel.get(c.id, []))),
            "shared_topic_count": len(set(shared_topics_by_channel.get(c.id, []))),
        }
        for c in channel_rows
    ]
    results.sort(key=lambda r: (r["same_niche"], r["shared_topic_count"]), reverse=True)
    return results[:limit]
