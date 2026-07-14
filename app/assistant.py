"""System 6 — the general AI Assistant (roadmap M13), the capstone
feature: open-ended tool-calling chat over Trend Engine (System 2),
Knowledge Graph (System 3), and Creator Intelligence (System 4) data,
instead of app/explain.py's single-purpose "why is this breaking out."
Deliberately built last — an assistant with nothing to query is a
chatbot, not intelligence, and everything it reads here (trending
keywords, channel cadence/growth, cross-niche correlation) already
exists and was verified independently in earlier milestones.

Stateless: conversation history is round-tripped through the client
(same shape OpenAI's own API uses) rather than persisted server-side —
a v1 capstone feature doesn't need chat history to survive a page
reload, and it avoids standing up a new table for something with no
other consumer yet.

Paid-only from v1: unlike app/explain.py's SubscriberUnlock ledger
(video-keyed, doesn't fit a chat question), and because a multi-round
tool-calling conversation costs meaningfully more per question than one
explanation — see app/api.py's /assistant/ask.
"""

import json
import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.config import settings
from app.creator import channel_cadence, channel_growth_trajectory
from app.models import Channel, OutlierScore, Video
from app.patterns import cross_niche_topics, niche_score_benchmark, trending_keywords

logger = logging.getLogger("uvicorn.error")

MODEL_NAME = "gpt-4o-mini"
MAX_TOOL_ROUNDS = 4  # bounds worst-case cost per question — a few lookups, then an answer
MAX_HISTORY_MESSAGES = 12  # caps how much prior conversation gets resent each turn

# $ per 1M tokens — used to turn OpenAI's real usage.prompt_tokens/
# completion_tokens (not an estimate) into a real dollar cost per
# question, for app/assistant_credit.py's monthly cap. Keyed by model
# name so a future MODEL_NAME change doesn't silently mis-price
# already-logged AssistantUsage rows for the old model.
MODEL_PRICING = {
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
}


def _cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    price = MODEL_PRICING.get(model)
    if price is None:
        logger.warning("No pricing entry for model %r — assistant usage logged as $0", model)
        return 0.0
    return (prompt_tokens * price["input"] + completion_tokens * price["output"]) / 1_000_000


SYSTEM_PROMPT = (
    "You are an analyst assistant for Outlier Intelligence Engine, a YouTube "
    "breakout-detection dashboard. Answer questions about tracked niches, "
    "channels, and trends using ONLY the tool results you're given — never "
    "invent channel names, statistics, or trends. Use a tool to look up real "
    "data before answering any factual question; don't guess. If a tool "
    "returns no data or an error, say so plainly instead of making something "
    "up. If the user names a channel, call find_channel first to resolve its "
    "id unless you already have it from earlier in the conversation. Keep "
    "answers concise (3-6 sentences unless the user asks for a list), and "
    "cite concrete numbers from tool results when you have them."
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "find_channel",
            "description": (
                "Look up a tracked YouTube channel by name (partial match ok). "
                "Returns up to 5 candidates with their id, title, niche, and "
                "subscriber count. Use this before get_channel_overview if you "
                "only have a channel name, not its id."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Channel name or partial name"}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_channel_overview",
            "description": (
                "Get a tracked channel's current stats: subscriber count, "
                "posting cadence (upload frequency trend), and subscriber "
                "growth trend. Requires the channel's id — use find_channel "
                "first if you only have a name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_id": {
                        "type": "string",
                        "description": "The channel's YouTube channel id (starts with UC)",
                    }
                },
                "required": ["channel_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_niches",
            "description": "List every niche slug currently being tracked.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_niche_trends",
            "description": (
                "Get what's trending right now in a tracked niche: the top "
                "trending topics/keywords this week, a typical-breakout score "
                "benchmark, and any of those topics also trending across "
                "multiple niches at once. Use the exact niche slug — call "
                "list_niches first if unsure."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "niche": {"type": "string", "description": "Niche slug, e.g. 'fitness-health'"},
                    "method": {
                        "type": "string",
                        "enum": ["velocity_v1", "median_ratio_v1"],
                        "description": (
                            "Scoring method: velocity_v1 (views/day, age-normalized, default) "
                            "or median_ratio_v1 (raw views)."
                        ),
                    },
                },
                "required": ["niche"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_top_outliers",
            "description": (
                "Get the current top-scoring breakout videos, optionally "
                "scoped to one niche. Each result has the video title, "
                "channel, score, and age in days."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "niche": {
                        "type": "string",
                        "description": "Optional niche slug; omit for across all tracked niches",
                    },
                    "method": {"type": "string", "enum": ["velocity_v1", "median_ratio_v1"]},
                    "limit": {"type": "integer", "description": "Max results, default 10, max 20"},
                },
                "required": [],
            },
        },
    },
]


async def _find_channel(db: AsyncSession, query: str) -> list[dict]:
    query = (query or "").strip()
    if not query:
        return []
    stmt = select(Channel).where(Channel.title.ilike(f"%{query}%")).limit(5)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {"id": c.id, "title": c.title, "niche": c.niche, "subscriber_count": c.subscriber_count}
        for c in rows
    ]


async def _channel_overview(db: AsyncSession, channel_id: str) -> dict:
    channel = await db.get(Channel, channel_id)
    if channel is None:
        return {"error": f"no tracked channel with id {channel_id!r}"}
    cadence = await channel_cadence(db, channel_id)
    growth = await channel_growth_trajectory(db, channel_id)
    return {
        "id": channel.id,
        "title": channel.title,
        "niche": channel.niche,
        "subscriber_count": channel.subscriber_count,
        "video_count": channel.video_count,
        "posting_cadence": cadence,
        "growth_trajectory": growth,
    }


async def _list_niches(db: AsyncSession) -> list[str]:
    return sorted((await db.execute(select(Channel.niche).distinct())).scalars().all())


async def _niche_trends(db: AsyncSession, niche: str, method: str = "velocity_v1") -> dict:
    niche = (niche or "").strip()
    if not niche:
        return {"error": "niche is required"}
    keywords = await trending_keywords(db, method, niche)
    benchmark = await niche_score_benchmark(db, method, niche)
    cross = await cross_niche_topics(db, method=method, min_niches=2, limit=20)
    cross_here = [c for c in cross if niche in c["niches"]]
    return {
        "niche": niche,
        "trending_topics": keywords[:10],
        "typical_breakout_score": round(benchmark, 2) if benchmark is not None else None,
        "cross_niche_trends": cross_here,
    }


async def _top_outliers(
    db: AsyncSession, niche: str | None, method: str = "velocity_v1", limit: int = 10
) -> list[dict]:
    latest = (
        select(OutlierScore)
        .distinct(OutlierScore.video_id)
        .where(OutlierScore.method == method, OutlierScore.is_outlier.is_(True))
        .order_by(OutlierScore.video_id, OutlierScore.scored_at.desc())
        .subquery()
    )
    score = aliased(OutlierScore, latest)
    stmt = (
        select(Video.id, Video.title, Video.published_at, Channel.title, Channel.niche, score.score)
        .join(score, score.video_id == Video.id)
        .join(Channel, Channel.id == Video.channel_id)
    )
    if niche:
        stmt = stmt.where(Channel.niche == niche)
    stmt = stmt.order_by(score.score.desc()).limit(min(limit, 20))
    rows = (await db.execute(stmt)).all()
    now = datetime.now(UTC)
    return [
        {
            "video_id": vid,
            "title": title,
            "channel": channel_title,
            "niche": vniche,
            "score": round(s, 2),
            "age_days": max((now - published_at).days, 0),
        }
        for vid, title, published_at, channel_title, vniche, s in rows
    ]


async def _dispatch_tool(db: AsyncSession, name: str, args: dict) -> dict:
    try:
        if name == "find_channel":
            return {"channels": await _find_channel(db, args.get("query", ""))}
        if name == "get_channel_overview":
            return await _channel_overview(db, args.get("channel_id", ""))
        if name == "list_niches":
            return {"niches": await _list_niches(db)}
        if name == "get_niche_trends":
            return await _niche_trends(db, args.get("niche", ""), args.get("method", "velocity_v1"))
        if name == "get_top_outliers":
            return {
                "outliers": await _top_outliers(
                    db, args.get("niche"), args.get("method", "velocity_v1"), args.get("limit", 10)
                )
            }
        return {"error": f"unknown tool {name!r}"}
    except Exception as e:
        logger.exception("Assistant tool %s failed (args=%r)", name, args)
        return {"error": repr(e)}


async def answer_question(
    db: AsyncSession, question: str, history: list[dict] | None = None
) -> dict:
    """Runs the tool-calling loop: ask the model, execute any tool calls it
    requests against real data, feed the results back, repeat up to
    MAX_TOOL_ROUNDS times, then return whatever final text answer it
    gives. Returns {"answer": str, "history": list[dict], "cost_usd":
    float, "prompt_tokens": int, "completion_tokens": int} — cost is
    computed from OpenAI's actual reported usage across every round of
    this one question (a tool-calling question can be 2+ real API calls,
    not one), not an estimate, since app/assistant_credit.py's monthly
    cap depends on it being accurate. history is the trimmed conversation
    the caller should send back on the next turn for follow-up
    questions."""
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=settings.openai_api_key)

    trimmed_history = (history or [])[-MAX_HISTORY_MESSAGES:]
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, *trimmed_history]
    messages.append({"role": "user", "content": question})

    prompt_tokens = 0
    completion_tokens = 0

    for _ in range(MAX_TOOL_ROUNDS):
        resp = await client.chat.completions.create(
            model=MODEL_NAME,
            messages=messages,
            tools=TOOLS,
            max_tokens=500,
            temperature=0.3,
        )
        if resp.usage is not None:
            prompt_tokens += resp.usage.prompt_tokens
            completion_tokens += resp.usage.completion_tokens
        msg = resp.choices[0].message
        if not msg.tool_calls:
            answer = (msg.content or "").strip()
            new_history = trimmed_history + [
                {"role": "user", "content": question},
                {"role": "assistant", "content": answer},
            ]
            return {
                "answer": answer,
                "history": new_history[-MAX_HISTORY_MESSAGES:],
                "cost_usd": _cost_usd(MODEL_NAME, prompt_tokens, completion_tokens),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            }

        messages.append(
            {
                "role": "assistant",
                "content": msg.content,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in msg.tool_calls
                ],
            }
        )
        for tc in msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            result = await _dispatch_tool(db, tc.function.name, args)
            messages.append(
                {"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result, default=str)}
            )

    fallback = (
        "I wasn't able to pull together a complete answer for that — "
        "try asking something more specific."
    )
    new_history = trimmed_history + [
        {"role": "user", "content": question},
        {"role": "assistant", "content": fallback},
    ]
    return {
        "answer": fallback,
        "history": new_history[-MAX_HISTORY_MESSAGES:],
        "cost_usd": _cost_usd(MODEL_NAME, prompt_tokens, completion_tokens),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }
