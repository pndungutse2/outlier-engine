"""Instagram Graph API client — publishes the carousel app/social.py builds.
Meta's Content Publishing flow, not a browser/private-API automation: create
one container per image, wait for each to finish processing, create a parent
carousel container referencing them, wait for that, then publish. Requires
INSTAGRAM_ACCESS_TOKEN (long-lived, instagram_business_content_publish scope)
and INSTAGRAM_BUSINESS_ACCOUNT_ID — see app/config.py. Empty token = posting
disabled, same graceful-degradation pattern as Stripe/OpenAI/SMTP elsewhere
in this app.
"""

import asyncio

import httpx

from app.config import settings

GRAPH_API_BASE = "https://graph.facebook.com/v25.0"

# Instagram's own hard cap on carousel size — see app/social.py's
# carousel_slides(), which trims to this before we ever get here.
MAX_CAROUSEL_ITEMS = 10

# A container's processing is normally sub-second for a plain image (no
# transcoding needed, unlike video), but Instagram's own servers have to
# fetch the URL and validate it — polling instead of assuming instant.
_POLL_INTERVAL_SECONDS = 2
_POLL_TIMEOUT_SECONDS = 60


class InstagramNotConfigured(Exception):
    """INSTAGRAM_ACCESS_TOKEN or INSTAGRAM_BUSINESS_ACCOUNT_ID unset."""


class InstagramPublishError(Exception):
    """Graph API returned an error, or a container never reached FINISHED."""


def _require_config() -> tuple[str, str]:
    token, ig_id = settings.instagram_access_token, settings.instagram_business_account_id
    if not token or not ig_id:
        raise InstagramNotConfigured(
            "INSTAGRAM_ACCESS_TOKEN and INSTAGRAM_BUSINESS_ACCOUNT_ID must both be set"
        )
    return token, ig_id


async def _create_container(client: httpx.AsyncClient, ig_id: str, token: str, **params) -> str:
    resp = await client.post(
        f"{GRAPH_API_BASE}/{ig_id}/media", params={**params, "access_token": token}
    )
    data = resp.json()
    if resp.status_code >= 400 or "id" not in data:
        raise InstagramPublishError(f"container creation failed: {data}")
    return data["id"]


async def _wait_until_finished(client: httpx.AsyncClient, container_id: str, token: str) -> None:
    """Polls status_code (IN_PROGRESS -> FINISHED) — ERROR/EXPIRED raise
    immediately rather than being retried; those aren't transient."""
    elapsed = 0.0
    while elapsed < _POLL_TIMEOUT_SECONDS:
        resp = await client.get(
            f"{GRAPH_API_BASE}/{container_id}",
            params={"fields": "status_code", "access_token": token},
        )
        data = resp.json()
        status = data.get("status_code")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise InstagramPublishError(f"container {container_id} failed: {data}")
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)
        elapsed += _POLL_INTERVAL_SECONDS
    raise InstagramPublishError(f"container {container_id} never finished processing (timed out)")


async def publish_carousel(image_urls: list[str], caption: str) -> dict:
    """Publishes image_urls (each a fully-qualified public URL — Instagram's
    servers fetch them directly, no upload) as one carousel post with
    caption. Returns {"post_id": ..., "permalink": ...} on success; raises
    InstagramNotConfigured or InstagramPublishError otherwise."""
    if len(image_urls) < 2:
        raise InstagramPublishError("a carousel needs at least 2 images")
    if len(image_urls) > MAX_CAROUSEL_ITEMS:
        raise InstagramPublishError(
            f"{len(image_urls)} images exceeds Instagram's {MAX_CAROUSEL_ITEMS}-item carousel limit"
        )
    token, ig_id = _require_config()

    async with httpx.AsyncClient(timeout=30) as client:
        child_ids = []
        for url in image_urls:
            child_id = await _create_container(
                client, ig_id, token, image_url=url, is_carousel_item="true"
            )
            await _wait_until_finished(client, child_id, token)
            child_ids.append(child_id)

        parent_id = await _create_container(
            client, ig_id, token,
            media_type="CAROUSEL", children=",".join(child_ids), caption=caption,
        )
        await _wait_until_finished(client, parent_id, token)

        resp = await client.post(
            f"{GRAPH_API_BASE}/{ig_id}/media_publish",
            params={"creation_id": parent_id, "access_token": token},
        )
        data = resp.json()
        if resp.status_code >= 400 or "id" not in data:
            raise InstagramPublishError(f"publish failed: {data}")
        post_id = data["id"]

        permalink = None
        try:
            perma_resp = await client.get(
                f"{GRAPH_API_BASE}/{post_id}", params={"fields": "permalink", "access_token": token}
            )
            permalink = perma_resp.json().get("permalink")
        except httpx.HTTPError:
            pass  # the post itself succeeded; a missing permalink isn't fatal

        return {"post_id": post_id, "permalink": permalink}
