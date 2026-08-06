"""The only upstream: the local vLLM server on the host's 4090.

Kept deliberately thin and stateless. One shared connection pool for the
process, bounded, with an explicit connect timeout separate from the read
timeout so a model that is loading fails fast while a model that is generating
is allowed to take its time.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from app.config import settings

log = logging.getLogger(__name__)

_client: httpx.AsyncClient | None = None

# Qwen emits reasoning in <think> blocks when it feels like it. Strip them
# before anything downstream sees the text: the learner must never be shown
# the model's scratchpad, and the JSON parser must never be handed one.
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            base_url=settings.llm_base_url,
            timeout=httpx.Timeout(
                settings.llm_timeout_s, connect=settings.llm_connect_timeout_s
            ),
            limits=httpx.Limits(
                max_connections=settings.llm_max_connections,
                max_keepalive_connections=settings.llm_max_keepalive,
            ),
        )
    return _client


async def aclose() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def strip_reasoning(text: str) -> str:
    return _THINK.sub("", text or "").strip()


async def raw_completion(payload: dict[str, Any]) -> dict[str, Any]:
    """Pass a caller's OpenAI-shaped body straight through to the local model.

    The model name is always forced to the locally served one: a caller asking
    for gpt-4o (as the recovered client does) gets the local model rather than
    a 404, and no request can name a model this box does not serve.
    """
    body = dict(payload)
    body["model"] = settings.llm_model
    r = await get_client().post("/chat/completions", json=body)
    r.raise_for_status()
    return r.json()


async def chat(
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.4,
    max_tokens: int | None = None,
) -> str:
    """One completion, returned as clean text."""
    body: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens:
        body["max_tokens"] = max_tokens
    r = await get_client().post("/chat/completions", json=body)
    r.raise_for_status()
    data = r.json()
    return strip_reasoning(data["choices"][0]["message"]["content"])


async def chat_json(
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.0,
    max_tokens: int = 400,
) -> dict[str, Any]:
    """One completion parsed as JSON.

    Fails CLOSED: an unparseable response returns {} rather than a guess, and
    every caller treats {} as "no signal" and degrades rather than inventing a
    verdict it did not get.
    """
    text = await chat(messages, temperature=temperature, max_tokens=max_tokens)
    if not text:
        return {}
    # Models like to wrap JSON in prose or a fence. Take the outermost object.
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        log.warning("chat_json: no JSON object in response")
        return {}
    try:
        parsed = json.loads(text[start : end + 1])
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        log.warning("chat_json: JSON decode failed")
        return {}


async def health() -> dict[str, Any]:
    """Report on the upstream without pretending we can fix it."""
    try:
        r = await get_client().get("/models", timeout=httpx.Timeout(5.0, connect=2.0))
        r.raise_for_status()
        served = [m.get("id") for m in r.json().get("data", [])]
        return {
            "reachable": True,
            "served_models": served,
            "configured_model": settings.llm_model,
            "model_available": settings.llm_model in served,
        }
    except Exception as e:
        return {"reachable": False, "error": f"{type(e).__name__}: {e}"}
