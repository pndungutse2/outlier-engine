"""Outlier Intelligence Engine — API entrypoint.

Milestone 0: skeleton. One job: prove the stack is alive end-to-end
(API up, DB reachable, deployed to a live URL).
"""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.admin import router as admin_router
from app.api import router as api_router
from app.config import settings
from app.db import engine, wait_for_db
from app.jobs import router as jobs_router
from app.ratelimit import RateLimitMiddleware
from app.scheduler import HEARTBEAT_MINUTES, create_scheduler

logger = logging.getLogger("uvicorn.error")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: wait for the DB to accept connections (Railway's private network
    # can lag a few seconds behind container boot).
    await wait_for_db()
    # Then start the periodic refresh+rescore job (no-op unless enabled + keyed).
    scheduler = create_scheduler()
    if scheduler is not None:
        scheduler.start()
        logger.info(
            "Scheduler started: heartbeat every %dm (timing from app_settings)", HEARTBEAT_MINUTES
        )
    yield
    # Shutdown: stop the scheduler, then dispose of the DB connection pool cleanly.
    if scheduler is not None:
        scheduler.shutdown(wait=False)
    await engine.dispose()


app = FastAPI(
    title="Outlier Intelligence Engine",
    description="Baseline-relative anomaly detection on social engagement data.",
    version="0.1.0",
    lifespan=lifespan,
)

# Lets the marketing landing page (a separate domain) pull live stats
# (channel/niche counts) from /api/dashboard client-side, so those numbers
# never go stale in a static PHP file. /api/dashboard is already public,
# unauthenticated, read-only data — CORS only affects whether a *browser*
# lets JS on another origin read the response; it grants no server-side
# access beyond what curl already has today.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://oie.onavani.com", "https://app.onavani.com"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

# Added last so it's the outermost layer (Starlette runs middleware in
# reverse-add order) — abusive requests get rejected before CORS or
# routing does any work. See app/ratelimit.py for the per-path tiers.
app.add_middleware(RateLimitMiddleware)

# PWA icon assets (app/static/icons/*.png) — the one genuine "folder of
# static binary files" in this app; everywhere else a page gets its own
# explicit route (see app/api.py's /dashboard, /channel/{id}, etc.) since
# those are curated pages, not a directory of interchangeable assets.
app.mount(
    "/static/icons", StaticFiles(directory=Path(__file__).parent / "static" / "icons"), name="icons"
)

app.include_router(jobs_router)
app.include_router(admin_router)
app.include_router(api_router)


@app.get("/", include_in_schema=False)
async def root():
    # app.onavani.com is the custom domain end users land on (the landing
    # page's CTAs point at /dashboard directly, but a bare visit to the
    # root — someone typing the domain by hand, or an old bookmark —
    # should land on the product, not a raw status blob. /health remains
    # the real liveness/DB-connectivity check for monitoring.
    return RedirectResponse(url="/dashboard")


@app.get("/status", include_in_schema=False)
async def service_status():
    return {
        "service": "outlier-engine",
        "version": app.version,
        "env": settings.app_env,
        "docs": "/docs",
    }


@app.get("/health")
async def health(response: Response):
    """Liveness + DB connectivity check. Used by Docker healthcheck and the host."""
    checks = {"api": "ok", "database": "ok"}
    error = None
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        logger.exception("Health check: database unreachable")
        checks["database"] = "unreachable"
        error = f"{type(exc).__name__}: {exc}"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    body = {"status": "ok" if checks["database"] == "ok" else "degraded", "checks": checks}
    if error is not None and settings.app_env != "production":
        body["error"] = error
        # Surface the target host (no credentials) to debug DNS/config issues.
        body["db_host"] = f"{engine.url.host}:{engine.url.port}"
    return body
