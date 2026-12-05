"""The LLM call. This is the only file that talks to the LLM provider.

It speaks the OpenAI-style "chat completions" format, which hosted providers and local
model servers (Ollama, LM Studio, vLLM, ...) accept. The model is chosen in .env:

  LLM_BASE_URL   where the model lives, e.g. https://api.openai.com/v1
                 or http://localhost:11434/v1 for a local Ollama
  LLM_API_KEY    that provider's key (any non-empty value for a local server)
  LLM_MODEL      the model name exactly as that provider spells it

To switch models, change those three values. No code changes.
"""

import asyncio
import json
import logging
import os
import time
from typing import TypeVar
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ValidationError

from common import trace
from common.config import plain_http_allowed, require_env


log = logging.getLogger(__name__)

MAX_RETRIES = 3   # extra tries after the first call fails, so at most 4 calls
RETRY_WAIT_S = 2  # wait 2s, then 4s, then 8s
TIMEOUT_S = float(os.environ.get("LLM_TIMEOUT_S", "120"))  # for one call; raise it for slow local models

JSON_RULE = (
    "Reply with one JSON object and nothing else: no explanation, no code fence. "
    "The object must match this JSON Schema:"
)

T = TypeVar("T", bound=BaseModel)


class LLMError(Exception):
    """The LLM call failed for good: retries are used up, or a retry cannot help."""


class _TryAgain(Exception):
    """This one call failed in a way that the next try might fix."""


def _settings() -> tuple[str, str, str]:
    """Read the provider settings. Read on each call, so a missing value fails clearly."""
    base_url = require_env("LLM_BASE_URL").rstrip("/")
    parts = urlsplit(base_url)
    # The key and your prompts travel to this address, so it must be encrypted.
    if parts.scheme != "https" and not (parts.scheme == "http" and plain_http_allowed(parts.hostname)):
        raise RuntimeError("LLM_BASE_URL must be https, except for a model on this machine")
    return base_url, require_env("LLM_API_KEY"), require_env("LLM_MODEL")


def _request_body(model: str, system: str, text: str, output: type[BaseModel]) -> dict:
    """The schema goes into the prompt, because that works with every provider."""
    schema = json.dumps(output.model_json_schema())
    body: dict = {
        "model": model,
        "messages": [
            {"role": "system", "content": f"{system}\n\n{JSON_RULE}\n{schema}"},
            {"role": "user", "content": text},
        ],
    }
    # Some servers cut replies short unless told how long they may be (local ones often at 512 tokens).
    max_tokens = os.environ.get("LLM_MAX_TOKENS", "").strip()
    if max_tokens:
        body["max_tokens"] = int(max_tokens)
    json_mode = os.environ.get("LLM_JSON_MODE", "none")
    if json_mode == "json_object":  # optional; some providers reject it, so it is off by default
        body["response_format"] = {"type": "json_object"}
    elif json_mode != "none":
        raise RuntimeError("LLM_JSON_MODE must be 'none' or 'json_object'")
    return body


def _parse(content: str, output: type[T]) -> T:
    """Find the JSON object in the reply and validate it. The reply is untrusted."""
    start, end = content.find("{"), content.rfind("}")
    if start == -1 or end < start:
        raise _TryAgain("the reply contained no JSON object")
    try:
        return output.model_validate_json(content[start : end + 1])
    except ValidationError as err:
        # Log which fields were wrong, not their values.
        log.warning("reply did not match %s at %s", output.__name__, [e["loc"] for e in err.errors()])
        raise _TryAgain(f"the reply did not match {output.__name__}") from None


def _usage(data: dict) -> dict[str, int] | None:
    """Token counts, if the provider reports them. Only whole numbers are kept."""
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return None
    keys = ("prompt_tokens", "completion_tokens", "total_tokens")
    kept = {k: usage[k] for k in keys if isinstance(usage.get(k), int)}
    return kept or None


async def _post(http: httpx.AsyncClient, url: str, key: str, body: dict) -> tuple[str, dict[str, int] | None]:
    """Send one request. Returns the reply text and the token counts, if any."""
    try:
        response = await http.post(url, json=body, headers={"Authorization": f"Bearer {key}"})
    except httpx.TransportError as err:  # cannot connect, connection dropped, timed out
        raise _TryAgain(f"network problem ({type(err).__name__})") from None

    status = response.status_code
    if status in (408, 409, 429) or status >= 500:  # busy, rate-limited or broken: may pass
        raise _TryAgain(f"provider returned HTTP {status}")
    if status in (401, 403):
        raise LLMError(f"LLM provider refused the key (HTTP {status}); check LLM_API_KEY")
    if status != 200:  # wrong URL, wrong model name, request not accepted: will not pass
        log.error("LLM provider said: %s", response.text[:300])
        raise LLMError(f"LLM provider rejected the request (HTTP {status}); check LLM_BASE_URL and LLM_MODEL")

    try:
        data = response.json()
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise _TryAgain("the provider's response was not in the expected format") from None
    return content or "", _usage(data)


async def call_llm(system: str, text: str, output: type[T]) -> T:
    """One LLM call that returns a validated object of type `output`.

    A failed call is retried up to MAX_RETRIES times. After that it raises LLMError.
    Each try is added to the run record (see common/trace.py).
    """
    base_url, key, model = _settings()
    body = _request_body(model, system, text, output)
    calls = MAX_RETRIES + 1
    prompt_chars = sum(len(m["content"]) for m in body["messages"])

    async with httpx.AsyncClient(timeout=TIMEOUT_S) as http:
        for call in range(1, calls + 1):
            started = time.monotonic()
            content, usage = "", None
            step = {"purpose": output.__name__, "model": model, "attempt": call, "prompt_chars": prompt_chars}
            try:
                content, usage = await _post(http, f"{base_url}/chat/completions", key, body)
                result = _parse(content, output)
            except (_TryAgain, LLMError) as err:
                _record(step, started, usage, system, text, content, error=str(err))
                if isinstance(err, LLMError):
                    raise
                log.warning("LLM call %d of %d failed: %s", call, calls, err)
                if call == calls:
                    raise LLMError(f"LLM call failed after {MAX_RETRIES} retries: {err}") from None
                await asyncio.sleep(RETRY_WAIT_S * 2 ** (call - 1))
                continue
            _record(step, started, usage, system, text, content)
            return result
    raise AssertionError("unreachable")


def _record(step: dict, started: float, usage: dict | None, system: str, text: str, reply: str, **outcome) -> None:
    """One LLM try, for the run report. Prompts and replies only in full-detail mode."""
    step = {**step, "seconds": round(time.monotonic() - started, 2), "reply_chars": len(reply)}
    if usage:
        step["tokens"] = usage
    if trace.full_detail():
        step |= {"system": trace.clip(system), "input": trace.clip(text), "reply": trace.clip(reply)}
    trace.record("llm", **step, **outcome)