"""Background music for YouTube Shorts (app/shorts.py) — mixed at low
volume under the narration. No public API exists for sourcing licensed
tracks (see app/narration.py's docstring for why voiceover was used
instead, originally); getting real files means an operator manually
downloading a handful from YouTube Studio's own Audio Library
(studio.youtube.com — filtered to tracks that don't require on-screen
attribution) and dropping them in app/assets/music/. Empty folder = no
music, same graceful-degradation shape as everywhere else in this app —
a Short still renders fine, just without a track underneath.
"""

import random
from pathlib import Path

MUSIC_DIR = Path(__file__).parent / "assets" / "music"


def is_configured() -> bool:
    return MUSIC_DIR.is_dir() and any(MUSIC_DIR.glob("*.mp3"))


def pick_track() -> Path:
    """Random, not deterministic — unlike narration's pick_variant, a
    Short only renders once per upload, so there's no "same content,
    same render" flicker risk to guard against by seeding the choice."""
    tracks = list(MUSIC_DIR.glob("*.mp3"))
    return random.choice(tracks)
