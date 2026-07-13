"""Downloads a tracked video's actual file via yt-dlp — same anti-bot
cookie/PO-token setup as app/transcribe.py's audio-only extraction, just
requesting video+audio instead of audio-only. Lets an operator watch (or
review before commenting on) a tracked breakout locally, without opening
YouTube by hand. app/transcribe.py's ffmpeg dependency (already in the
Dockerfile for the Shorts pipeline) is what lets yt-dlp mux separate
video/audio adaptive streams into one file here.
"""

import asyncio
import os
import shutil
import tempfile

from app.config import settings
from app.transcribe import _cookiefile_path

# Capped at 1080p — full original quality isn't needed to watch a video
# before deciding whether to comment on it, and keeps downloads fast and
# reasonably sized for what's meant to be a quick admin utility.
FORMAT = "best[height<=1080]/best"


def _download_video_sync(video_id: str) -> str:
    import yt_dlp

    tmp_dir = tempfile.mkdtemp(prefix="video_dl_")
    ydl_opts = {
        "format": FORMAT,
        "outtmpl": os.path.join(tmp_dir, "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "merge_output_format": "mp4",
    }
    cookiefile = _cookiefile_path()
    if cookiefile:
        ydl_opts["cookiefile"] = cookiefile
    if settings.yt_dlp_pot_provider_url:
        ydl_opts["extractor_args"] = {
            "youtubepot-bgutilhttp": {"base_url": [settings.yt_dlp_pot_provider_url]}
        }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([f"https://www.youtube.com/watch?v={video_id}"])
    files = os.listdir(tmp_dir)
    if not files:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError("yt-dlp produced no video file")
    return os.path.join(tmp_dir, files[0])


async def download_video(video_id: str) -> str:
    """Returns the local temp file path. The caller owns cleanup of that
    file's parent directory once it's done serving the response."""
    return await asyncio.to_thread(_download_video_sync, video_id)
