"""Magic-link auth for regular (non-admin) users — no passwords.

Requesting a link upserts the Subscriber (same table the newsletter banner
writes to — a logged-in user IS a subscriber). Clicking the emailed link
creates a UserSession and the caller sets it as an HttpOnly cookie. See
app/admin_auth.py for the separate, unrelated operator-access path.
"""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import LoginToken, Subscriber, UserSession
from app.notify import send_welcome_email
from app.subscribers import subscribe as subscribe_email

SESSION_COOKIE = "session"
LOGIN_TOKEN_TTL = timedelta(minutes=15)
SESSION_TTL = timedelta(days=30)
REQUEST_COOLDOWN = timedelta(seconds=60)
# The dashboard re-checks /auth/me every 30s while a tab is open (see the
# poll cycle in dashboard.html) — 90s gives that a buffer before "online"
# flips off, without calling someone online long after they've left.
ONLINE_THRESHOLD = timedelta(seconds=90)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def create_login_token(db: AsyncSession, email: str, name: str | None = None) -> str | None:
    """Upserts the subscriber and issues a login token — unless one was
    already issued in the last minute, in which case returns None so the
    caller can respond identically either way (no repeat-click spam,
    no signal about whether this email already has an account). name is
    optional and only ever fills in a blank — subscribe_email() never
    overwrites an existing name with None, so a returning user typing
    their email again without re-entering their name doesn't erase it."""
    email = email.strip().lower()
    recent = (
        await db.execute(
            select(LoginToken)
            .where(
                LoginToken.email == email,
                LoginToken.created_at >= datetime.now(UTC) - REQUEST_COOLDOWN,
            )
            .order_by(LoginToken.created_at.desc())
        )
    ).scalars().first()
    if recent:
        return None

    await subscribe_email(db, email, name, None, source="login")
    token = secrets.token_urlsafe(32)
    db.add(LoginToken(email=email, token=token, expires_at=datetime.now(UTC) + LOGIN_TOKEN_TTL))
    await db.commit()
    return token


async def verify_login_token(db: AsyncSession, token: str) -> str | None:
    """Marks the token used and creates a session. Returns the raw session
    cookie value, or None if the token is missing/expired/already used.
    The very first successful verify for a subscriber (welcomed_at still
    unset) also fires the welcome email — every login after that is a
    no-op on this front, not a re-send."""
    row = (
        await db.execute(select(LoginToken).where(LoginToken.token == token))
    ).scalar_one_or_none()
    now = datetime.now(UTC)
    if not row or row.used_at is not None or row.expires_at < now:
        return None
    row.used_at = now

    sub = (
        await db.execute(select(Subscriber).where(Subscriber.email == row.email))
    ).scalar_one_or_none()
    if not sub:
        return None

    session_token = secrets.token_urlsafe(32)
    db.add(
        UserSession(
            subscriber_id=sub.id,
            token_hash=_hash(session_token),
            expires_at=now + SESSION_TTL,
        )
    )
    is_first_ever_login = sub.welcomed_at is None
    if is_first_ever_login:
        sub.welcomed_at = now
    await db.commit()
    if is_first_ever_login:
        await send_welcome_email(sub.email, sub.name)
    return session_token


async def get_current_subscriber(db: AsyncSession, session_cookie: str | None) -> Subscriber | None:
    """Also stamps last_seen_at — this is the only place presence gets
    updated, so "online now" in /admin is only as fresh as the last time
    the caller's browser checked its own session (see dashboard.html's poll)."""
    if not session_cookie:
        return None
    row = (
        await db.execute(select(UserSession).where(UserSession.token_hash == _hash(session_cookie)))
    ).scalar_one_or_none()
    if not row or row.expires_at < datetime.now(UTC):
        return None
    sub = await db.get(Subscriber, row.subscriber_id)
    if sub:
        sub.last_seen_at = datetime.now(UTC)
        await db.commit()
    return sub


async def destroy_session(db: AsyncSession, session_cookie: str | None) -> None:
    if not session_cookie:
        return
    row = (
        await db.execute(select(UserSession).where(UserSession.token_hash == _hash(session_cookie)))
    ).scalar_one_or_none()
    if row:
        await db.delete(row)
        await db.commit()
