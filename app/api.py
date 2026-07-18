"""Product read endpoints. Milestone 1 ships GET /outliers (demo #1) and a
self-contained dashboard at GET /dashboard backed by GET /api/dashboard."""

import asyncio
import html
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Cookie,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from pydantic import BaseModel
from sqlalchemy import and_, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app import push as push_module
from app.account import delete_account
from app.admin_auth import require_admin
from app.alerts import create_or_update_subscription, delete_subscription, list_subscriptions
from app.analyze import METHODS
from app.assistant import MODEL_NAME, answer_question
from app.assistant_credit import has_credit, next_reset_at, record_usage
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
from app.creator import channel_cadence, channel_growth_trajectory
from app.db import get_db
from app.digest import (
    _niche_title,
    narrate_insights,
    narrate_patterns,
    niche_mood,
    render_state_page,
)
from app.explain import explain_video
from app.models import (
    Channel,
    ChannelBaseline,
    DiscoveredVideo,
    ExplainerInterest,
    Explanation,
    OutlierScore,
    StatSnapshot,
    Topic,
    TopicTrend,
    Video,
)
from app.notify import notify_new_subscriber, send_login_link
from app.patterns import (
    cross_niche_topics,
    niche_score_benchmark,
    record_weekly_topic_trends,
    similar_channels,
    title_pattern_stats,
    topic_trend_histories,
    trending_keywords,
)
from app.recommend import recommendations_for_channel
from app.scoring import OUTLIER_THRESHOLD
from app.social import (
    render_follow_card,
    render_overview_card,
    render_share_card,
    top_outlier_per_niche,
)
from app.subscribers import InvalidEmail
from app.subscribers import count_active as count_active_subscribers
from app.subscribers import subscribe as subscribe_email
from app.subscribers import unsubscribe as unsubscribe_email
from app.watchlist import (
    MAX_WATCHLIST_SIZE,
    add_to_watchlist,
    list_watchlist,
    remove_from_watchlist,
)

router = APIRouter(tags=["outliers"])

# ChannelBaseline.metric ("velocity"/"views") vs OutlierScore.method
# ("velocity_v1"/"median_ratio_v1") — see analyze.METHODS ({metric: method}).
METHOD_TO_METRIC = {v: k for k, v in METHODS.items()}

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
    name: str | None = None


@router.post("/auth/request-link")
async def request_login_link(
    body: LoginRequestIn, request: Request, db: AsyncSession = Depends(get_db)
):
    """Free, passwordless sign-in — email a one-time link. Always responds
    the same way regardless of whether the email is new, already has an
    account, or just requested a link (no enumeration, no repeat-click spam;
    see app/auth.py's cooldown). name is optional, only ever fills a blank
    (see create_login_token) — this same endpoint is also how the
    "resend my link" flow on the failed-verify page re-requests one."""
    name = (body.name or "").strip() or None
    try:
        token = await create_login_token(db, body.email, name)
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
        return (
            "<!doctype html><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<style>"
            "body{font:15px system-ui;max-width:420px;margin:80px auto;padding:0 20px;"
            "text-align:center;color:#141413}"
            "input{font:14px system-ui;padding:10px 12px;width:100%;box-sizing:border-box;"
            "border:1px solid #ccc;border-radius:6px;margin-top:14px}"
            "button{font:600 14px system-ui;padding:10px 16px;width:100%;margin-top:10px;"
            "border:1px solid #141413;border-radius:6px;background:#141413;color:#fff;"
            "cursor:pointer}"
            "button:disabled{opacity:.6;cursor:default}"
            "p.msg{font-size:13px;min-height:18px;margin-top:10px}"
            "a{color:#141413}"
            "</style>"
            "<p>This sign-in link is invalid or has expired.</p>"
            "<form id=f><input id=e type=email placeholder='you@example.com' required>"
            "<button type=submit>Send me a new link</button>"
            "<p class=msg id=m></p></form>"
            "<p><a href='/dashboard'>Back to the dashboard</a></p>"
            "<script>"
            "document.getElementById('f').addEventListener('submit', async (ev) => {"
            "ev.preventDefault();"
            "const btn = ev.target.querySelector('button'), msg = document.getElementById('m');"
            "btn.disabled = true; msg.textContent = 'Sending…';"
            "try {"
            "const r = await fetch('/auth/request-link', {method:'POST',"
            "headers:{'Content-Type':'application/json'},"
            "body: JSON.stringify({email: document.getElementById('e').value})});"
            "if (!r.ok) throw new Error();"
            "msg.textContent = 'Check your email for a new link.';"
            "} catch {"
            "msg.textContent = \"Couldn't send that — try again.\"; btn.disabled = false;"
            "}"
            "});"
            "</script>"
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


class DeleteAccountIn(BaseModel):
    confirm_email: str


@router.post("/account/delete")
async def account_delete(
    body: DeleteAccountIn,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """Self-service "reset account": permanently deletes the signed-in
    subscriber's data (see app/account.py). Retyping the account's own
    email is the confirmation step — the passwordless equivalent of
    re-entering a password before a destructive action, since there's no
    password to ask for instead."""
    sub = await get_current_subscriber(db, session)
    if sub is None:
        return {"logged_in": False}
    if body.confirm_email.strip().lower() != sub.email.lower():
        raise HTTPException(400, "that email doesn't match your account")
    await delete_account(db, sub)
    resp = JSONResponse({"logged_in": True, "deleted": True})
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


class AssistantAskIn(BaseModel):
    question: str
    history: list[dict] | None = None


@router.post("/assistant/ask")
async def assistant_ask(
    body: AssistantAskIn,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """Roadmap M13 — the general AI Assistant: open-ended tool-calling
    chat over Trend Engine/Knowledge Graph/Creator Intelligence data (see
    app/assistant.py). Paid-only from v1 — no free-tier ledger the way
    explanations have one (SubscriberUnlock is video-keyed; a chat
    question isn't). Metered by a real monthly $ credit
    (app/assistant_credit.py) instead: "paid" caps out at
    MONTHLY_CREDIT_USD of actual OpenAI spend per subscriber per month,
    checked before the call (never mid-question) and logged from
    OpenAI's real reported token usage afterward, not an estimate."""
    sub = await get_current_subscriber(db, session)
    if sub is None:
        return {"logged_in": False}
    if not is_paid(sub):
        return {"logged_in": True, "status": "paywalled", "answer": None}
    if not settings.openai_api_key:
        return {"logged_in": True, "status": "unavailable", "answer": None}

    question = body.question.strip()
    if not question:
        return {"logged_in": True, "status": "unavailable", "answer": None}

    if not await has_credit(db, sub):
        return {
            "logged_in": True,
            "status": "credit_exhausted",
            "answer": None,
            "resets_at": next_reset_at().isoformat(),
        }

    result = await answer_question(db, question, body.history)
    await record_usage(
        db,
        sub.id,
        MODEL_NAME,
        result["prompt_tokens"],
        result["completion_tokens"],
        result["cost_usd"],
    )
    return {
        "logged_in": True,
        "status": "ok",
        "answer": result["answer"],
        "history": result["history"],
    }


class AlertSubscribeIn(BaseModel):
    niche: str
    method: str = "velocity_v1"
    min_score: float = OUTLIER_THRESHOLD


@router.post("/alerts/subscribe")
async def alerts_subscribe(
    body: AlertSubscribeIn,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """Roadmap Reporting (System 7): create/update a standing "notify me
    when {niche} has a new outlier >= {min_score}" alert — free, same
    framing as the existing weekly digest signup (app/subscribers.py),
    just event-triggered instead of fixed-cadence. See app/alerts.py."""
    sub = await get_current_subscriber(db, session)
    if sub is None:
        return {"logged_in": False}
    niche = body.niche.strip()
    if not niche:
        raise HTTPException(400, "niche is required")
    try:
        alert = await create_or_update_subscription(db, sub.id, niche, body.method, body.min_score)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {
        "logged_in": True,
        "id": alert.id,
        "niche": alert.niche,
        "method": alert.method,
        "min_score": alert.min_score,
    }


@router.get("/alerts/my")
async def alerts_my(
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    sub = await get_current_subscriber(db, session)
    if sub is None:
        return {"logged_in": False}
    subs = await list_subscriptions(db, sub.id)
    return {
        "logged_in": True,
        "alerts": [
            {
                "id": a.id,
                "niche": a.niche,
                "method": a.method,
                "min_score": a.min_score,
                "active": a.active,
            }
            for a in subs
        ],
    }


@router.delete("/alerts/{alert_id}")
async def alerts_delete(
    alert_id: int,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    sub = await get_current_subscriber(db, session)
    if sub is None:
        return {"logged_in": False}
    deleted = await delete_subscription(db, sub.id, alert_id)
    if not deleted:
        raise HTTPException(404, "alert not found")
    return {"logged_in": True, "deleted": alert_id}


class WatchlistAddIn(BaseModel):
    handle: str
    niche: str


@router.post("/watchlist/add")
async def watchlist_add(
    body: WatchlistAddIn,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """Paid: add a channel to the subscriber's personal watchlist — the
    direct answer to "I searched a competitor and we don't track them."
    See app/watchlist.py for the shared-resource resolve/seed logic."""
    sub = await get_current_subscriber(db, session)
    if sub is None:
        return {"logged_in": False}
    if not is_paid(sub):
        return {"logged_in": True, "status": "paywalled"}
    handle = body.handle.strip()
    niche = body.niche.strip()
    if not handle or not niche:
        raise HTTPException(400, "handle and niche are required")
    result = await add_to_watchlist(db, sub.id, handle, niche)
    return {"logged_in": True, **result}


@router.get("/watchlist")
async def watchlist_get(
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    sub = await get_current_subscriber(db, session)
    if sub is None:
        return {"logged_in": False}
    if not is_paid(sub):
        return {
            "logged_in": True,
            "status": "paywalled",
            "watchlist": [],
            "max_size": MAX_WATCHLIST_SIZE,
        }
    entries = await list_watchlist(db, sub.id)
    return {"logged_in": True, "status": "ok", "watchlist": entries, "max_size": MAX_WATCHLIST_SIZE}


@router.delete("/watchlist/{channel_id}")
async def watchlist_delete(
    channel_id: str,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    sub = await get_current_subscriber(db, session)
    if sub is None:
        return {"logged_in": False}
    removed = await remove_from_watchlist(db, sub.id, channel_id)
    if not removed:
        raise HTTPException(404, "not on your watchlist")
    return {"logged_in": True, "removed": channel_id}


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


@router.get("/channel/{channel_id}", include_in_schema=False)
async def channel_page(channel_id: str):
    """Self-contained HTML channel deep-dive (fetches /api/channels/{id}/*
    client-side, reads channel_id from the URL path). Same shell pattern
    as /dashboard — no server-side data baked in, channel_id existing or
    not is checked client-side against the real API."""
    return FileResponse(STATIC_DIR / "channel.html")


@router.get("/video/{video_id}", include_in_schema=False)
async def video_page(video_id: str):
    """Self-contained HTML video deep-dive — same shell pattern as
    /dashboard and /channel/{id}."""
    return FileResponse(STATIC_DIR / "video.html")


@router.get("/settings", include_in_schema=False, dependencies=[Depends(require_admin)])
async def settings_page():
    """Self-contained HTML admin UI (hits /admin/* client-side). Gated at
    the page level, not just the API calls it makes — the browser's native
    Basic Auth prompt fires before any of this HTML even loads."""
    return FileResponse(STATIC_DIR / "settings.html")


@router.get("/manifest.json", include_in_schema=False)
async def pwa_manifest():
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@router.get("/service-worker.js", include_in_schema=False)
async def pwa_service_worker():
    # Served at root so its default scope is "/" — covers /dashboard,
    # /channel/{id}, /video/{id} without needing a Service-Worker-Allowed
    # header. See app/static/service-worker.js for the caching strategy.
    return FileResponse(STATIC_DIR / "service-worker.js", media_type="application/javascript")


@router.get("/push/vapid-public-key")
async def push_vapid_public_key():
    """Public by design — this key isn't secret, it's handed to the browser
    for PushManager.subscribe({applicationServerKey}). None when push isn't
    configured (app/config.py's VAPID settings unset) — the frontend hides
    its "Enable notifications" control in that case rather than erroring."""
    return {"public_key": settings.vapid_public_key or None}


class PushSubscribeIn(BaseModel):
    endpoint: str
    keys: dict


@router.post("/push/subscribe")
async def push_subscribe(
    body: PushSubscribeIn,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    sub = await get_current_subscriber(db, session)
    if sub is None:
        raise HTTPException(401, "sign in first")
    await push_module.subscribe(db, sub.id, body.model_dump())
    return {"ok": True}


class PushUnsubscribeIn(BaseModel):
    endpoint: str


@router.post("/push/unsubscribe")
async def push_unsubscribe(body: PushUnsubscribeIn, db: AsyncSession = Depends(get_db)):
    # No auth check needed beyond knowing the endpoint itself — this only
    # ever deletes the row for that specific browser subscription (the
    # same thing the browser's own PushSubscription.unsubscribe() already
    # revoked), not an arbitrary subscriber-scoped action.
    await push_module.unsubscribe(db, body.endpoint)
    return {"ok": True}


# Every open dashboard tab polls this endpoint every 30s independently, and
# it's ~8 sequential queries on one connection (see the load test that led
# here) — an in-process cache means a burst of concurrent pollers shares
# one computed result instead of each re-querying Postgres. Single uvicorn
# worker, so a plain dict is enough — no Redis needed at this scale.
#
# 5 minutes, not the original 8 seconds: the underlying data only actually
# changes when a scoring run completes (refresh_interval_hours, default 6h)
# — an 8s TTL meant almost every real page load recomputed this from
# scratch, and the query itself is expensive (see alembic/versions/0027).
# 5 minutes still refreshes several times an hour while making a cache hit
# the common case instead of the rare one.
DASHBOARD_CACHE_TTL = 300.0  # seconds
_dashboard_cache: dict[str | None, tuple[float, dict]] = {}
_dashboard_cache_locks: dict[str | None, asyncio.Lock] = defaultdict(asyncio.Lock)

# See _compute_dashboard_data's score_stmt — only applied when niche=None
# (the "all niches" view), where the unscoped video count has grown large
# enough to dominate the whole payload.
DASHBOARD_ALL_NICHES_SCORE_LIMIT = 2000

# outlier_scores is append-only — a new row every scheduler run, never
# updated in place — so a "latest score per video" ranking with no time
# bound gets slower every day forever as history accumulates, regardless
# of indexing (confirmed: ~1s at 500K rows, ~4.5s at 2M rows in local
# testing, scaling roughly linearly with total historical rows, not with
# how many are actually relevant). 30 days comfortably covers ~120 runs at
# the default 6h refresh_interval_hours — any video still worth surfacing
# has certainly been scored well within that window. A video that hasn't
# been scored in 30+ days silently drops out of "latest score" results,
# which shouldn't happen under normal scheduler operation.
SCORE_RANKING_LOOKBACK_DAYS = 30

# Keyword trends tokenize full transcript text (more expensive than the rest
# of the dashboard query) and the underlying signal moves slowly — new
# transcripts trickle in via the backfill job, not every hour — so this gets
# its own, much longer-lived cache rather than piggybacking on
# DASHBOARD_CACHE_TTL's 8 seconds.
KEYWORD_CACHE_TTL = 6 * 3600  # seconds
_keyword_cache: dict[tuple[str, str | None], tuple[float, list]] = {}
_keyword_cache_locks: dict[tuple[str, str | None], asyncio.Lock] = defaultdict(asyncio.Lock)


async def _cached_trending_keywords(db: AsyncSession, method: str, niche: str | None) -> list:
    key = (method, niche)
    cached = _keyword_cache.get(key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    async with _keyword_cache_locks[key]:
        cached = _keyword_cache.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        result = await trending_keywords(db, method, niche)
        if len(_keyword_cache) > 50:
            _keyword_cache.clear()
        _keyword_cache[key] = (time.monotonic() + KEYWORD_CACHE_TTL, result)
        return result


async def _get_dashboard_data(db: AsyncSession, niche: str | None) -> dict:
    """Cached per niche key for DASHBOARD_CACHE_TTL seconds — shared by
    /api/dashboard and the public /state pages, so a burst of dashboard
    pollers and content-page crawlers hitting the same niche share one
    computed result instead of each re-querying Postgres."""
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


@router.get("/api/dashboard")
async def dashboard_data(db: AsyncSession = Depends(get_db), niche: str | None = None):
    """Everything the dashboard needs in one payload. See
    _compute_dashboard_data for what's actually in it."""
    return await _get_dashboard_data(db, niche)


# ---------- public content-marketing pages ----------
# Unauthenticated, server-rendered — see app/digest.py's module docstring
# for why this can't just reuse the dashboard's client-side JS narrative:
# search crawlers and social share-link unfurlers don't run JS, so the
# story text has to actually be present in the HTML response.


@router.get("/state", response_class=HTMLResponse)
async def state_index(db: AsyncSession = Depends(get_db)):
    data = await _get_dashboard_data(db, None)
    items = "".join(
        f'<li><a href="/state/{n}">{_niche_title(n)}</a></li>'
        for n in data["niches"]
    )
    # Roadmap M4: cross-niche topics — only ever populated for the
    # all-niches dashboard read this page already does above, so no extra
    # query here, just reading a field that's already in `data`.
    cross_niche = data.get("cross_niche_topics") or []
    cross_niche_html = ""
    if cross_niche:
        cross_items = "".join(
            f"<li><b>{html.escape(t['term'])}</b> — trending in "
            f"{t['niche_count']} niches ({html.escape(', '.join(t['niches']))})</li>"
            for t in cross_niche
        )
        cross_niche_html = f"""
<h2>Trending across niches this week</h2>
<ul>{cross_items}</ul>"""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8" />
<title>Breakout reports by niche | Outlier Intelligence Engine</title>
<meta name="viewport" content="width=device-width, initial-scale=1" />
<style>
body {{ font-family: system-ui, sans-serif; max-width: 600px; margin: 40px auto; padding: 0 20px; }}
li {{ margin-bottom: 8px; font-size: 15px; }} a {{ color: #2a78d6; }}
h2 {{ font-size: 16px; margin-top: 32px; }}
</style>
</head><body>
<h1>What's breaking out, by niche</h1>
<ul>{items}</ul>
{cross_niche_html}
</body></html>"""


@router.get("/state/{niche}", response_class=HTMLResponse)
async def state_page(niche: str, db: AsyncSession = Depends(get_db)):
    data = await _get_dashboard_data(db, niche)
    if niche not in data["niches"]:
        raise HTTPException(404, f"no tracked niche {niche!r}")
    method = "velocity_v1"
    benchmark = await niche_score_benchmark(db, method, niche)
    mood = await niche_mood(db, method, niche)
    insights = narrate_insights(data, benchmark, method)
    patterns = narrate_patterns(
        data.get("title_patterns", {}).get(method),
        data.get("keyword_trends", {}).get(method),
        mood,
    )
    return render_state_page(niche, data, insights, patterns)


@router.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
async def robots_txt():
    return "User-agent: *\nAllow: /\nSitemap: https://app.onavani.com/sitemap.xml\n"


@router.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml(db: AsyncSession = Depends(get_db)):
    data = await _get_dashboard_data(db, None)
    urls = ["https://app.onavani.com/state"] + [
        f"https://app.onavani.com/state/{n}" for n in data["niches"]
    ]
    body = "".join(f"<url><loc>{u}</loc></url>" for u in urls)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>'
    return Response(content=xml, media_type="application/xml")


@router.get("/social/card.png", include_in_schema=False)
async def public_social_card(
    niche: str | None = None,
    slide: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """Same three card types as /admin/social-caption/card.png, deliberately
    public and unauthenticated — Instagram's own servers fetch this URL
    directly when publishing a carousel (app/instagram.py), and can't carry
    the admin's HTTP Basic credentials. The content here isn't sensitive:
    it's exactly what's about to be (or already is) posted publicly."""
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


@router.get("/api/videos/{video_id}/trend")
async def video_trend(
    video_id: str, method: str = "velocity_v1", db: AsyncSession = Depends(get_db)
):
    """A video's full score history across every scoring run, plus its
    channel's baseline history over the same window — lets the trend modal
    show not just "this video is at 45x" but "was it always this high, and
    is the channel's whole baseline moving too." Also returns momentum
    (latest run vs. the one before it — free, already in score_history)
    and niche_rank (this video's standing among its niche's current
    outliers — one extra scoped query, same definition as
    _compute_dashboard_data's, just for one video instead of a whole
    niche). No cache: single-video queries, fired only on modal/page
    open, not on every 30s dashboard poll."""
    video = (
        await db.execute(select(Video).where(Video.id == video_id))
    ).scalar_one_or_none()
    if video is None:
        raise HTTPException(404, f"no video with id {video_id!r}")
    channel = (
        await db.execute(select(Channel).where(Channel.id == video.channel_id))
    ).scalar_one_or_none()

    score_stmt = (
        select(OutlierScore.score, OutlierScore.scored_at, OutlierScore.is_outlier)
        .where(OutlierScore.video_id == video_id, OutlierScore.method == method)
        .order_by(OutlierScore.scored_at.asc())
    )
    score_rows = (await db.execute(score_stmt)).all()

    # OutlierScore.method ("velocity_v1"/"median_ratio_v1") and
    # ChannelBaseline.metric ("velocity"/"views") are two different naming
    # schemes for the same underlying metric — see analyze.py's METHODS
    # dict, {metric: method}. Reverse it to translate the query param.
    metric = METHOD_TO_METRIC.get(method)
    baseline_stmt = (
        select(ChannelBaseline.median_views, ChannelBaseline.computed_at)
        .where(
            ChannelBaseline.channel_id == video.channel_id,
            ChannelBaseline.metric == metric,
            ChannelBaseline.is_short == video.is_short,
        )
        .order_by(ChannelBaseline.computed_at.asc())
    )
    baseline_rows = (await db.execute(baseline_stmt)).all()

    latest_view_count = (
        await db.execute(
            select(StatSnapshot.view_count)
            .where(StatSnapshot.video_id == video_id)
            .order_by(StatSnapshot.captured_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    momentum = None
    if len(score_rows) >= 2:
        prev_score, prev_scored_at, _ = score_rows[-2]
        latest_score, _, _ = score_rows[-1]
        momentum = {
            "delta": round(latest_score - prev_score, 3),
            "direction": (
                "up" if latest_score > prev_score
                else "down" if latest_score < prev_score
                else "flat"
            ),
            "prev_score": round(prev_score, 3),
            "prev_scored_at": prev_scored_at.isoformat(),
        }

    niche_rank = None
    if channel is not None:
        niche_latest = (
            select(OutlierScore)
            .where(OutlierScore.method == method)
            .distinct(OutlierScore.video_id)
            .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
            .subquery()
        )
        niche_score = aliased(OutlierScore, niche_latest)
        niche_stmt = (
            select(niche_score.video_id, niche_score.score)
            .join(Video, Video.id == niche_score.video_id)
            .join(Channel, Channel.id == Video.channel_id)
            .where(Channel.niche == channel.niche, niche_score.is_outlier.is_(True))
            .order_by(niche_score.score.desc())
        )
        niche_rows = (await db.execute(niche_stmt)).all()
        for rank, (vid, _) in enumerate(niche_rows, start=1):
            if vid == video_id:
                niche_rank = {"rank": rank, "of": len(niche_rows)}
                break

    return {
        "video_id": video.id,
        "title": video.title,
        "url": f"https://youtube.com/watch?v={video.id}",
        "channel": channel.title if channel else None,
        "channel_id": video.channel_id,
        "niche": channel.niche if channel else None,
        "published_at": video.published_at,
        "is_short": video.is_short,
        "view_count": latest_view_count,
        "method": method,
        "momentum": momentum,
        "niche_rank": niche_rank,
        "is_outlier": score_rows[-1][2] if score_rows else False,
        "score_history": [
            {"score": round(s, 3), "scored_at": t.isoformat()} for s, t, _ in score_rows
        ],
        "baseline_history": [
            {"median": round(m, 3), "computed_at": t.isoformat()} for m, t in baseline_rows
        ],
    }


@router.get("/api/topics/{term}/trend")
async def topic_trend(
    term: str, niche: str, method: str = "velocity_v1", db: AsyncSession = Depends(get_db)
):
    """Roadmap M3: a topic's video-mention-count history within one niche,
    same shape/role as /api/videos/{id}/trend just keyed by topic+niche
    instead of by video. The dashboard's own Trending Topics card gets
    this inline (see _compute_dashboard_data's keyword_trends
    enrichment) — this standalone endpoint exists for API completeness
    and for looking up a topic's history outside that one card's
    already-limited term list."""
    topic = (await db.execute(select(Topic).where(Topic.term == term))).scalar_one_or_none()
    if topic is None:
        raise HTTPException(404, f"no recorded history for topic {term!r}")
    rows = (
        await db.execute(
            select(TopicTrend.period_start, TopicTrend.video_count)
            .where(
                TopicTrend.topic_id == topic.id,
                TopicTrend.niche == niche,
                TopicTrend.method == method,
            )
            .order_by(TopicTrend.period_start)
        )
    ).all()
    return {
        "term": term,
        "niche": niche,
        "method": method,
        "history": [
            {"period_start": p.isoformat(), "video_count": c} for p, c in rows
        ],
    }


@router.get("/api/channels/{channel_id}/videos")
async def channel_videos(
    channel_id: str, method: str = "velocity_v1", db: AsyncSession = Depends(get_db)
):
    """This channel's own tracked videos — latest view count, latest score,
    a short view-count sparkline history, and breakout flag. Public, same
    trust level as /outliers' leaderboard — unlike the five Channel Insights
    endpoints below (similar/cadence/patterns/growth/recommendations), which
    stay paid. Powers /channel/{id}'s video table."""
    channel = (
        await db.execute(select(Channel).where(Channel.id == channel_id))
    ).scalar_one_or_none()
    if channel is None:
        raise HTTPException(404, f"no channel with id {channel_id!r}")

    latest_score = (
        select(OutlierScore)
        .where(OutlierScore.method == method)
        .distinct(OutlierScore.video_id)
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest_score)

    stmt = (
        select(Video, score.score, score.is_outlier)
        .outerjoin(score, score.video_id == Video.id)
        .where(Video.channel_id == channel_id)
        .order_by(Video.published_at.desc())
    )
    rows = (await db.execute(stmt)).all()

    video_ids = [v.id for v, _, _ in rows]
    history_by_video: dict[str, list[int]] = defaultdict(list)
    if video_ids:
        snap_stmt = (
            select(StatSnapshot.video_id, StatSnapshot.view_count)
            .where(StatSnapshot.video_id.in_(video_ids))
            .order_by(StatSnapshot.video_id, StatSnapshot.captured_at.asc())
        )
        for vid, views in (await db.execute(snap_stmt)).all():
            history_by_video[vid].append(views)

    videos = []
    for v, s, is_outlier in rows:
        history = history_by_video.get(v.id, [])
        videos.append({
            "video_id": v.id,
            "title": v.title,
            "url": f"https://youtube.com/watch?v={v.id}",
            "published_at": v.published_at,
            "is_short": v.is_short,
            "view_count": history[-1] if history else 0,
            "score": round(s, 2) if s is not None else None,
            "is_outlier": bool(is_outlier),
            "view_history": history[-10:],
        })

    return {
        "channel_id": channel.id,
        "channel_title": channel.title,
        "niche": channel.niche,
        "subscriber_count": channel.subscriber_count,
        "video_count": channel.video_count,
        "videos": videos,
    }


def _require_paid_subscriber(sub) -> None:
    """Shared gate for the Channel Insights modal's five endpoints
    (similar/cadence/patterns/growth/recommendations) — paid-only, real
    backend checks, not just a hidden UI button, since each of these is
    real per-request compute (several DB queries), not a static asset."""
    if sub is None:
        raise HTTPException(401, "sign in first")
    if not is_paid(sub):
        raise HTTPException(402, "upgrade required")


@router.get("/api/channels/{channel_id}/similar")
async def channel_similar(
    channel_id: str,
    limit: int = 5,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """Roadmap M5: crude Knowledge Graph output — "channels like this
    one," built from shared niche plus real topic overlap (see
    app/patterns.py's similar_channels). Improves as Video->Topic edges
    accumulate; a brand-new topic history means this degrades to
    same-niche-only, not an error."""
    _require_paid_subscriber(await get_current_subscriber(db, session))
    channel = (
        await db.execute(select(Channel).where(Channel.id == channel_id))
    ).scalar_one_or_none()
    if channel is None:
        raise HTTPException(404, f"no channel with id {channel_id!r}")
    similar = await similar_channels(db, channel_id, limit=limit)
    return {"channel_id": channel_id, "channel_title": channel.title, "similar": similar}


@router.get("/api/channels/{channel_id}/cadence")
async def channel_cadence_endpoint(
    channel_id: str,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """Roadmap M6: posting cadence + format mix for one channel — see
    app/creator.py's channel_cadence. No caching: cheap, indexed-by-
    channel_id query over Video, fired only on modal open."""
    _require_paid_subscriber(await get_current_subscriber(db, session))
    channel = (
        await db.execute(select(Channel).where(Channel.id == channel_id))
    ).scalar_one_or_none()
    if channel is None:
        raise HTTPException(404, f"no channel with id {channel_id!r}")
    return await channel_cadence(db, channel_id)


@router.get("/api/channels/{channel_id}/patterns")
async def channel_patterns(
    channel_id: str,
    method: str = "velocity_v1",
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """Roadmap M7: this channel's own title-pattern breakdown — same
    comparison app/patterns.py's title_pattern_stats already does
    niche-wide, just scoped to one channel's own scored videos instead."""
    _require_paid_subscriber(await get_current_subscriber(db, session))
    channel = (
        await db.execute(select(Channel).where(Channel.id == channel_id))
    ).scalar_one_or_none()
    if channel is None:
        raise HTTPException(404, f"no channel with id {channel_id!r}")
    return await title_pattern_stats(db, method, channel_id=channel_id)


@router.get("/api/channels/{channel_id}/growth")
async def channel_growth(
    channel_id: str,
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """Roadmap M9: subscriber growth trajectory for one channel — see
    app/creator.py's channel_growth_trajectory. No caching, same as
    cadence/similar: cheap, indexed-by-channel_id query, fired only on
    modal open."""
    _require_paid_subscriber(await get_current_subscriber(db, session))
    channel = (
        await db.execute(select(Channel).where(Channel.id == channel_id))
    ).scalar_one_or_none()
    if channel is None:
        raise HTTPException(404, f"no channel with id {channel_id!r}")
    return await channel_growth_trajectory(db, channel_id)


@router.get("/api/channels/{channel_id}/recommendations")
async def channel_recommendations(
    channel_id: str,
    method: str = "velocity_v1",
    session: str | None = Cookie(default=None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """Roadmap M11/M12 — System 5, Recommendation Engine: content-gap
    suggestions (what's trending in your niche that you haven't covered)
    and competitor-move alerts (what similar channels just broke out
    with) — see app/recommend.py."""
    _require_paid_subscriber(await get_current_subscriber(db, session))
    channel = (
        await db.execute(select(Channel).where(Channel.id == channel_id))
    ).scalar_one_or_none()
    if channel is None:
        raise HTTPException(404, f"no channel with id {channel_id!r}")
    return await recommendations_for_channel(db, channel_id, method=method)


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

    snap_stmt = (
        select(func.count())
        .select_from(StatSnapshot)
        .join(Video, Video.id == StatSnapshot.video_id)
    )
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
    score_cutoff = now - timedelta(days=SCORE_RANKING_LOOKBACK_DAYS)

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
            .where(OutlierScore.scored_at > score_cutoff)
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
    else:
        # Unscoped, this is every scored video across every niche — in
        # production that's grown to 13,000+ rows (7.9MB of JSON, the
        # actual cause of a multi-second, multi-megabyte /api/dashboard
        # load). A single niche stays a reasonable size on its own (the
        # cap only applies when niche is None); capped well above the
        # current real outlier count so real breakouts are never at risk
        # of falling off the list — is_outlier is score-driven, so
        # outliers cluster at the top of this score-desc order already.
        score_stmt = score_stmt.limit(DASHBOARD_ALL_NICHES_SCORE_LIMIT)
    score_rows = (await db.execute(score_stmt)).all()

    scores = [
        {
            "video_id": v.id,
            "channel_id": c.id,
            "niche": c.niche,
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

    # Rank among this video's *own niche*'s current outliers — cheap to add
    # since score_stmt above already pulled every niche's latest scores
    # (niche filtering only narrows what's returned, not what's fetched
    # from the DB when niche=None), so this is a Python-side grouping over
    # data already in hand, not a second query. Scoped to is_outlier=True
    # rows only — "#1 of 12 breakouts", not a rank among the whole scored
    # corpus, matching how every other niche-relative KPI on this dashboard
    # already defines "the pool" (see app/patterns.py, app/social.py).
    niche_rank_pools: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for item in scores:
        if item["is_outlier"]:
            niche_rank_pools[(item["niche"], item["method"])].append(item)
    for pool in niche_rank_pools.values():
        pool.sort(key=lambda item: item["score"], reverse=True)
        total = len(pool)
        for rank, item in enumerate(pool, start=1):
            item["niche_rank"] = {"rank": rank, "of": total}
    for item in scores:
        item.setdefault("niche_rank", None)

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

    title_patterns = {
        method: await title_pattern_stats(db, method, niche) for method in METHOD_TO_METRIC
    }
    keyword_trends = {
        method: await _cached_trending_keywords(db, method, niche) for method in METHOD_TO_METRIC
    }

    # Roadmap M3: persist this week's keyword_trends as TopicTrend rows,
    # then enrich each entry with its own recent history — only for a
    # real, single niche. Pooling every niche together (niche is None,
    # the "all niches" view) can't produce a coherent per-topic story any
    # more than the patterns-story narrative can (see dashboard.html's
    # renderPatternsStory, which has the same guard) — persisting pooled
    # "topics" would poison per-niche trend history with unrelated noise.
    cross_niche = []
    if niche is not None:
        for method, keywords in keyword_trends.items():
            await record_weekly_topic_trends(db, niche, method, keywords)
            histories = await topic_trend_histories(
                db, niche, method, [k["term"] for k in keywords]
            )
            for kw in keywords:
                kw["history"] = histories.get(kw["term"], [])
    else:
        # Roadmap M4: cross-niche correlation only makes sense from the
        # all-niches vantage point — a single niche already knows its own
        # topics; "this is also trending in Y" is what's new here.
        cross_niche = await cross_niche_topics(db, method="velocity_v1")

    # Roadmap M8: "you don't track this channel yet, but it just broke
    # out" alerts — non-dismissed DiscoveredVideo rows, scoped to the
    # current niche the same way everything else on this payload is.
    # Empty until video_discovery_enabled is turned on in /settings (off
    # by default, same convention as every other backfill job) and a
    # scan has actually run.
    discovered_stmt = (
        select(DiscoveredVideo)
        .where(DiscoveredVideo.dismissed.is_(False))
        .order_by(DiscoveredVideo.breakout_ratio.desc())
        .limit(10)
    )
    if niche is not None:
        discovered_stmt = discovered_stmt.where(DiscoveredVideo.niche == niche)
    discovered_rows = (await db.execute(discovered_stmt)).scalars().all()
    discovered_videos = [
        {
            "video_id": d.video_id,
            "url": f"https://youtube.com/watch?v={d.video_id}",
            "channel_title": d.channel_title,
            "niche": d.niche,
            "title": d.title,
            "view_count": d.view_count,
            "subscriber_count": d.subscriber_count,
            "breakout_ratio": round(d.breakout_ratio, 2),
            "published_at": d.published_at.isoformat(),
        }
        for d in discovered_rows
    ]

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
        "title_patterns": title_patterns,
        "keyword_trends": keyword_trends,
        "cross_niche_topics": cross_niche,
        "discovered_videos": discovered_videos,
    }
