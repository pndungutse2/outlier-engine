"""AI voiceover narration for YouTube Shorts (app/shorts.py) — OpenAI TTS
reads out each slide's actual story instead of licensed background music,
which this app has no way to source or license from here. Same
graceful-degradation shape as everywhere else: empty OPENAI_API_KEY means
Shorts render silent, exactly like before this module existed.
"""

from app.config import settings
from app.digest import _niche_title

TTS_MODEL = "tts-1"
TTS_VOICE = "onyx"


def is_configured() -> bool:
    return bool(settings.openai_api_key)


def slide_narration_text(slide: dict, items: list[dict], items_by_niche: dict) -> str:
    """One natural spoken line per slide — not the card's visual text
    verbatim (that's written to be read on screen, not read aloud)."""
    if slide["key"] == "follow":
        return "Follow for daily breakout reports."
    if slide["key"] == "overview":
        n = len(items)
        word = "sector" if n == 1 else "sectors"
        return f"Here's what's breaking out right now, across {n} {word}."
    item = items_by_niche[slide["niche"]]
    score = item["score"]
    mult = f"{score:.0f}" if score >= 10 else f"{score:.1f}"
    return (
        f"{_niche_title(slide['niche'])}: \"{item['title']}\" on {item['channel']}, "
        f"running at {mult} times its normal pace."
    )


async def synthesize(text: str) -> bytes:
    """One slide's narration line -> mp3 bytes. Only ever called after
    is_configured() has already gated the caller."""
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=settings.openai_api_key)
    async with client.audio.speech.with_streaming_response.create(
        model=TTS_MODEL, voice=TTS_VOICE, input=text, response_format="mp3"
    ) as response:
        return await response.read()
