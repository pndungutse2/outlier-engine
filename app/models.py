"""Milestone 1 schema.

Design principles:
- STAT_SNAPSHOTS is append-only. View counts are never overwritten — every
  refresh adds a row. This is what makes velocity metrics and age-matched
  baselines possible later.
- CHANNEL_BASELINES are stored, not computed on the fly, so every outlier
  score is auditable: score X was computed against baseline Y at time Z.
"""

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String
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


class ChannelBaseline(Base):
    __tablename__ = "channel_baselines"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    channel_id: Mapped[str] = mapped_column(ForeignKey("channels.id"), index=True)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    is_short: Mapped[bool] = mapped_column(Boolean, default=False)  # separate baselines per format
    metric: Mapped[str] = mapped_column(String(20), default="views")  # "views" | "velocity"
    median_views: Mapped[float] = mapped_column(Float)  # holds the metric's median (views or views/day)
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
