"""Product read endpoints. Milestone 1 ships GET /outliers (demo #1) and a
self-contained dashboard at GET /dashboard backed by GET /api/dashboard."""

import asyncio
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import and_, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.admin_auth import require_admin
from app.auth import (
    SESSION_COOKIE,
    SESSION_TTL,
    create_login_token,
    destroy_session,
    get_current_subscriber,
    verify_login_token,
)
from app.billing import (
    construct_webhook_event,
    create_checkout_session,
    create_portal_session,
    handle_webhook_event,
    is_paid,
)
from app.config import settings
from app.db import get_db
from app.explain import explain_video
from app.models import (
    Channel,
    ChannelBaseline,
    ExplainerInterest,
    Explanation,
    OutlierScore,
    StatSnapshot,
    Video,
)
from app.notify import notify_new_subscriber, send_login_link
from app.scoring import OUTLIER_THRESHOLD
from app.subscribers import InvalidEmail
from app.subscribers import count_active as count_active_subscribers
from app.subscribers import subscribe as subscribe_email
from app.subscribers import unsubscribe as unsubscribe_email

router = APIRouter(tags=["outliers"])

STATIC_DIR = Path(__file__).parent / "static"


class SubscribeIn(BaseModel):
    email: str
    name: str | None = None
    niche: str | None = None
    # honeypot: real users never fill this (hidden via CSS); bots often do.
    company: str | None = None


@router.post("/subscribe")
async def subscribe_endpoint(
    body: SubscribeIn, background: BackgroundTasks, db: AsyncSession = Depends(get_db)
):
    """Public newsletter signup — no token required. Free for now; see
    app/subscribers.py for why there's no newsletter-sending here yet (this
    only sends a one-line notification to the admin, see app/notify.py)."""
    if body.company:
        return {"ok": True}  # honeypot tripped — pretend success, do nothing
    try:
        sub = await subscribe_email(db, body.email, body.name, body.niche)
    except InvalidEmail:
        raise HTTPException(
            status_code=422, detail="that doesn't look like a valid email"
        ) from None
    active_total = await count_active_subscribers(db)
    background.add_task(notify_new_subscriber, sub, active_total)
    return {"ok": True, "email": sub.email}


@router.get("/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_endpoint(token: str, db: AsyncSession = Depends(get_db)):
    ok = await unsubscribe_email(db, token)
    msg = (
        "You're unsubscribed — sorry to see you go."
        if ok
        else "That link isn't valid (already used, or mistyped)."
    )
    style = "font:15px system-ui;padding:40px;text-align:center"
    return f"<!doctype html><meta charset=utf-8><body style='{style}'>{msg}</body>"


class LoginRequestIn(BaseModel):
    email: str


@router.post("/auth/request-link")
async def request_login_link(
    body: LoginRequestIn, request: Request, db: AsyncSession = Depends(get_db)
):
    """Free, passwordless sign-in — email a one-time link. Always responds
    the same way regardless of whether the email is new, already has an
    account, or just requested a link (no enumeration, no repeat-click spam;
    see app/auth.py's cooldown)."""
    try:
        token = await create_login_token(db, body.email)
    except InvalidEmail:
        raise HTTPException(
            status_code=422, detail="that doesn't look like a valid email"
        ) from None

    if token:
        link = f"{str(request.base_url).rstrip('/')}/auth/verify?token={token}"
        sent = await send_login_link(body.email, link)
        if not sent and settings.app_env != "production":
            # No SMTP configured locally — hand back the link so dev/testing
            # doesn't require a real mailbox.
            return {"ok": True, "dev_link": link}
    return {"ok": True}


@router.get("/auth/verify", response_class=HTMLResponse)
async def verify_login(token: str, db: AsyncSession = Depends(get_db)):
    session_token = await verify_login_token(db, token)
    if not session_token:
        style = "font:15px system-ui;padding:40px;text-align:center"
        return (
            f"<!doctype html><meta charset=utf-8><body style='{style}'>"
            "This sign-in link is invalid or has expired. "
            "<a href='/dashboard'>Back to the dashboard</a></body>"
        )
    resp = RedirectResponse(url="/dashboard", status_code=302)
    resp.set_cookie(
        SESSION_COOKIE,
        session_token,
        max_age=int(SESSION_TTL.total_seconds()),
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
        path="/",
    )
    return resp


@router.get("/auth/me")
async def auth_me(
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    sub = await get_current_subscriber(db, session)
    if not sub:
        return {"logged_in": False}
    # is_paid() covers both a real Stripe plan and an operator-granted
    # is_admin bypass — the frontend only ever checks this field, so an
    # admin account transparently sees the full paid experience with no
    # separate flag to thread through every gate.
    plan = "paid" if is_paid(sub) else sub.plan
    return {"logged_in": True, "email": sub.email, "name": sub.name, "plan": plan}


@router.post("/auth/logout")
async def logout(
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    await destroy_session(db, session)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


class ExplainInterestIn(BaseModel):
    video_id: str


@router.post("/explain-interest")
async def explain_interest(
    body: ExplainInterestIn,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """A "Why is this breaking out?" click. Always records demand (which
    videos, by whom if signed in) — video_id is foreign-keyed to videos, a
    client sending a bogus id fails the insert, which we swallow (this is a
    non-critical signal, not worth a hard error over) rather than validating
    with an extra round-trip first. Only signed-in clicks trigger the actual
    LLM explanation (see app/explain.py) — no cost spent on anonymous clicks,
    which get the sign-in gate instead of an answer either way."""
    sub = await get_current_subscriber(db, session)
    db.add(ExplainerInterest(video_id=body.video_id, subscriber_id=sub.id if sub else None))
    try:
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()

    if sub is None:
        return {"logged_in": False}

    result = await explain_video(db, body.video_id, sub.id)
    return {"logged_in": True, "status": result["status"], "explanation": result["text"]}


class CheckoutIn(BaseModel):
    success_url: str
    cancel_url: str


@router.post("/billing/checkout")
async def billing_checkout(
    body: CheckoutIn,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """Starts a Stripe Checkout session for the signed-in subscriber to
    upgrade to the paid plan. Requires STRIPE_SECRET_KEY/STRIPE_PRICE_ID —
    see app/billing.py for the graceful-degradation story if unset."""
    sub = await get_current_subscriber(db, session)
    if sub is None:
        raise HTTPException(401, "sign in first")
    if not settings.stripe_secret_key or not settings.stripe_price_id:
        raise HTTPException(503, "billing is not configured yet")
    url = await create_checkout_session(sub, body.success_url, body.cancel_url)
    return {"checkout_url": url}


class PortalIn(BaseModel):
    return_url: str


@router.post("/billing/portal")
async def billing_portal(
    body: PortalIn,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """Starts a Stripe Customer Portal session so a paid subscriber can
    manage/cancel their own subscription without us building billing UI."""
    sub = await get_current_subscriber(db, session)
    if sub is None:
        raise HTTPException(401, "sign in first")
    if not sub.stripe_customer_id:
        raise HTTPException(400, "no billing account yet — subscribe first")
    url = await create_portal_session(sub, body.return_url)
    return {"portal_url": url}


@router.post("/stripe/webhook", include_in_schema=False)
async def stripe_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """Stripe calls this directly — no session cookie, no admin auth.
    construct_webhook_event verifies the signature against
    STRIPE_WEBHOOK_SECRET, so an unsigned/forged request is rejected before
    we trust anything in the payload."""
    if not settings.stripe_webhook_secret:
        raise HTTPException(503, "billing is not configured yet")
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")
    try:
        event = construct_webhook_event(payload, sig_header)
    except Exception as e:
        raise HTTPException(400, f"invalid webhook signature: {e}") from None
    await handle_webhook_event(db, event)
    return {"ok": True}


@router.get("/outliers")
async def list_outliers(
    db: AsyncSession = Depends(get_db),
    limit: int = Query(50, ge=1, le=200),
    niche: str | None = None,
    method: str = Query("velocity_v1"),
):
    """Currently flagged outliers for a scoring method, highest first.

    Only each video's most recent score for that method counts (scores are
    append-only), so a video that has since regressed to baseline drops off.
    method: "velocity_v1" (default, age-normalized) or "median_ratio_v1".
    """
    # Latest score row per video for this method (Postgres DISTINCT ON).
    latest = (
        select(OutlierScore)
        .where(OutlierScore.method == method)
        .distinct(OutlierScore.video_id)
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest)

    stmt = (
        select(score, Video, Channel)
        .join(Video, Video.id == score.video_id)
        .join(Channel, Channel.id == Video.channel_id)
        .where(score.is_outlier.is_(True))
        .order_by(score.score.desc())
        .limit(limit)
    )
    if niche is not None:
        stmt = stmt.where(Channel.niche == niche)

    rows = (await db.execute(stmt)).all()
    return {
        "count": len(rows),
        "method": method,
        "outliers": [
            {
                "video_id": v.id,
                "title": v.title,
                "url": f"https://youtube.com/watch?v={v.id}",
                "channel": c.title,
                "niche": c.niche,
                "is_short": v.is_short,
                "published_at": v.published_at,
                "score": round(s.score, 2),
                "method": s.method,
                "scored_at": s.scored_at,
            }
            for s, v, c in rows
        ],
    }


@router.get("/dashboard", include_in_schema=False)
async def dashboard_page():
    """Self-contained HTML dashboard (fetches /api/dashboard client-side)."""
    return FileResponse(STATIC_DIR / "dashboard.html")


@router.get("/settings", include_in_schema=False, dependencies=[Depends(require_admin)])
async def settings_page():
    """Self-contained HTML admin UI (hits /admin/* client-side). Gated at
    the page level, not just the API calls it makes — the browser's native
    Basic Auth prompt fires before any of this HTML even loads."""
    return FileResponse(STATIC_DIR / "settings.html")


# Every open dashboard tab polls this endpoint every 30s independently, and
# it's ~8 sequential queries on one connection (see the load test that led
# here) — a short in-process cache means a burst of concurrent pollers
# shares one computed result instead of each re-querying Postgres. Single
# uvicorn worker, so a plain dict is enough — no Redis needed at this scale.
DASHBOARD_CACHE_TTL = 8.0  # seconds
_dashboard_cache: dict[str | None, tuple[float, dict]] = {}
_dashboard_cache_locks: dict[str | None, asyncio.Lock] = defaultdict(asyncio.Lock)


@router.get("/api/dashboard")
async def dashboard_data(db: AsyncSession = Depends(get_db), niche: str | None = None):
    """Everything the dashboard needs in one payload — cached for
    DASHBOARD_CACHE_TTL seconds per niche key. See _compute_dashboard_data
    for what's actually in it."""
    cached = _dashboard_cache.get(niche)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    async with _dashboard_cache_locks[niche]:
        # Another request may have refreshed it while we waited for the lock.
        cached = _dashboard_cache.get(niche)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        payload = await _compute_dashboard_data(db, niche)
        if len(_dashboard_cache) > 50:  # guard against unbounded growth from junk ?niche= values
            _dashboard_cache.clear()
        _dashboard_cache[niche] = (time.monotonic() + DASHBOARD_CACHE_TTL, payload)
        return payload


async def _compute_dashboard_data(db: AsyncSession, niche: str | None) -> dict:
    """Headline counts, the latest score per video (with age + views for the
    scatter/leaderboard), and the latest baseline per channel/format. Pass
    niche to scope everything to one tracked niche; None sees all together."""
    now = datetime.now(UTC)

    niches_present = sorted(
        n for n in (await db.execute(select(Channel.niche).distinct())).scalars().all()
    )

    # Restrict every count/join below to this niche's channels when given.
    channel_ids = select(Channel.id)
    if niche is not None:
        channel_ids = channel_ids.where(Channel.niche == niche)
    channel_ids = channel_ids.scalar_subquery()

    async def _count(model, channel_id_col) -> int:
        stmt = select(func.count()).select_from(model)
        if niche is not None:
            stmt = stmt.where(channel_id_col.in_(channel_ids))
        return (await db.execute(stmt)).scalar_one()

    channels_n = await _count(Channel, Channel.id)
    videos_n = await _count(Video, Video.channel_id)
    baselines_n = await _count(ChannelBaseline, ChannelBaseline.channel_id)

    snap_stmt = select(func.count()).select_from(StatSnapshot).join(Video, Video.id == StatSnapshot.video_id)
    if niche is not None:
        snap_stmt = snap_stmt.where(Video.channel_id.in_(channel_ids))
    snapshots_n = (await db.execute(snap_stmt)).scalar_one()

    # Every OutlierScore row scored_at a given (video, method) forms a full
    # run-over-run history (analyze.py inserts a fresh row each run, never
    # updates one in place) — rank each video/method's rows by recency so we
    # can pull both the latest (rn=1) and the prior run (rn=2) for momentum,
    # without a second round-trip. Built as two separate subquery instances
    # (not one reused twice) so each gets its own "rn" column to filter on —
    # reusing the same subquery object for both aliases would make the two
    # rn references ambiguous.
    def _ranked_scores():
        return (
            select(
                OutlierScore,
                func.row_number()
                .over(
                    partition_by=(OutlierScore.video_id, OutlierScore.method),
                    order_by=OutlierScore.scored_at.desc(),
                )
                .label("rn"),
            )
            .subquery()
        )

    ranked_latest = _ranked_scores()
    ranked_prev = _ranked_scores()
    score = aliased(OutlierScore, ranked_latest)
    prev = aliased(OutlierScore, ranked_prev)
    latest_snap = (
        select(StatSnapshot.video_id, StatSnapshot.view_count)
        .distinct(StatSnapshot.video_id)
        .order_by(StatSnapshot.video_id, StatSnapshot.captured_at.desc())
        .subquery()
    )
    score_stmt = (
        select(
            score, Video, Channel, latest_snap.c.view_count,
            Explanation.status, prev.score, prev.scored_at,
        )
        .join(Video, Video.id == score.video_id)
        .join(Channel, Channel.id == Video.channel_id)
        .join(latest_snap, latest_snap.c.video_id == Video.id, isouter=True)
        .join(Explanation, Explanation.video_id == Video.id, isouter=True)
        .join(
            prev,
            and_(
                prev.video_id == score.video_id,
                prev.method == score.method,
                ranked_prev.c.rn == 2,
            ),
            isouter=True,
        )
        .where(ranked_latest.c.rn == 1)
        .order_by(score.score.desc())
    )
    if niche is not None:
        score_stmt = score_stmt.where(Channel.niche == niche)
    score_rows = (await db.execute(score_stmt)).all()

    scores = [
        {
            "video_id": v.id,
            "channel_id": c.id,
            "title": v.title,
            "channel": c.title,
            "url": f"https://youtube.com/watch?v={v.id}",
            "is_short": v.is_short,
            "method": s.method,
            "score": round(s.score, 3),
            "is_outlier": s.is_outlier,
            "view_count": vc,
            "age_days": max((now - v.published_at).days, 0),
            "published_at": v.published_at.isoformat(),
            "explanation_status": expl_status or "none",
            "momentum": (
                {
                    "delta": round(s.score - prev_score, 3),
                    "direction": (
                        "up" if s.score > prev_score
                        else "down" if s.score < prev_score
                        else "flat"
                    ),
                    "prev_score": round(prev_score, 3),
                    "prev_scored_at": prev_scored_at.isoformat(),
                }
                if prev_score is not None
                else None
            ),
        }
        for s, v, c, vc, expl_status, prev_score, prev_scored_at in score_rows
    ]

    # Latest baseline per (channel, metric, format), nested as baselines[metric][format].
    latest_base = (
        select(ChannelBaseline)
        .distinct(
            ChannelBaseline.channel_id, ChannelBaseline.metric, ChannelBaseline.is_short
        )
        .order_by(
            ChannelBaseline.channel_id,
            ChannelBaseline.metric,
            ChannelBaseline.is_short,
            ChannelBaseline.computed_at.desc(),
        )
        .subquery()
    )
    baseline = aliased(ChannelBaseline, latest_base)
    base_by_channel: dict[str, dict] = defaultdict(lambda: defaultdict(dict))
    for b in (await db.execute(select(baseline))).scalars().all():
        base_by_channel[b.channel_id][b.metric]["short" if b.is_short else "long"] = {
            "median": b.median_views,
            "mad": b.mad_views,
            "sample_size": b.sample_size,
        }

    channel_stmt = select(Channel)
    if niche is not None:
        channel_stmt = channel_stmt.where(Channel.niche == niche)
    channel_rows = (await db.execute(channel_stmt)).scalars().all()
    channels = [
        {
            "id": c.id,
            "title": c.title,
            "handle": c.handle,
            "niche": c.niche,
            "subscriber_count": c.subscriber_count,
            "video_count": c.video_count,
            "last_refreshed_at": c.last_refreshed_at.isoformat() if c.last_refreshed_at else None,
            "baselines": base_by_channel.get(c.id, {}),
        }
        for c in sorted(channel_rows, key=lambda c: (c.subscriber_count or 0), reverse=True)
    ]
    last_refreshed = max(
        (c.last_refreshed_at for c in channel_rows if c.last_refreshed_at), default=None
    )

    return {
        "generated_at": now.isoformat(),
        "methods": {"velocity_v1": "velocity", "median_ratio_v1": "views"},
        "niches": niches_present,
        "niche": niche,
        "stats": {
            "channels": channels_n,
            "videos": videos_n,
            "snapshots": snapshots_n,
            "baselines": baselines_n,
            "threshold": OUTLIER_THRESHOLD,
            "last_refreshed_at": last_refreshed.isoformat() if last_refreshed else None,
        },
        "channels": channels,
        "scores": scores,
    }
