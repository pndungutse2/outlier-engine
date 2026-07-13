"""YouTube Data API v3 client — quota-aware by design.

Quota economics (10,000 units/day free):
    search.list          = 100 units  <- NEVER in the daily loop; seed discovery only
    channels.list        = 1 unit  (up to 50 ids per call)
    playlistItems.list   = 1 unit  (50 items per page)
    videos.list          = 1 unit  (up to 50 ids per call)

Daily refresh of 100 channels ≈ 100 playlist calls + ~20 video-stats batches
+ 2 channel-stats batches (channels.list in batches of 50, added for roadmap
M2's subscriber-history tracking — app/ingest.py's refresh_channel_stats())
≈ 122 units.
"""

import re

import httpx

from app.config import settings

BASE = "https://www.googleapis.com/youtube/v3"

QUOTA_COSTS = {"search": 100, "channels": 1, "playlistItems": 1, "videos": 1}

_DURATION_RE = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")

SHORT_MAX_SECONDS = 180  # YouTube Shorts limit as of late 2024


def parse_duration(iso: str) -> int | None:
    """'PT1H2M3S' -> 3723 seconds."""
    m = _DURATION_RE.fullmatch(iso or "")
    if not m:
        return None
    h, mi, s = (int(g) if g else 0 for g in m.groups())
    return h * 3600 + mi * 60 + s


def chunked(items: list, n: int = 50):
    for i in range(0, len(items), n):
        yield items[i : i + n]


class YouTubeClient:
    """Thin async wrapper. Tracks quota spent per instance so jobs can log it."""

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or settings.youtube_api_key
        if not self.api_key:
            raise RuntimeError("YOUTUBE_API_KEY is not set")
        self.quota_used = 0
        self._client = httpx.AsyncClient(timeout=20)

    async def _get(self, endpoint: str, **params) -> dict:
        params["key"] = self.api_key
        resp = await self._client.get(f"{BASE}/{endpoint}", params=params)
        self.quota_used += QUOTA_COSTS.get(endpoint, 1)
        resp.raise_for_status()
        return resp.json()

    async def channels_by_handles(self, handles: list[str]) -> list[dict]:
        """Resolve @handles to full channel resources. 1 unit per handle
        (forHandle accepts a single handle per call)."""
        out = []
        for handle in handles:
            data = await self._get(
                "channels",
                part="snippet,statistics,contentDetails",
                forHandle=handle.lstrip("@"),
            )
            out.extend(data.get("items", []))
        return out

    async def search_channels(self, query: str, max_results: int = 25) -> list[str]:
        """Channel ids matching a keyword search — for discovery, not the daily
        loop. 100 units per call regardless of maxResults, so callers should
        budget query counts carefully."""
        data = await self._get(
            "search",
            part="snippet",
            q=query,
            type="channel",
            maxResults=min(max_results, 50),
        )
        return [
            it["id"]["channelId"]
            for it in data.get("items", [])
            if it.get("id", {}).get("channelId")
        ]

    async def search_videos(
        self, query: str, max_results: int = 25, published_after: str | None = None
    ) -> list[str]:
        """Video ids matching a keyword search, most-viewed first — roadmap
        M8's video-level discovery (finding breakout videos on channels we
        don't track yet), not the daily loop. Same 100-unit cost as
        search_channels regardless of maxResults; published_after (RFC
        3339, e.g. "2026-07-01T00:00:00Z") bounds the search to recent
        uploads so a niche's whole upload history isn't reconsidered every
        pass."""
        params = {
            "part": "snippet",
            "q": query,
            "type": "video",
            "order": "viewCount",
            "maxResults": min(max_results, 50),
        }
        if published_after is not None:
            params["publishedAfter"] = published_after
        data = await self._get("search", **params)
        return [
            it["id"]["videoId"] for it in data.get("items", []) if it.get("id", {}).get("videoId")
        ]

    async def channels_by_ids(self, ids: list[str]) -> list[dict]:
        out = []
        for batch in chunked(ids):
            data = await self._get(
                "channels",
                part="snippet,statistics,contentDetails",
                id=",".join(batch),
                maxResults=50,
            )
            out.extend(data.get("items", []))
        return out

    async def recent_upload_ids(self, uploads_playlist_id: str, limit: int = 50) -> list[str]:
        """Video ids from a channel's uploads playlist, newest first. 1 unit/page."""
        data = await self._get(
            "playlistItems",
            part="contentDetails",
            playlistId=uploads_playlist_id,
            maxResults=min(limit, 50),
        )
        return [it["contentDetails"]["videoId"] for it in data.get("items", [])]

    async def videos_by_ids(self, ids: list[str]) -> list[dict]:
        """Full video resources incl. statistics + duration. 1 unit per 50 ids."""
        out = []
        for batch in chunked(ids):
            data = await self._get(
                "videos",
                part="snippet,statistics,contentDetails",
                id=",".join(batch),
                maxResults=50,
            )
            out.extend(data.get("items", []))
        return out

    async def close(self):
        await self._client.aclose()
