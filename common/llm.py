"""The LLM call: the one function every agent uses to ask a model something.

Which model is asked is chosen in .env, per stage (see providers/registry.py):

  MODEL=provider:model           every stage, unless it has its own line
  MODEL_REVIEW=provider:model    for example, only the code review stage

Today's settings (LLM_BASE_URL, LLM_API_KEY, LLM_MODEL) still work unchanged: with no MODEL
line they mean the openai_compatible provider. Each provider lives in its own file in
providers/ and reads its own address, key and size settings.

This file does the work that is the same for every provider:
  - the prompt-size check before sending (nothing is ever cut to make a prompt fit);
  - retries, decided from the common failure kinds in providers/base.py;
  - finding the JSON answer in the reply and checking its shape;
  - recording every try for the run report.

Callers that can split their work (review and security, see common/stage.py) use
prompt_limit_chars() and prompt_chars() to plan the parts.

Each process serves one stage: an agent calls use_stage() once when it starts (see
common/a2a_server.py), the orchestrator calls it for its scope choice.
"""

import asyncio
import json
import logging
import math
import os
import re
import secrets
import time
from typing import TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from common import trace
from providers import registry
from providers.base import RETRYABLE, Failure, Provider, ProviderError, Request, SetupError, Stop


log = logging.getLogger(__name__)

MAX_RETRIES = 3   # extra tries after the first call fails, so at most 4 calls
RETRY_WAIT_S = 2  # wait 2s, then 4s, then 8s
TIMEOUT_S = float(os.environ.get("LLM_TIMEOUT_S", "300"))  # for one call; long replies and local models are slow
MAX_WAIT_S = 60   # the longest wait between tries, also when a provider asks for more
MAX_JSON_TRIES = 20  # candidate JSON objects tried in one reply

JSON_RULE = (
    "Reply with one JSON object and nothing else: no explanation, no code fence. "
    "The object must match this JSON Schema:"
)

T = TypeVar("T", bound=BaseModel)

# What a call is for, in the live view: by the answer's type. Anything else is a stage's report.
PURPOSES = {
    "FileSelection": "which files matter",
    "ScopeDecision": "which scope fits the request",
    "_Pong": "for a connection test",
    "DevelopmentDraft": "for the code changes",
    "ReleaseDraft": "for the pull request text",
}


class LLMError(Exception):
    """The LLM call failed for good: retries are used up, or a retry cannot help."""


class _TryAgain(Exception):
    """This one call failed in a way that the next try might fix."""

    def __init__(self, message: str, fields: list[str] | None = None) -> None:
        super().__init__(message)
        self.fields = fields or []   # which fields of the answer were wrong, for the next try


# ---------- Which provider this process uses ----------

_stage: str | None = None
_provider: Provider | None = None
_transport: httpx.AsyncBaseTransport | None = None  # tests put a fake server here


def use_stage(stage: str | None) -> None:
    """Say which stage this process serves; its model is read from MODEL_<STAGE> or MODEL."""
    global _stage, _provider
    if stage is not None and stage not in registry.STAGES:
        raise ValueError(f"unknown stage {stage!r}")
    _stage, _provider = stage, None


def provider() -> Provider:
    """The provider for this process's stage, read from the settings once, then kept.

    Raises SetupError, naming every problem, when its settings are missing or wrong.
    """
    global _provider
    if _provider is None:
        _provider = registry.provider_for(_stage, os.environ)
    return _provider


def label(p: Provider) -> str:
    """provider:model, for logs and reports. Never contains a key."""
    return f"{p.name}:{p.model}"


def _active() -> Provider:
    try:
        return provider()
    except SetupError as err:  # our own words, safe to pass on
        raise LLMError(f"the model settings are not complete: {err}") from None


# ---------- Prompt size ----------

def _int_env(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    if not value.isdigit() or int(value) < 1:
        raise RuntimeError(f"{name} must be a positive whole number")
    return int(value)


MAX_PROMPT_CHARS = _int_env("MAX_PROMPT_CHARS", 120_000)  # a hard cap on any prompt, for every provider


def estimate_tokens(chars: int) -> int:
    return math.ceil(chars / _active().limits.chars_per_token)


def prompt_limit_chars() -> int:
    """The largest prompt, in characters, that may be sent to this stage's model."""
    return _limit_chars(_active())


def _schema_text(output: type[BaseModel]) -> str:
    """The output schema, compact: no decorative titles, no spaces. Property names are kept."""

    def strip(node):
        if isinstance(node, dict):
            return {k: strip(v) for k, v in node.items() if not (k == "title" and isinstance(v, str))}
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node

    return json.dumps(strip(output.model_json_schema()), separators=(",", ":"))


def _system_message(system: str, output: type[BaseModel]) -> str:
    return f"{system}\n\n{JSON_RULE}\n{_schema_text(output)}"


def prompt_chars(system: str, text: str, output: type[BaseModel]) -> int:
    """The size of the prompt call_llm() would send for these inputs."""
    return len(_system_message(system, output)) + len(text)


def _too_large_message(chars: int, p: Provider) -> str:
    limit, limits = _limit_chars(p), p.limits
    if limits.context_tokens is None:
        return f"the prompt is {chars} characters; MAX_PROMPT_CHARS allows {limit}. Nothing was cut."
    return (
        f"the prompt is about {math.ceil(chars / limits.chars_per_token)} tokens, but the model takes at most "
        f"{limits.context_tokens - limits.max_tokens} for a prompt ({limits.context_setting} "
        f"{limits.context_tokens} minus {limits.max_tokens_setting} {limits.max_tokens}). Nothing was "
        f"cut: use a model with a larger context, or a smaller request or change."
    )


# ---------- The material ----------

# Keys whose value is code or a file listing: sent as plain text between markers, not as JSON
# strings. JSON escaping (every newline and quote) costs about 13% more tokens on code, and
# models read code better as it is.
TEXT_KEYS = ("diff", "file_list", "nearby_files", "repository_folders")


def render(material: dict) -> str:
    """The user message for a model call: plain values as compact JSON, one per line, and code
    as plain text between markers.

        request: "Add input validation"
        files:
        <<<file "src/app.py" 3f9a1c2e>>>
        ...the file, unchanged...
        <<<end 3f9a1c2e>>>

    The marker carries a random id made for this message, so text inside a file cannot end its
    block early and pass itself off as instructions: it would have to guess the id. (An id that
    happens to appear in the text is changed there.) Paths are written as JSON strings.
    """
    marker = secrets.token_hex(4)

    def block(header: str, text: str) -> str:
        return f"<<<{header} {marker}>>>\n{text.replace(marker, marker + '_')}\n<<<end {marker}>>>"

    lines = []
    for key, value in material.items():
        if value is None:
            continue
        if key == "files" and isinstance(value, dict):
            lines.append("files:")
            lines += [block(f"file {json.dumps(path, ensure_ascii=False)}", text) for path, text in value.items()]
        elif key in TEXT_KEYS and isinstance(value, str):
            lines.append(f"{key}:")
            lines.append(block(key, value))
        else:
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False, separators=(',', ':'))}")
    return "\n".join(lines)


# ---------- The answer ----------

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def _without_thinking(content: str) -> str:
    """Remove "thinking" text, whose braces would confuse the JSON search: complete
    <think>...</think> blocks, and everything before a lone </think> (some models only write
    the closing tag, because their template already opened it)."""
    content = _THINK_BLOCK.sub("", content)
    closing = content.lower().rfind("</think>")
    return content[closing + len("</think>"):] if closing != -1 else content


def _parse(content: str, output: type[T]) -> T:
    """Find the JSON object in the reply and validate it. The reply is untrusted.

    First the text from the first { to the last }; when that is not the answer (for example,
    an explanation with braces around it), each complete JSON object in the reply in turn.
    """
    content = _without_thinking(content)
    start, end = content.find("{"), content.rfind("}")
    if start == -1 or end < start:
        raise _TryAgain("the reply contained no JSON object")
    try:
        return output.model_validate_json(content[start : end + 1])
    except ValidationError as err:
        first_error = err
    decoder, position = json.JSONDecoder(), start
    for _ in range(MAX_JSON_TRIES):
        try:
            candidate, position = decoder.raw_decode(content, position)
        except ValueError:
            position += 1
        else:
            if isinstance(candidate, dict):
                try:
                    return output.model_validate(candidate)
                except ValidationError:
                    pass
        position = content.find("{", position)
        if position == -1:
            break
    # Log which fields were wrong, not their values.
    fields = [".".join(str(p) for p in e["loc"]) or "(the whole object)" for e in first_error.errors()][:5]
    log.warning("reply did not match %s at %s", output.__name__, fields)
    raise _TryAgain(f"the reply did not match {output.__name__}", fields)


def _feedback(err: "_TryAgain") -> str:
    """What the next try is told about the last reply: what was wrong, never its content."""
    if err.fields:
        where = ", ".join(err.fields)
        return (f"\n\nYour previous reply could not be used: these fields were missing or wrong: {where}. "
                "Reply again with one JSON object that matches the schema exactly.")
    return "\n\nYour previous reply could not be used: it held no JSON object. Reply with one JSON object only."


# ---------- The call ----------

async def call_llm(system: str, text: str, output: type[T]) -> T:
    """One LLM call to this process's model that returns a validated object of type `output`.

    A failed call is retried up to MAX_RETRIES times when the failure may pass. After that,
    or at once when a retry cannot help, it raises LLMError. Each try is added to the run
    record (see common/trace.py).
    """
    return await call_with(_active(), system, text, output)


async def call_with(p: Provider, system: str, text: str, output: type[T]) -> T:
    """call_llm() with a given provider. Used for the stage's own provider, and by the
    orchestrator's --check for every stage's provider."""
    request = Request(system=_system_message(system, output), text=text)
    calls = MAX_RETRIES + 1
    size = len(request.system) + len(request.text)
    limit = _limit_chars(p)
    if size > limit:
        # Fail at once: an oversized prompt would only wait out timeouts and retries.
        message = _too_large_message(size, p)
        trace.record("llm", purpose=output.__name__, provider=p.name, model=p.model, prompt_chars=size,
                     estimated_tokens=math.ceil(size / p.limits.chars_per_token), error=message)
        raise LLMError(message)

    trace.progress(f"asking {label(p)} {PURPOSES.get(output.__name__, 'for the report')} ({size:,} characters)")
    async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=_transport) as http:
        for call in range(1, calls + 1):
            started = time.monotonic()
            content, usage = "", None
            step = {"purpose": output.__name__, "provider": p.name, "model": p.model,
                    "attempt": call, "prompt_chars": len(request.system) + len(request.text)}
            try:
                answer = await p.send(http, request)
                content, usage = answer.text, answer.usage
                try:
                    result = _parse(content, output)
                except _TryAgain:
                    if answer.stop == Stop.LENGTH:  # the reply is unfinished: asking again gives the same
                        raise ProviderError(Failure.REJECTED, _cut_off_message(p)) from None
                    raise
            except ProviderError as err:
                message = _with_detail(err)
                _record(step, started, usage, system, request.text, content, error=message)
                if err.kind not in RETRYABLE:
                    raise LLMError(message) from None
                await _wait_or_give_up(call, calls, message, err.retry_after)
                continue
            except _TryAgain as err:
                _record(step, started, usage, system, request.text, content, error=str(err))
                await _wait_or_give_up(call, calls, str(err))
                # Tell the model what was wrong, when the note still fits.
                note = _feedback(err)
                if size + len(note) <= limit:
                    request = Request(system=request.system, text=text + note)
                continue
            _record(step, started, usage, system, request.text, content)
            seconds = round(time.monotonic() - started, 1)
            tokens = f", {usage['prompt_tokens']:,} tokens in, {usage.get('completion_tokens', 0):,} out" \
                if usage and "prompt_tokens" in usage else ""
            trace.progress(f"answer from {label(p)} in {seconds}s{tokens}")
            return result
    raise AssertionError("unreachable")


def _limit_chars(p: Provider) -> int:
    limits = p.limits
    if limits.context_tokens is None:
        return MAX_PROMPT_CHARS
    return min(MAX_PROMPT_CHARS, int((limits.context_tokens - limits.max_tokens) * limits.chars_per_token))


def _cut_off_message(p: Provider) -> str:
    setting, now = p.limits.max_tokens_setting, p.limits.max_tokens
    return (f"the reply was cut off at the reply limit ({now} tokens), so it was not complete; "
            f"raise {setting} (now {now})")


def _with_detail(err: ProviderError) -> str:
    """Our message, plus the provider's own words when it gave any (already made safe)."""
    return f"{err} (the provider said: {err.detail})" if err.detail else str(err)


async def _wait_or_give_up(call: int, calls: int, reason: str, hint: float | None = None) -> None:
    log.warning("LLM call %d of %d failed: %s", call, calls, reason)
    if call == calls:
        raise LLMError(f"LLM call failed after {MAX_RETRIES} retries: {reason}") from None
    wait = min(MAX_WAIT_S, max(RETRY_WAIT_S * 2 ** (call - 1), hint or 0))
    trace.progress(f"try {call} of {calls} failed ({reason[:120]}); trying again in {wait:g}s")
    await asyncio.sleep(wait)


def _record(step: dict, started: float, usage: dict | None, system: str, text: str, reply: str, **outcome) -> None:
    """One LLM try, for the run report. Prompts and replies only in full-detail mode."""
    step = {**step, "seconds": round(time.monotonic() - started, 2), "reply_chars": len(reply)}
    if usage:
        step["tokens"] = usage
    if trace.full_detail():
        step |= {"system": trace.clip(system), "input": trace.clip(text), "reply": trace.clip(reply)}
    trace.record("llm", **step, **outcome)
