Drop 3-5 short (60-90s, loopable), instrumental `.mp3` tracks here.

Source: YouTube Studio's Audio Library (studio.youtube.com → Audio
Library) — filter to tracks marked free with **no attribution
required**, since an on-screen attribution requirement would clash with
the video's own text. There's no public API for this library, so
there's no way to fetch these automatically; they have to be downloaded
by hand.

Empty folder = no music (`app/music.py`'s `is_configured()`) — Shorts
still render fine, just silent apart from narration, same as before
this existed.
