"""Milestone 1 schema.

Design principles:
- STAT_SNAPSHOTS is append-only. View counts are never overwritten — every
  refresh adds a row. This is what makes velocity metrics and age-matched
  baselines possible later.
- CHANNEL_BASELINES are stored, not computed on the fly, so every outlier
  score is auditable: score X was computed against baseline Y at time Z.
"""

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.db import Base


class Channel(Base):
    __tablename__ = "channels"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # YouTube channel id (UC...)
    title: Mapped[str] = mapped_column(String(200))
    handle: Mapped[str | None] = mapped_column(String(100))
    niche: Mapped[str] = mapped_column(String(50), index=True)
    uploads_playlist_id: Mapped[str | None] = mapped_column(String(34))
    subscriber_count: Mapped[int | None] = mapped_column(BigInteger)
    video_count: Mapped[int | None] = mapped_column(Integer)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Video(Base):
    __tablename__ = "videos"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)  # YouTube video id
    channel_id: Mapped[str] = mapped_column(ForeignKey("channels.id"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    # Roadmap M1: title alone was the only text every content-pattern feature
    # (app/patterns.py) had to work with — description/tags were fetched by
    # the YouTube API response all along (snippet part) but never parsed out
    # or stored. Text, not a capped String: descriptions run up to ~5000
    # chars and truncating would just corrupt future NLP over this field.
    description: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list] = mapped_column(JSONB, default=list)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    is_short: Mapped[bool] = mapped_column(Boolean, default=False)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class StatSnapshot(Base):
    __tablename__ = "stat_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id"))
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    view_count: Mapped[int] = mapped_column(BigInteger)
    like_count: Mapped[int | None] = mapped_column(BigInteger)
    comment_count: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (Index("ix_snapshots_video_time", "video_id", "captured_at"),)


class ChannelSnapshot(Base):
    """Roadmap M2: the channel-level analog of StatSnapshot — subscriber/
    video count over time, append-only. Channel.subscriber_count is a
    single mutable field with no history (and, before this milestone, was
    only ever set once at add-time, never refreshed — see
    app/ingest.py's refresh_channel_stats()), so "is this channel growing"
    was unanswerable. This is what makes growth-trajectory analysis
    (Creator Intelligence, roadmap M9) possible at all."""

    __tablename__ = "channel_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    channel_id: Mapped[str] = mapped_column(ForeignKey("channels.id"), index=True)
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    subscriber_count: Mapped[int | None] = mapped_column(BigInteger)
    video_count: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (Index("ix_channel_snapshots_channel_time", "channel_id", "captured_at"),)


class Topic(Base):
    """Roadmap M3 — a persisted bigram/topic entity, the seed of the
    Knowledge Graph (roadmap System 3). Global by term text, not
    niche-scoped itself: the same topic can trend in multiple niches, and
    keeping one row per term (rather than per niche+term) is what makes
    cross-niche correlation (roadmap M4, TopicTrend grouped by topic
    across niches instead of by niche across weeks) a query instead of a
    join across separate per-niche tables."""

    __tablename__ = "topics"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    term: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class TopicTrend(Base):
    """One row per (topic, niche, method, week) — video_count from
    app/patterns.py's trending_keywords(), persisted instead of recomputed
    and discarded every 6h. A topic's own row history within one niche is
    a trend chart (M3); the same rows grouped by topic across niches
    within one period_start is cross-niche correlation (M4)."""

    __tablename__ = "topic_trends"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id"), index=True)
    niche: Mapped[str] = mapped_column(String(50), index=True)
    method: Mapped[str] = mapped_column(String(30))
    period_start: Mapped[date] = mapped_column(Date)  # Monday of the week
    video_count: Mapped[int] = mapped_column(Integer)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index(
            "ix_topic_trends_lookup", "topic_id", "niche", "method", "period_start", unique=True
        ),
        Index("ix_topic_trends_niche_period", "niche", "method", "period_start"),
    )


class VideoTopic(Base):
    """Roadmap M5 — which videos actually discuss which topics: the first
    real Video->Topic edge in the Knowledge Graph (roadmap System 3).
    Populated from the same weekly trending_keywords() scan that persists
    TopicTrend rows (app/patterns.py's record_weekly_topic_trends), so a
    video only earns an edge to a topic it was actually one of the
    counted mentions for — this can never drift from what the trend
    counts themselves claim. Unique on (video_id, topic_id): a video
    either discusses a topic or it doesn't, no per-niche/method
    duplication needed here the way TopicTrend has."""

    __tablename__ = "video_topics"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id"), index=True)
    topic_id: Mapped[int] = mapped_column(ForeignKey("topics.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (Index("ix_video_topics_lookup", "video_id", "topic_id", unique=True),)


class DiscoveredVideo(Base):
    """Roadmap M8 — System 1, video-level discovery: a breakout video from
    a channel we don't track yet, found by keyword-searching videos
    directly rather than the normal per-channel refresh loop (which only
    ever sees videos from channels already in Channel). Deliberately its
    own table, not folded into Video/OutlierScore — these aren't tracked,
    refreshed, or scored by the rest of the pipeline, just a
    surfaced-once candidate list a customer can act on or dismiss.
    breakout_ratio (view_count / channel subscriber_count at discovery
    time) is a crude, self-contained signal that needs no historical
    baseline — a video already outperforming its own channel's total
    subscriber count within days of posting doesn't need a stored
    baseline to look unusual."""

    __tablename__ = "discovered_videos"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    channel_id: Mapped[str] = mapped_column(String(32))
    channel_title: Mapped[str] = mapped_column(String(200))
    niche: Mapped[str] = mapped_column(String(50), index=True)
    title: Mapped[str] = mapped_column(String(300))
    view_count: Mapped[int] = mapped_column(BigInteger)
    subscriber_count: Mapped[int] = mapped_column(BigInteger)
    breakout_ratio: Mapped[float] = mapped_column(Float)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    dismissed: Mapped[bool] = mapped_column(Boolean, default=False)

    __table_args__ = (Index("ix_discovered_videos_niche_dismissed", "niche", "dismissed"),)


class ChannelBaseline(Base):
    __tablename__ = "channel_baselines"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    channel_id: Mapped[str] = mapped_column(ForeignKey("channels.id"), index=True)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    is_short: Mapped[bool] = mapped_column(Boolean, default=False)  # separate baselines per format
    metric: Mapped[str] = mapped_column(String(20), default="views")  # "views" | "velocity"
    median_views: Mapped[float] = mapped_column(Float)  # the metric's median (views or views/day)
    mad_views: Mapped[float] = mapped_column(Float)
    sample_size: Mapped[int] = mapped_column(Integer)
    window_params: Mapped[dict] = mapped_column(JSONB, default=dict)


class OutlierScore(Base):
    __tablename__ = "outlier_scores"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id"), index=True)
    baseline_id: Mapped[int] = mapped_column(ForeignKey("channel_baselines.id"))
    scored_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    score: Mapped[float] = mapped_column(Float)  # views / baseline median
    is_outlier: Mapped[bool] = mapped_column(Boolean, index=True)
    method: Mapped[str] = mapped_column(String(30), default="median_ratio_v1")

    # Matches the row_number() over (partition by video_id, method order by
    # scored_at desc) shape every "latest score per video" query in
    # app/api.py uses — see alembic/versions/0027 for why this exists (a
    # missing index here was the actual root cause of /api/dashboard taking
    # 9-14s in production, not payload size or frontend rendering).
    __table_args__ = (
        Index("ix_outlier_scores_video_method_scored_at", "video_id", "method", scored_at.desc()),
    )


class Niche(Base):
    """A tracked niche and the config that drives automated channel discovery
    for it. Managed from /settings — adding a niche here (with keywords) is
    what replaces hand-picking @handles in seeds.yaml."""

    __tablename__ = "niches"

    slug: Mapped[str] = mapped_column(String(50), primary_key=True)  # matches Channel.niche
    discovery_keywords: Mapped[list] = mapped_column(JSONB, default=list)
    min_subscribers: Mapped[int | None] = mapped_column(Integer)  # None -> use AppSettings default
    min_videos: Mapped[int | None] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)  # inactive niches skip discovery
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_discovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_video_discovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AppSettings(Base):
    """Singleton row (id=1) holding the runtime knobs /settings can change
    without a redeploy: scheduler timing and discovery defaults."""

    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scheduler_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    refresh_interval_hours: Mapped[int] = mapped_column(Integer, default=6)
    discovery_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    discovery_interval_days: Mapped[int] = mapped_column(Integer, default=7)
    discovery_min_subscribers: Mapped[int] = mapped_column(Integer, default=10000)
    discovery_min_videos: Mapped[int] = mapped_column(Integer, default=10)
    discovery_max_new_per_niche: Mapped[int] = mapped_column(Integer, default=5)
    discovery_queries_per_niche: Mapped[int] = mapped_column(Integer, default=2)
    # Roadmap M8 — video-level discovery (search.list?type=video), separate
    # knobs from channel discovery above since it's a different quota-cost
    # shape and a different quality bar (a crude view/subscriber ratio, not
    # a subscriber-count floor).
    video_discovery_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    video_discovery_interval_days: Mapped[int] = mapped_column(Integer, default=7)
    video_discovery_max_age_days: Mapped[int] = mapped_column(Integer, default=14)
    video_discovery_min_views: Mapped[int] = mapped_column(Integer, default=1000)
    video_discovery_breakout_ratio: Mapped[float] = mapped_column(Float, default=2.0)
    video_discovery_max_per_niche: Mapped[int] = mapped_column(Integer, default=10)
    transcription_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    transcription_max_per_run: Mapped[int] = mapped_column(Integer, default=5)
    explanation_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    explanation_max_per_run: Mapped[int] = mapped_column(Integer, default=20)
    # System 7 — Reporting: event-triggered outlier alerts (app/alerts.py),
    # distinct from the always-on weekly digest. No quota cost (DB query +
    # SMTP, not a YouTube API call), so unlike discovery/transcription/
    # explanation this checks every heartbeat tick when on, no interval knob.
    alerts_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Automated posting of the daily top-outlier-per-niche Short to
    # YouTube (app/shorts.py's post_short_now, same assembly the manual
    # admin button already used) — off by default like every other
    # automated feature here. Every upload lands Private (the OAuth app
    # hasn't passed YouTube's audit yet — see app/youtube_upload.py), so
    # this is meant to run unattended with a human flipping privacy by
    # hand in YouTube Studio afterward, not a fully hands-off pipeline.
    shorts_upload_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    shorts_upload_interval_days: Mapped[int] = mapped_column(Integer, default=1)
    last_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_discovery_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_video_discovery_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_transcription_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_explanation_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_alerts_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_shorts_upload_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Subscriber(Base):
    """Newsletter lead capture — also the user record for magic-link login,
    and now the paid-plan record too. No password: LoginToken issues a
    one-time sign-in link, UserSession is what a successful click turns
    into; that same identity is enough to gate the paywalled explainer —
    Stripe just keeps `plan` in sync via webhook (see app/billing.py)."""

    __tablename__ = "subscribers"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(200))
    niche: Mapped[str | None] = mapped_column(String(50))  # preferred niche; None = all niches
    source: Mapped[str] = mapped_column(String(50), default="dashboard")
    unsubscribe_token: Mapped[str] = mapped_column(String(43), unique=True, index=True)
    subscribed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    unsubscribed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    plan: Mapped[str] = mapped_column(String(20), default="free")  # "free" | "paid"
    stripe_customer_id: Mapped[str | None] = mapped_column(String(255), unique=True, index=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(255))
    plan_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Operator-granted full access, independent of Stripe/plan — for testing
    # the paid experience without a real subscription. Toggled via
    # /admin/subscribers/{email}/admin-access, never by a webhook, so a
    # Stripe sync can't accidentally clear it. See billing.is_paid().
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    # Set once, the first time a magic-link verify succeeds for this
    # subscriber (app/auth.py's verify_login_token) — gates the one-time
    # welcome email so re-logging-in never re-sends it.
    welcomed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LoginToken(Base):
    """A one-time, short-lived magic-link token. Stored raw (not hashed) —
    unlike a session, it's dead within minutes and single-use, so the
    exposure window on a DB read is small."""

    __tablename__ = "login_tokens"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserSession(Base):
    """A logged-in session. Only the sha256 of the cookie value is stored —
    a DB read alone can't be replayed as a live session."""

    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    subscriber_id: Mapped[int] = mapped_column(ForeignKey("subscribers.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ExplainerInterest(Base):
    """One row per "Why is this breaking out?" click — the outlier explainer
    doesn't exist yet, so this is demand signal: which videos people actually
    want explained, captured before building it. subscriber_id is null for
    an anonymous click (still counts — the interest is real either way)."""

    __tablename__ = "explainer_interest"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id"), index=True)
    subscriber_id: Mapped[int | None] = mapped_column(ForeignKey("subscribers.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Transcript(Base):
    """One row per video we've attempted to transcribe — data layer for the
    future "why is this breaking out" explainer. status="unavailable"/"failed"
    (not just skipping the row) means a retry pass won't hammer the same dead
    video every run. source records which tier of the cascade succeeded."""

    __tablename__ = "transcripts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id"), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(20))  # "ok" | "unavailable" | "failed"
    source: Mapped[str | None] = mapped_column(String(30))
    # "youtube_captions" | "youtube_captions_translated" | "whisper"
    language: Mapped[str | None] = mapped_column(String(10))
    text: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(String(255))
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Explanation(Base):
    """One row per video's "why is this breaking out" explanation — generated
    lazily, the first time a signed-in user clicks "Why?" on a video with a
    ready transcript, and cached forever after (shared across every viewer,
    not per-user). status="pending" means the transcript wasn't ready yet at
    generation time (nothing to explain from); status="failed" means the
    transcript was ready but the LLM call itself errored."""

    __tablename__ = "explanations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id"), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(20))  # "ok" | "pending" | "failed"
    model: Mapped[str | None] = mapped_column(String(50))
    text: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class NicheMoodInsight(Base):
    """One row per (niche, week) — the LLM's one-sentence judgment on
    whether a niche's trending topics this week are a recurring/evergreen
    pattern or a reaction to something specific (app/digest.py's
    niche_mood). Cached per week, not per page view: the public /state
    pages get crawler/bot traffic, and an LLM call per crawl would be
    real, uncontrolled spend — this caps it at one call per niche per
    week regardless of how many times the page is hit."""

    __tablename__ = "niche_mood_insights"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    niche: Mapped[str] = mapped_column(String(50), index=True)
    period_start: Mapped[date] = mapped_column(Date)  # the Monday of the week this covers
    mood_text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("ix_niche_mood_insights_niche_period", "niche", "period_start", unique=True),
    )


class SubscriberUnlock(Base):
    """One row the first time a subscriber is granted a real explanation for
    a video — the actual free-tier entitlement ledger (app/billing.py).
    Deliberately separate from ExplainerInterest: that's a pure demand-signal
    click log, inserted before we know whether an answer exists yet, so it
    can't tell "first time seeing an already-cached video" apart from a
    genuine repeat view. This table can."""

    __tablename__ = "subscriber_unlocks"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    subscriber_id: Mapped[int] = mapped_column(ForeignKey("subscribers.id"), index=True)
    video_id: Mapped[str] = mapped_column(ForeignKey("videos.id"), index=True)
    unlocked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("ix_subscriber_unlocks_sub_video", "subscriber_id", "video_id", unique=True),
    )


class AlertSubscription(Base):
    """System 7 — Reporting: a subscriber's standing "notify me when X
    happens" rule, distinct from the existing weekly digest (which is a
    fixed-cadence periodic email everyone on a niche gets, see
    app/subscribers.py). This is event-triggered — email fires the first
    time a real check (app/alerts.py's check_and_send_alerts) finds a new
    outlier in `niche` scoring at or above `min_score` since
    last_checked_at, then last_checked_at advances so the same video
    never re-fires the same alert twice."""

    __tablename__ = "alert_subscriptions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    subscriber_id: Mapped[int] = mapped_column(ForeignKey("subscribers.id"), index=True)
    niche: Mapped[str] = mapped_column(String(50), index=True)
    method: Mapped[str] = mapped_column(String(30), default="velocity_v1")
    min_score: Mapped[float] = mapped_column(Float, default=5.0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index(
            "ix_alert_subscriptions_lookup", "subscriber_id", "niche", "method", unique=True
        ),
    )


class AssistantUsage(Base):
    """One row per Assistant question (app/assistant.py's answer_question,
    not per OpenAI call — a tool-calling question can be 2+ real API
    calls, this logs the summed cost of the whole question). cost_usd is
    computed from OpenAI's actual reported token usage, not an estimate.
    Append-only, same shape as StatSnapshot/SubscriberUnlock — the
    running "how much has this subscriber spent this month" figure
    (app/assistant_credit.py) is a SUM over this table since
    period-start, not a separately maintained counter, so it can never
    drift from what was actually logged."""

    __tablename__ = "assistant_usage"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    subscriber_id: Mapped[int] = mapped_column(ForeignKey("subscribers.id"), index=True)
    model: Mapped[str] = mapped_column(String(50))
    prompt_tokens: Mapped[int] = mapped_column(Integer)
    completion_tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[float] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (Index("ix_assistant_usage_sub_time", "subscriber_id", "created_at"),)


class WatchlistEntry(Base):
    """Paid feature: a subscriber's personally-curated list of channels to
    track, on top of (not instead of) niche-based discovery — the direct
    answer to "I searched a competitor and we don't track them." Capped
    at MAX_WATCHLIST_SIZE per subscriber (app/watchlist.py). channels is
    a shared resource, not per-user: if a channel is already tracked
    (niche discovery, another subscriber's watchlist, manual admin add),
    adding it here just links to the existing row — no new YouTube API
    cost. Only a genuinely new channel triggers a real (cheap, one-time)
    resolve + seed refresh."""

    __tablename__ = "watchlist_entries"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    subscriber_id: Mapped[int] = mapped_column(ForeignKey("subscribers.id"), index=True)
    channel_id: Mapped[str] = mapped_column(ForeignKey("channels.id"), index=True)
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        Index("ix_watchlist_entries_sub_channel", "subscriber_id", "channel_id", unique=True),
    )


class LongformScript(Base):
    """Singleton row (id=1) holding an operator-edited override of the
    long-form video script (app/longform.py, normally seeded from
    scripts/longform/*.yaml). Stored in Postgres, not written back to the
    container filesystem, since Railway's filesystem is ephemeral and a
    file edit would vanish on the next deploy. yaml_text is None until an
    operator saves an edit through /admin/longform — None means "use the
    seed file as-is."""

    __tablename__ = "longform_scripts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    yaml_text: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PushSubscription(Base):
    """A subscriber's registered browser/device for web push (app/push.py),
    created via PushManager.subscribe() client-side and posted to
    POST /push/subscribe. A subscriber can have several (one per
    device/browser they've enabled notifications on) — this is not a
    singleton. endpoint is the push service URL the subscription is
    delivered through (unique per registration); p256dh/auth are the
    encryption keys pywebpush needs to encrypt the payload for that
    endpoint. Rows are deleted on unsubscribe or when the push service
    reports the endpoint as gone (410/404) — see app/push.py."""

    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    subscriber_id: Mapped[int] = mapped_column(ForeignKey("subscribers.id"), index=True)
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(String(255))
    auth: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
