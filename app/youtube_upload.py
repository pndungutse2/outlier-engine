"""YouTube video upload — a different auth model from app/youtube.py's
read-only API-key client. videos.insert needs OAuth 2.0 user consent for
the channel itself: a Google Cloud OAuth client (client_id/secret) plus a
long-lived refresh_token from a one-time consent flow, both in
app/config.py. Empty client_id = uploads disabled, same
graceful-degradation pattern as everywhere else in this app.

Quota note: a single video upload costs 1,600 of the default 10,000
units/day quota (the same quota app/youtube.py's channel refresh/discovery
jobs already draw from) — worth watching if this ever runs more than a
few times a day.
"""

import json

import httpx

from app.config import settings

TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"

# "People & Blogs" — the closest generic fit for data-driven creator-economy
# content; YouTube requires *some* categoryId, this just isn't a load-bearing
# choice the way privacy status below is.
CATEGORY_ID = "22"

# YouTube force-locks every video uploaded via an unverified API project
# (any OAuth client that hasn't passed Google's compliance audit for the
# youtube.upload scope) to "private", silently overriding whatever
# privacyStatus is requested here — so this is set to what will actually
# happen, not "unlisted" as an unfulfilled request. Private videos are
# still fully visible/manageable from YouTube Studio by the channel owner;
# promote individual ones to Public/Unlisted by hand there once you trust
# a run's output. Once the API project passes Google's audit (a separate,
# optional step — ask the operator if that's worth pursuing), change this
# to "unlisted" and it'll actually take effect.
UPLOAD_PRIVACY_STATUS = "private"


class YouTubeNotConfigured(Exception):
    """YOUTUBE_OAUTH_CLIENT_ID/SECRET/REFRESH_TOKEN not fully set."""


class YouTubeUploadError(Exception):
    """The OAuth token refresh or the upload itself failed."""


def is_configured() -> bool:
    """Lets callers (the admin endpoint) skip expensive work — assembling
    the slideshow video — before finding out uploading isn't even set up
    yet."""
    return bool(
        settings.youtube_oauth_client_id
        and settings.youtube_oauth_client_secret
        and settings.youtube_oauth_refresh_token
    )


def _require_config() -> tuple[str, str, str]:
    cid = settings.youtube_oauth_client_id
    secret = settings.youtube_oauth_client_secret
    refresh = settings.youtube_oauth_refresh_token
    if not cid or not secret or not refresh:
        raise YouTubeNotConfigured(
            "YOUTUBE_OAUTH_CLIENT_ID, YOUTUBE_OAUTH_CLIENT_SECRET, and "
            "YOUTUBE_OAUTH_REFRESH_TOKEN must all be set"
        )
    return cid, secret, refresh


async def _get_access_token(client: httpx.AsyncClient) -> str:
    cid, secret, refresh = _require_config()
    resp = await client.post(
        TOKEN_URL,
        data={
            "client_id": cid,
            "client_secret": secret,
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        },
    )
    data = resp.json()
    if resp.status_code >= 400 or "access_token" not in data:
        raise YouTubeUploadError(f"token refresh failed: {data}")
    return data["access_token"]


async def upload_short(video_bytes: bytes, title: str, description: str) -> dict:
    """Uploads video_bytes (an MP4, already 9:16 vertical and under 60s —
    see app/shorts.py) via a single-request multipart/related upload.
    Fine for these small (a few MB, ~35s) slideshow videos; a real
    resumable upload isn't worth the extra protocol complexity at this
    size. Returns {"video_id": ..., "url": ...}."""
    async with httpx.AsyncClient(timeout=60) as client:
        access_token = await _get_access_token(client)

        metadata = {
            "snippet": {
                "title": title[:100],  # YouTube's own title length cap
                "description": description,
                "tags": ["outlier intelligence engine", "youtube analytics", "shorts"],
                "categoryId": CATEGORY_ID,
            },
            "status": {"privacyStatus": UPLOAD_PRIVACY_STATUS, "selfDeclaredMadeForKids": False},
        }
        boundary = "outlier_shorts_upload_boundary"
        body = (
            f"--{boundary}\r\n"
            f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(metadata)}\r\n"
            f"--{boundary}\r\n"
            f"Content-Type: video/mp4\r\n\r\n"
        ).encode() + video_bytes + f"\r\n--{boundary}--\r\n".encode()

        resp = await client.post(
            UPLOAD_URL,
            params={"uploadType": "multipart", "part": "snippet,status"},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": f"multipart/related; boundary={boundary}",
            },
            content=body,
        )
        data = resp.json()
        if resp.status_code >= 400 or "id" not in data:
            raise YouTubeUploadError(f"upload failed: {data}")

        video_id = data["id"]
        return {"video_id": video_id, "url": f"https://youtube.com/shorts/{video_id}"}
