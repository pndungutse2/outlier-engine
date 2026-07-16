"""Admin API backing /settings — manage tracked niches and runtime knobs
(scheduler timing, discovery thresholds) from the browser instead of editing
seeds.yaml/config.py and redeploying. HTTP Basic Auth like /jobs/*.
"""

import csv
import io
import shutil
from datetime import UTC, datetime
from pathlib import Path

import yaml
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

import app.api as api_module
import app.transcribe as transcribe_module
from app.admin_auth import require_admin
from app.auth import ONLINE_THRESHOLD
from app.config import settings
from app.db import get_db
from app.discovery import discover_breakout_videos, discover_channels
from app.explain import backfill_explanations
from app.ingest import channel_values
from app.instagram import InstagramNotConfigured, InstagramPublishError, publish_carousel
from app.longform import (
    LongformAssemblyError,
    LongformDataUnavailable,
    LongformNarrationRequired,
    render_longform_page,
    render_longform_video,
    validate_script,
)
from app.models import (
    AppSettings,
    Channel,
    DiscoveredVideo,
    ExplainerInterest,
    Explanation,
    LongformScript,
    Niche,
    Subscriber,
    Transcript,
    Video,
)
from app.shorts import NoOutliersToPost, ShortsAssemblyError, post_short_now, render_short_video
from app.social import (
    build_social_caption,
    carousel_slides,
    render_follow_card,
    render_overview_card,
    render_share_card,
    render_social_caption_page,
    top_outlier_per_niche,
)
from app.subscribers import digest as build_digest
from app.subscribers import list_subscribers
from app.transcribe import backfill_transcripts
from app.video_download import download_video
from app.youtube import YouTubeClient
from app.youtube_upload import (
    YouTubeNotConfigured,
    YouTubeUploadError,
    is_configured,
    upload_short,
)

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


async def get_app_settings(db: AsyncSession) -> AppSettings:
    row = (await db.execute(select(AppSettings).where(AppSettings.id == 1))).scalar_one_or_none()
    if row is None:
        row = AppSettings(id=1)
        db.add(row)
        await db.commit()
        await db.refresh(row)
    return row


def _settings_dict(s: AppSettings) -> dict:
    return {c.name: getattr(s, c.name) for c in AppSettings.__table__.columns if c.name != "id"}


def _niche_dict(n: Niche, channel_count: int = 0) -> dict:
    return {
        "slug": n.slug,
        "discovery_keywords": n.discovery_keywords,
        "min_subscribers": n.min_subscribers,
        "min_videos": n.min_videos,
        "active": n.active,
        "channel_count": channel_count,
        "last_discovered_at": n.last_discovered_at.isoformat() if n.last_discovered_at else None,
        "last_video_discovered_at": (
            n.last_video_discovered_at.isoformat() if n.last_video_discovered_at else None
        ),
    }


class SettingsIn(BaseModel):
    scheduler_enabled: bool | None = None
    refresh_interval_hours: int | None = Field(default=None, ge=1, le=168)
    discovery_enabled: bool | None = None
    discovery_interval_days: int | None = Field(default=None, ge=1, le=90)
    discovery_min_subscribers: int | None = Field(default=None, ge=0)
    discovery_min_videos: int | None = Field(default=None, ge=0)
    discovery_max_new_per_niche: int | None = Field(default=None, ge=0, le=50)
    discovery_queries_per_niche: int | None = Field(default=None, ge=0, le=10)
    video_discovery_enabled: bool | None = None
    video_discovery_interval_days: int | None = Field(default=None, ge=1, le=90)
    video_discovery_max_age_days: int | None = Field(default=None, ge=1, le=90)
    video_discovery_min_views: int | None = Field(default=None, ge=0)
    video_discovery_breakout_ratio: float | None = Field(default=None, ge=0)
    video_discovery_max_per_niche: int | None = Field(default=None, ge=0, le=50)
    transcription_enabled: bool | None = None
    transcription_max_per_run: int | None = Field(default=None, ge=0, le=50)
    explanation_enabled: bool | None = None
    explanation_max_per_run: int | None = Field(default=None, ge=0, le=100)
    alerts_enabled: bool | None = None
    shorts_upload_enabled: bool | None = None
    shorts_upload_interval_days: int | None = Field(default=None, ge=1, le=30)


@router.get("/settings")
async def read_settings(db: AsyncSession = Depends(get_db)):
    return _settings_dict(await get_app_settings(db))


@router.put("/settings")
async def write_settings(body: SettingsIn, db: AsyncSession = Depends(get_db)):
    s = await get_app_settings(db)
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(s, k, v)
    s.updated_at = datetime.now(UTC)
    await db.commit()
    return _settings_dict(s)


class NicheIn(BaseModel):
    discovery_keywords: list[str] = []
    min_subscribers: int | None = Field(default=None, ge=0)
    min_videos: int | None = Field(default=None, ge=0)
    active: bool = True


@router.get("/niches")
async def list_niches(db: AsyncSession = Depends(get_db)):
    niches = (await db.execute(select(Niche))).scalars().all()
    count_stmt = select(Channel.niche, func.count()).group_by(Channel.niche)
    counts = dict((await db.execute(count_stmt)).all())
    return [_niche_dict(n, counts.get(n.slug, 0)) for n in niches]


@router.post("/niches/{slug}")
async def upsert_niche(slug: str, body: NicheIn, db: AsyncSession = Depends(get_db)):
    """Create or fully replace a niche's discovery config."""
    n = await db.get(Niche, slug)
    if n is None:
        n = Niche(slug=slug)
        db.add(n)
    n.discovery_keywords = body.discovery_keywords
    n.min_subscribers = body.min_subscribers
    n.min_videos = body.min_videos
    n.active = body.active
    await db.commit()
    count = (
        await db.execute(select(func.count()).select_from(Channel).where(Channel.niche == slug))
    ).scalar_one()
    return _niche_dict(n, count)


@router.delete("/niches/{slug}")
async def delete_niche(slug: str, db: AsyncSession = Depends(get_db)):
    """Removes the niche's discovery config only — already-tracked channels
    (and their videos/scores) are left alone, just no longer auto-grown."""
    n = await db.get(Niche, slug)
    if n is None:
        raise HTTPException(404, "niche not found")
    await db.delete(n)
    await db.commit()
    return {"deleted": slug}


@router.post("/niches/{slug}/discover")
async def run_niche_discovery(slug: str, db: AsyncSession = Depends(get_db)):
    n = await db.get(Niche, slug)
    if n is None:
        raise HTTPException(404, "niche not found")
    cfg = await get_app_settings(db)
    yt = YouTubeClient()
    try:
        return await discover_channels(db, yt, n, cfg)
    finally:
        await yt.close()


@router.post("/niches/{slug}/discover-videos")
async def run_niche_video_discovery(slug: str, db: AsyncSession = Depends(get_db)):
    """Roadmap M8: manual per-niche trigger for video-level discovery —
    same underlying call the scheduler makes when
    app_settings.video_discovery_enabled is on."""
    n = await db.get(Niche, slug)
    if n is None:
        raise HTTPException(404, "niche not found")
    cfg = await get_app_settings(db)
    yt = YouTubeClient()
    try:
        return await discover_breakout_videos(db, yt, n, cfg)
    finally:
        await yt.close()


def _discovered_video_dict(d: DiscoveredVideo) -> dict:
    return {
        "video_id": d.video_id,
        "channel_id": d.channel_id,
        "channel_title": d.channel_title,
        "niche": d.niche,
        "title": d.title,
        "view_count": d.view_count,
        "subscriber_count": d.subscriber_count,
        "breakout_ratio": round(d.breakout_ratio, 2),
        "published_at": d.published_at.isoformat(),
        "discovered_at": d.discovered_at.isoformat() if d.discovered_at else None,
        "dismissed": d.dismissed,
    }


@router.get("/discovered-videos")
async def list_discovered_videos(
    niche: str | None = None, include_dismissed: bool = False, db: AsyncSession = Depends(get_db)
):
    """Roadmap M8: the operator view of every surfaced candidate,
    dismissed or not — the public GET /api/discovered-videos (app/api.py)
    is the customer-facing, non-dismissed-only version of this same
    table."""
    stmt = select(DiscoveredVideo).order_by(DiscoveredVideo.breakout_ratio.desc())
    if niche is not None:
        stmt = stmt.where(DiscoveredVideo.niche == niche)
    if not include_dismissed:
        stmt = stmt.where(DiscoveredVideo.dismissed.is_(False))
    rows = (await db.execute(stmt)).scalars().all()
    return [_discovered_video_dict(d) for d in rows]


@router.post("/discovered-videos/{video_id}/dismiss")
async def dismiss_discovered_video(video_id: str, db: AsyncSession = Depends(get_db)):
    """Marks a surfaced candidate as reviewed/not-relevant so it stops
    showing up on the public dashboard's alert card. Rediscovering the
    same video on a later pass does not un-dismiss it (see
    discover_breakout_videos' update_values, which never touches
    `dismissed`)."""
    d = (
        await db.execute(select(DiscoveredVideo).where(DiscoveredVideo.video_id == video_id))
    ).scalar_one_or_none()
    if d is None:
        raise HTTPException(404, f"no discovered video with id {video_id!r}")
    d.dismissed = True
    await db.commit()
    return {"video_id": video_id, "dismissed": True}


class AddChannelIn(BaseModel):
    handle: str
    niche: str


@router.post("/channels")
async def add_channel(body: AddChannelIn, db: AsyncSession = Depends(get_db)):
    """Manually add one channel by @handle — for known channels that discovery
    keyword search doesn't surface well."""
    yt = YouTubeClient()
    try:
        items = await yt.channels_by_handles([body.handle])
    finally:
        await yt.close()
    if not items:
        raise HTTPException(404, f"'{body.handle}' did not resolve on YouTube")
    values = channel_values(items[0], body.niche)
    stmt = pg_insert(Channel).values(**values)
    stmt = stmt.on_conflict_do_update(index_elements=[Channel.id], set_=values)
    await db.execute(stmt)
    await db.commit()
    return {"added": values["id"], "title": values["title"], "niche": body.niche}


@router.get("/subscribers")
async def read_subscribers(db: AsyncSession = Depends(get_db)):
    """Active subscriber list + a per-niche breakdown + who's online right
    now, for the /settings page. "Online" means their browser checked in
    (via /auth/me, on the same ~30s cadence as the dashboard's own poll —
    see get_current_subscriber) within ONLINE_THRESHOLD."""
    subs = await list_subscribers(db)
    now = datetime.now(UTC)
    by_niche: dict[str, int] = {}
    online_now = 0
    subscriber_rows = []
    for s in subs:
        key = s.niche or "all"
        by_niche[key] = by_niche.get(key, 0) + 1
        online = bool(s.last_seen_at and (now - s.last_seen_at) <= ONLINE_THRESHOLD)
        online_now += int(online)
        subscriber_rows.append({
            "email": s.email,
            "name": s.name,
            "niche": s.niche,
            "source": s.source,
            "subscribed_at": s.subscribed_at.isoformat() if s.subscribed_at else None,
            "last_seen_at": s.last_seen_at.isoformat() if s.last_seen_at else None,
            "online": online,
        })
    return {
        "total": len(subs),
        "online_now": online_now,
        "online_threshold_seconds": int(ONLINE_THRESHOLD.total_seconds()),
        "by_niche": by_niche,
        "subscribers": subscriber_rows,
    }


class AdminAccessIn(BaseModel):
    is_admin: bool = True


@router.post("/subscribers/{email}/admin-access")
async def set_subscriber_admin_access(
    email: str, body: AdminAccessIn, db: AsyncSession = Depends(get_db)
):
    """Grants (or revokes) full paid-tier access to a subscriber regardless
    of Stripe/plan — for testing the paid dashboard experience without a
    real subscription. See Subscriber.is_admin and billing.is_paid(). The
    subscriber still logs in the normal way (magic link); this only changes
    what /auth/me reports back to them once they do."""
    sub = (
        await db.execute(select(Subscriber).where(Subscriber.email == email))
    ).scalar_one_or_none()
    if sub is None:
        raise HTTPException(404, f"no subscriber with email {email!r}")
    sub.is_admin = body.is_admin
    await db.commit()
    return {"email": sub.email, "is_admin": sub.is_admin, "plan": sub.plan}


@router.get("/subscribers.csv")
async def export_subscribers_csv(db: AsyncSession = Depends(get_db)):
    """CSV export — for pasting the list into Mailchimp/ConvertKit/etc. until
    real email sending is wired up (see app/subscribers.py)."""
    subs = await list_subscribers(db)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["email", "name", "niche", "source", "subscribed_at"])
    for s in subs:
        subscribed_at = s.subscribed_at.isoformat() if s.subscribed_at else ""
        w.writerow([s.email, s.name or "", s.niche or "all", s.source, subscribed_at])
    buf.seek(0)
    return StreamingResponse(
        buf, media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=subscribers.csv"},
    )


@router.get("/newsletter/digest")
async def newsletter_digest(niche: str | None = None, db: AsyncSession = Depends(get_db)):
    """This week's top outliers for a niche (or all) — the raw material for a
    manual newsletter send. No email goes out from here."""
    return {"niche": niche, "items": await build_digest(db, niche)}


@router.get("/social-caption", response_class=HTMLResponse)
async def social_caption_page(db: AsyncSession = Depends(get_db)):
    """Today's #1 current outlier per tracked niche, formatted as one
    ready-to-paste Instagram caption. Purely a manual copy source — nothing
    here posts anywhere on its own."""
    items = await top_outlier_per_niche(db)
    caption = build_social_caption(items)
    return render_social_caption_page(caption, items)


@router.get("/social-caption/card.png")
async def social_caption_card(
    niche: str | None = None,
    slide: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """One slide of the Instagram carousel, rendered as a 1080x1080 PNG.
    slide=follow needs no data; slide=overview (also the default, no
    params) is the cover; niche=<slug> is that niche's own card. Every
    slide is regenerated on each request (cheap: a few ImageDraw calls,
    no LLM/network work) rather than cached, so it's never stale between
    posts."""
    if slide == "follow":
        return Response(content=render_follow_card(), media_type="image/png")
    items = await top_outlier_per_niche(db)
    if niche is not None:
        match = next((i for i in items if i["niche"] == niche), None)
        if match is None:
            raise HTTPException(404, f"no current outlier for niche {niche!r}")
        return Response(content=render_share_card(match), media_type="image/png")
    if not items:
        raise HTTPException(404, "no current outliers to render")
    return Response(content=render_overview_card(items), media_type="image/png")


# Instagram's servers fetch card images themselves (they don't accept
# uploads) — has to be the public, unauthenticated route (app/api.py's
# /social/card.png), not this admin-only one HTTP Basic Auth guards.
_PUBLIC_CARD_BASE = "https://app.onavani.com/social/card.png"


@router.post("/social-caption/post")
async def social_caption_post(db: AsyncSession = Depends(get_db)):
    """Publishes today's carousel (same slides /social-caption previews) to
    Instagram right now. Synchronous and irreversible — the frontend button
    confirms before calling this; nothing here retries or schedules, one
    click is one post."""
    items = await top_outlier_per_niche(db)
    if not items:
        raise HTTPException(404, "no current outliers to post")
    slides = carousel_slides(items)
    caption = build_social_caption(items)

    def _slide_url(s: dict) -> str:
        if s["key"] == "follow":
            return f"{_PUBLIC_CARD_BASE}?slide=follow"
        if s["key"] == "overview":
            return _PUBLIC_CARD_BASE
        return f"{_PUBLIC_CARD_BASE}?niche={s['niche']}"

    image_urls = [_slide_url(s) for s in slides]
    try:
        result = await publish_carousel(image_urls, caption)
    except InstagramNotConfigured as e:
        raise HTTPException(503, str(e)) from None
    except InstagramPublishError as e:
        raise HTTPException(502, f"Instagram publish failed: {e}") from None
    return {"ok": True, **result}


@router.get("/social-caption/short.mp4")
async def social_caption_short_preview(db: AsyncSession = Depends(get_db)):
    """The exact video POST /social-caption/post-short would upload — as a
    plain download/inline-playable response, with no YouTube call at all.
    Lets the operator actually watch it before it ever leaves this server,
    not just before or after the fact. Regenerated fresh per request, same
    as the card images — cheap enough (a few ImageDraw calls + a short
    ffmpeg encode) that caching isn't worth the staleness risk."""
    items = await top_outlier_per_niche(db)
    if not items:
        raise HTTPException(404, "no current outliers to render")
    slides = carousel_slides(items)
    try:
        video_bytes = await render_short_video(db, slides, items)
    except ShortsAssemblyError as e:
        raise HTTPException(500, f"video assembly failed: {e}") from None
    return Response(
        content=video_bytes,
        media_type="video/mp4",
        headers={"Content-Disposition": 'inline; filename="outlier-short-preview.mp4"'},
    )


@router.post("/social-caption/post-short")
async def social_caption_post_short(db: AsyncSession = Depends(get_db)):
    """Assembles today's carousel slides into a silent vertical slideshow
    (app/shorts.py) and uploads it to YouTube as a Short. Slower than the
    Instagram post (ffmpeg encode + upload, not just API calls) — the
    frontend shows a "Posting…" state for the whole synchronous call,
    same one-click-one-post shape as the manual trigger. See
    app/shorts.py's post_short_now — same function the scheduler and
    /jobs/post-short call, so all three stay in sync."""
    if not is_configured():
        raise HTTPException(
            503,
            "YOUTUBE_OAUTH_CLIENT_ID, YOUTUBE_OAUTH_CLIENT_SECRET, and "
            "YOUTUBE_OAUTH_REFRESH_TOKEN must all be set",
        )
    try:
        result = await post_short_now(db)
    except NoOutliersToPost:
        raise HTTPException(404, "no current outliers to post") from None
    except ShortsAssemblyError as e:
        raise HTTPException(500, f"video assembly failed: {e}") from None
    except YouTubeNotConfigured as e:
        raise HTTPException(503, str(e)) from None
    except YouTubeUploadError as e:
        raise HTTPException(502, f"YouTube upload failed: {e}") from None
    return {"ok": True, **result}


_LONGFORM_SEED_SCRIPT = Path("scripts/longform/fewer-followers.yaml")


def _longform_seed_yaml_text() -> str:
    return _LONGFORM_SEED_SCRIPT.read_text(encoding="utf-8")


async def _get_longform_script_row(db: AsyncSession) -> LongformScript:
    row = await db.get(LongformScript, 1)
    if row is None:
        row = LongformScript(id=1, yaml_text=None)
        db.add(row)
        await db.commit()
        await db.refresh(row)
    return row


async def _load_longform_yaml_text(db: AsyncSession) -> str:
    """The operator-edited override (Postgres, survives redeploys) if one
    has been saved through /admin/longform, otherwise the seed file baked
    into the image."""
    row = await _get_longform_script_row(db)
    return row.yaml_text if row.yaml_text is not None else _longform_seed_yaml_text()


async def _load_longform_script(db: AsyncSession) -> dict:
    return yaml.safe_load(await _load_longform_yaml_text(db))


class LongformScriptIn(BaseModel):
    yaml: str


@router.get("/longform/script")
async def longform_script_get(db: AsyncSession = Depends(get_db)):
    """Raw YAML text for the /admin/longform editor — the saved override
    if one exists, otherwise the seed file, so the editor always starts
    from what would actually render right now."""
    row = await _get_longform_script_row(db)
    is_default = row.yaml_text is None
    return {
        "yaml": row.yaml_text if not is_default else _longform_seed_yaml_text(),
        "is_default": is_default,
    }


@router.put("/longform/script")
async def longform_script_put(body: LongformScriptIn, db: AsyncSession = Depends(get_db)):
    """Validates and saves an edited script. Rejects anything
    validate_script objects to (unknown visual type, missing field, a
    placeholder a real render would KeyError on) before it's ever saved,
    since the alternative is finding out an hour into a real TTS render."""
    try:
        parsed = yaml.safe_load(body.yaml)
        validate_script(parsed)
    except yaml.YAMLError as e:
        raise HTTPException(400, f"invalid YAML: {e}") from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    row = await _get_longform_script_row(db)
    row.yaml_text = body.yaml
    row.updated_at = datetime.now(UTC)
    await db.commit()
    return {"ok": True}


@router.post("/longform/script/reset")
async def longform_script_reset(db: AsyncSession = Depends(get_db)):
    """Clears the saved override, reverting to the seed file."""
    row = await _get_longform_script_row(db)
    row.yaml_text = None
    row.updated_at = datetime.now(UTC)
    await db.commit()
    return {"ok": True, "yaml": _longform_seed_yaml_text()}


@router.get("/longform", response_class=HTMLResponse)
async def longform_page(db: AsyncSession = Depends(get_db)):
    """The navigable admin page for this pipeline — script editor plus
    preview/post buttons, same shape as /admin/social-caption. Linked
    from /settings so it never has to be typed by hand."""
    return render_longform_page(await _load_longform_script(db))


@router.get("/longform/preview.mp4")
async def longform_preview(db: AsyncSession = Depends(get_db)):
    """The exact video POST /longform/post would upload — same
    no-YouTube-call preview pattern as the Shorts preview. A 9-11 minute
    video is a much bigger commitment than a Short; always watch this
    before ever calling post."""
    script = await _load_longform_script(db)
    try:
        video_bytes = await render_longform_video(db, script)
    except LongformNarrationRequired as e:
        raise HTTPException(503, str(e)) from None
    except ValueError as e:
        raise HTTPException(400, f"invalid script: {e}") from None
    except LongformDataUnavailable as e:
        raise HTTPException(503, str(e)) from None
    except LongformAssemblyError as e:
        raise HTTPException(500, f"video assembly failed: {e}") from None
    return Response(
        content=video_bytes,
        media_type="video/mp4",
        headers={"Content-Disposition": 'inline; filename="longform-preview.mp4"'},
    )


@router.post("/longform/post")
async def longform_post(db: AsyncSession = Depends(get_db)):
    """Uploads the seed long-form script to YouTube. Manual-only, no
    scheduler entry — unlike Shorts, this should never auto-post; a
    9-11 minute video is a real production, always review the preview
    first."""
    if not is_configured():
        raise HTTPException(
            503,
            "YOUTUBE_OAUTH_CLIENT_ID, YOUTUBE_OAUTH_CLIENT_SECRET, and "
            "YOUTUBE_OAUTH_REFRESH_TOKEN must all be set",
        )
    script = await _load_longform_script(db)
    try:
        video_bytes = await render_longform_video(db, script)
    except LongformNarrationRequired as e:
        raise HTTPException(503, str(e)) from None
    except ValueError as e:
        raise HTTPException(400, f"invalid script: {e}") from None
    except LongformDataUnavailable as e:
        raise HTTPException(503, str(e)) from None
    except LongformAssemblyError as e:
        raise HTTPException(500, f"video assembly failed: {e}") from None
    try:
        result = await upload_short(video_bytes, script["title"], script.get("description", ""))
    except YouTubeNotConfigured as e:
        raise HTTPException(503, str(e)) from None
    except YouTubeUploadError as e:
        raise HTTPException(502, f"YouTube upload failed: {e}") from None
    return {"ok": True, **result}


@router.get("/explainer-interest")
async def explainer_interest(limit: int = 20, db: AsyncSession = Depends(get_db)):
    """Demand signal for the not-yet-built outlier explainer: which videos
    people actually clicked "Why is this breaking out?" on, most-clicked
    first, and how many of those clicks came from a signed-in (identifiable)
    user vs anonymous."""
    total_col = func.count(ExplainerInterest.id).label("total")
    signed_in_col = func.count(ExplainerInterest.subscriber_id).label("signed_in")
    stmt = (
        select(Video.id, Video.title, Channel.title.label("channel"), total_col, signed_in_col)
        .join(ExplainerInterest, ExplainerInterest.video_id == Video.id)
        .join(Channel, Channel.id == Video.channel_id)
        .group_by(Video.id, Video.title, Channel.title)
        .order_by(total_col.desc())
        .limit(limit)
    )
    rows = (await db.execute(stmt)).all()
    return {
        "videos": [
            {
                "video_id": video_id,
                "title": title,
                "channel": channel,
                "clicks": total,
                "signed_in_clicks": signed_in,
                "url": f"https://youtube.com/watch?v={video_id}",
            }
            for video_id, title, channel, total, signed_in in rows
        ]
    }


@router.get("/transcripts")
async def transcript_stats(db: AsyncSession = Depends(get_db)):
    """Progress on the transcript-collection pipeline: how many videos have a
    transcript (split by which tier of the cascade found it), how many are
    still pending, how many failed outright."""
    status_stmt = select(Transcript.status, func.count()).group_by(Transcript.status)
    by_status = dict((await db.execute(status_stmt)).all())
    by_source = dict(
        (
            await db.execute(
                select(Transcript.source, func.count())
                .where(Transcript.status == "ok")
                .group_by(Transcript.source)
            )
        ).all()
    )
    return {
        "collected": by_status.get("ok", 0),
        "unavailable": by_status.get("unavailable", 0),
        "failed": by_status.get("failed", 0),
        "by_source": by_source,
    }


@router.get("/transcripts/errors")
async def transcript_errors(db: AsyncSession = Depends(get_db), limit: int = 20):
    """Diagnostic view over status="failed" rows — grouped error message
    counts (do failures share one root cause, e.g. Whisper/yt-dlp being
    blocked from Railway's IP?) plus a recency-ordered sample with video
    ids, for deciding whether transcription_enabled is safe to flip on."""
    counts_stmt = (
        select(Transcript.error, func.count())
        .where(Transcript.status == "failed")
        .group_by(Transcript.error)
        .order_by(func.count().desc())
    )
    error_counts = (await db.execute(counts_stmt)).all()

    sample_stmt = (
        select(Transcript.video_id, Transcript.error, Transcript.fetched_at)
        .where(Transcript.status == "failed")
        .order_by(Transcript.fetched_at.desc())
        .limit(limit)
    )
    sample_rows = (await db.execute(sample_stmt)).all()

    return {
        "error_counts": [{"error": e, "count": c} for e, c in error_counts],
        "sample": [
            {
                "video_id": v,
                "error": e,
                "url": f"https://youtube.com/watch?v={v}",
                "fetched_at": t.isoformat() if t else None,
            }
            for v, e, t in sample_rows
        ],
    }


@router.post("/cache/keyword-trends/clear")
async def clear_keyword_trends_cache():
    """Evicts the in-process trending_keywords cache (KEYWORD_CACHE_TTL in
    app/api.py — 6h per (method, niche) key). Real dashboard traffic warms
    this cache continuously, so a stopword-list or ranking-logic change
    otherwise sits behind however much of that 6h window is left on
    whichever niches happened to already be cached — this forces every key
    to recompute on its next request instead of waiting it out."""
    cleared = len(api_module._keyword_cache)
    api_module._keyword_cache.clear()
    return {"cleared_keys": cleared}


@router.get("/debug/yt-dlp")
async def debug_yt_dlp(
    use_cookies: bool = True,
    player_client: str | None = None,
    pot_provider_url: str | None = None,
):
    """Temporary diagnostic for the yt-dlp/Deno/PO-Token chain (see the
    Dockerfile and transcribe.py) — confirms whether Deno is on PATH and
    what yt-dlp's own format extraction returns for a real video, without
    spending a full audio download (simulate=True). use_cookies,
    player_client, and pot_provider_url let you A/B the same request
    against the same container to isolate which variable actually causes
    "Requested format is not available" — e.g. ?use_cookies=false, or
    ?pot_provider_url=http://host:4416 to test a provider before it's
    wired in as YT_DLP_POT_PROVIDER_URL."""
    import shutil
    import subprocess

    import yt_dlp

    deno_path = shutil.which("deno")
    deno_version = None
    if deno_path:
        try:
            result = subprocess.run(
                ["deno", "--version"], capture_output=True, text=True, timeout=5
            )
            deno_version = result.stdout.strip().split("\n")[0]
        except Exception as e:
            deno_version = f"error running deno --version: {e!r}"

    test_video_id = "49mGdWhDS2Y"
    ydl_opts = {"quiet": True, "no_warnings": True, "simulate": True, "skip_download": True}
    cookiefile = transcribe_module._cookiefile_path() if use_cookies else None
    if cookiefile:
        ydl_opts["cookiefile"] = cookiefile
    extractor_args = {}
    if player_client:
        extractor_args["youtube"] = {"player_client": player_client.split(",")}
    pot_url = pot_provider_url or settings.yt_dlp_pot_provider_url or None
    if pot_url:
        extractor_args["youtubepot-bgutilhttp"] = {"base_url": [pot_url]}
    if extractor_args:
        ydl_opts["extractor_args"] = extractor_args
    extraction_result = None
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(
                f"https://www.youtube.com/watch?v={test_video_id}", download=False
            )
            formats = info.get("formats", [])
            extraction_result = {
                "format_count": len(formats),
                "sample_format_ids": [f.get("format_id") for f in formats[:8]],
            }
    except Exception as e:
        extraction_result = {"error": repr(e)[:500]}

    return {
        "deno_path": deno_path,
        "deno_version": deno_version,
        "yt_dlp_version": yt_dlp.version.__version__,
        "cookiefile_configured": cookiefile is not None,
        "player_client": player_client,
        "pot_provider_url_used": pot_url,
        "extraction_test": extraction_result,
    }


@router.get("/transcripts/{video_id}")
async def transcript_detail(video_id: str, db: AsyncSession = Depends(get_db)):
    """One video's raw transcript row — mainly for debugging a status="failed"
    row's error text, which the aggregate /transcripts counts don't show."""
    row = (
        await db.execute(select(Transcript).where(Transcript.video_id == video_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "no transcript attempted for this video yet")
    return {
        "video_id": row.video_id,
        "status": row.status,
        "source": row.source,
        "language": row.language,
        "error": row.error,
        "fetched_at": row.fetched_at.isoformat() if row.fetched_at else None,
    }


@router.get("/videos/{video_id}/download")
async def download_tracked_video(video_id: str):
    """Downloads a tracked video's real file via yt-dlp (video+audio, up
    to 1080p) so it can be watched locally without opening YouTube — e.g.
    to review it before commenting. Same anti-bot cookie/PO-token setup
    as the transcript pipeline's audio-only extraction."""
    try:
        path = await download_video(video_id)
    except Exception as e:
        raise HTTPException(502, f"download failed: {e}") from None
    # FileResponse streams the file lazily after this returns, so the temp
    # dir can't be cleaned up here — schedule it to run once the response
    # has actually finished sending instead.
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=f"{video_id}.mp4",
        background=BackgroundTask(shutil.rmtree, Path(path).parent, ignore_errors=True),
    )


@router.post("/transcripts/run")
async def run_transcripts(db: AsyncSession = Depends(get_db)):
    """Manual trigger — same as POST /jobs/transcribe, exposed here so
    /settings can run a batch without a separate Basic Auth prompt."""
    cfg = await get_app_settings(db)
    return await backfill_transcripts(db, cfg)


@router.get("/explanations")
async def explanation_stats(db: AsyncSession = Depends(get_db)):
    """Progress on the LLM explainer: generated lazily on demand (see
    app/explain.py), so unlike transcripts there's no batch job to trigger
    here — this is read-only visibility into what's accumulated so far."""
    status_stmt = select(Explanation.status, func.count()).group_by(Explanation.status)
    by_status = dict((await db.execute(status_stmt)).all())
    return {
        "generated": by_status.get("ok", 0),
        "pending": by_status.get("pending", 0),
        "failed": by_status.get("failed", 0),
    }


@router.get("/explanations/{video_id}")
async def explanation_detail(video_id: str, db: AsyncSession = Depends(get_db)):
    """One video's raw explanation row — mainly for debugging a status="failed"
    row's error text, which the aggregate /explanations counts don't show."""
    row = (
        await db.execute(select(Explanation).where(Explanation.video_id == video_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "no explanation attempted for this video yet")
    return {
        "video_id": row.video_id,
        "status": row.status,
        "model": row.model,
        "text": row.text,
        "error": row.error,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.post("/explanations/run")
async def run_explanations(db: AsyncSession = Depends(get_db)):
    """Manual trigger — same as POST /jobs/explain, exposed here so
    /settings can run a batch without a separate Basic Auth prompt."""
    cfg = await get_app_settings(db)
    return await backfill_explanations(db, cfg)


@router.get("/billing")
async def billing_stats(db: AsyncSession = Depends(get_db)):
    """Paid-subscriber count for /settings — read-only visibility, same
    principle as the Transcripts/Explanations cards. Plan changes only ever
    come from Stripe's webhook (app/billing.py), never edited here."""
    plan_stmt = select(Subscriber.plan, func.count()).group_by(Subscriber.plan)
    by_plan = dict((await db.execute(plan_stmt)).all())
    return {"paid": by_plan.get("paid", 0), "free": by_plan.get("free", 0)}
