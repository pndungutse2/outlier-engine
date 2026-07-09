"""Operator-only access: HTTP Basic Auth, browser-native.

Replaces the old X-Job-Token bearer header — the browser handles credential
storage/resending itself (no plaintext token sitting in localStorage, no
custom header wiring in the frontend). One credential guards /jobs/*,
/admin/*, and the /settings page itself; there's no separate "admin user"
table on purpose — this is operator access to the service, not a product
account. See app/auth.py for the unrelated, unprivileged user login.
"""

import secrets

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.config import settings

_security = HTTPBasic()


def require_admin(credentials: HTTPBasicCredentials = Depends(_security)) -> None:
    valid_user = secrets.compare_digest(credentials.username, settings.admin_username)
    valid_pass = bool(settings.admin_password) and secrets.compare_digest(
        credentials.password, settings.admin_password
    )
    if not (valid_user and valid_pass):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
