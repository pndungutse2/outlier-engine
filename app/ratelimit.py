"""In-memory per-IP rate limiting. The Dockerfile runs uvicorn with no
--workers flag (single process) and there's no Redis in this stack, so a
plain in-process counter is enough — no shared-state infra needed.

Three tiers, keyed by request path:
- LOGIN_PATH (/auth/request-link): tighter than the default, on top of
  app/auth.py's existing per-email 60s cooldown — that cooldown stops
  spamming one address, not a script cycling through many addresses from
  one IP.
- STRICT_PREFIXES (/admin, /jobs): HTTP Basic Auth (app/admin_auth.py)
  has no account lockout of its own, so this is what makes credential
  guessing impractical.
- everything else: a generous default sized well above real usage —
  dashboard.html polls every 30s (POLL_MS) normally, every 4s
  (GATE_POLL_MS) while the sign-in gate is open, and a page load fires a
  handful of requests at once. Sized to never trip on a shared office/
  NAT IP with several tabs open, only on actual scripted abuse.
"""

import time
from collections import defaultdict, deque

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

DEFAULT_LIMIT = 200
DEFAULT_WINDOW = 60

STRICT_LIMIT = 30
STRICT_WINDOW = 60
STRICT_PREFIXES = ("/admin", "/jobs")

LOGIN_LIMIT = 10
LOGIN_WINDOW = 60
LOGIN_PATH = "/auth/request-link"

EXEMPT_PATHS = {"/health"}  # Railway's own liveness probe — never throttle this

# One dict entry per (tier, IP) ever seen — unbounded over the life of
# the process. Fine at this app's current traffic; if that changes, evict
# idle keys instead of letting this grow forever.
_buckets: dict[str, deque[float]] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    """Railway sits in front of this app as the only ingress (one proxy
    hop), so the entry it appends is the last value in X-Forwarded-For —
    trusting the first entry instead would let a client set its own
    earlier hop and spoof the IP this limiter keys on."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def _allow(key: str, limit: int, window: int) -> bool:
    now = time.monotonic()
    bucket = _buckets[key]
    while bucket and now - bucket[0] > window:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path in EXEMPT_PATHS:
            return await call_next(request)

        ip = _client_ip(request)
        if path == LOGIN_PATH:
            ok = _allow(f"login:{ip}", LOGIN_LIMIT, LOGIN_WINDOW)
        elif path.startswith(STRICT_PREFIXES):
            ok = _allow(f"strict:{ip}", STRICT_LIMIT, STRICT_WINDOW)
        else:
            ok = _allow(f"default:{ip}", DEFAULT_LIMIT, DEFAULT_WINDOW)

        if not ok:
            return JSONResponse(
                {"detail": "too many requests"},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        return await call_next(request)
