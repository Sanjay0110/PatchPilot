"""The contract every model provider follows. No provider-specific code lives here.

A provider is one way of reaching a model: Claude's own API, OpenAI's, a local server, and
so on. Each provider lives in its own file in this folder and answers the same questions:

  - Are my settings complete?   checked when it is built; a problem raises SetupError
  - Send this, give me the answer.   Provider.send(): a Request in, an Answer out
  - What went wrong?   its own errors, turned into a ProviderError with a common Failure kind

common/llm.py decides what happens next (retry, wait, stop) from the Failure kind only, so
every provider behaves the same way. Nothing here ever holds or prints a key.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from common.config import plain_http_allowed


class SetupError(RuntimeError):
    """The settings for a provider are missing or wrong. Lists every problem found."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("; ".join(problems))


class Failure(StrEnum):
    """The kinds of failure every provider reports in. Decisions are made on these only."""

    BAD_KEY = "bad_key"            # the key was refused; retrying cannot help
    REJECTED = "rejected"          # the request was refused: wrong address, model name or field
    BUSY = "busy"                  # rate-limited or overloaded; may pass later
    UNAVAILABLE = "unavailable"    # cannot connect, timed out, or the server broke; may pass later
    BAD_RESPONSE = "bad_response"  # an answer arrived, but not in the expected format; may pass later
    NO_CREDIT = "no_credit"        # no credit left, quota used up or a spending limit reached; never retried
    PROMPT_CUT = "prompt_cut"      # the server silently shortened the prompt (Ollama does this); never retried


RETRYABLE = frozenset({Failure.BUSY, Failure.UNAVAILABLE, Failure.BAD_RESPONSE})


class ProviderError(Exception):
    """One call failed. `message` is written by PatchPilot and safe to show; `detail` is the
    provider's own words, shortened, for the log. Neither ever contains the key."""

    def __init__(self, kind: Failure, message: str, detail: str = "", retry_after: float | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.detail = detail[:300]
        self.retry_after = retry_after   # seconds the provider asked us to wait, when it said


class Stop(StrEnum):
    """Why the model stopped writing."""

    FINISHED = "finished"
    LENGTH = "length"   # it hit the reply cap; the answer is cut off
    OTHER = "other"


@dataclass(frozen=True)
class Limits:
    """How large a prompt and a reply may be, and the setting each number comes from."""

    context_tokens: int | None   # None: the model's context window is not known
    max_tokens: int              # the reply cap, and the room kept free for the reply
    chars_per_token: float       # for estimating a prompt's size before sending it
    context_setting: str         # e.g. LLM_CONTEXT_TOKENS, named in messages
    max_tokens_setting: str      # e.g. LLM_MAX_TOKENS


@dataclass(frozen=True)
class Request:
    """What PatchPilot asks: the instructions and the material, as plain text."""

    system: str
    text: str


@dataclass(frozen=True)
class Answer:
    """What came back, in the same form from every provider."""

    text: str
    stop: Stop
    usage: dict[str, int] | None   # token counts, when the provider reports them


class Provider(Protocol):
    """What every provider class offers. Built once per process, then only read."""

    name: str            # the provider part of MODEL, e.g. "openai_compatible"
    model: str           # the model part, exactly as the provider spells it
    model_setting: str   # the setting the choice came from, e.g. MODEL_REVIEW
    key_setting: str     # the setting holding the key, named in messages (never its value)
    address_setting: str
    limits: Limits

    async def send(self, http: httpx.AsyncClient, request: Request) -> Answer:
        """Send one request. Raises ProviderError on failure."""
        ...

    async def list_models(self, http: httpx.AsyncClient) -> list[str] | None:
        """The model names the provider offers, from its free "list models" request.
        None when the provider has no such request (the check is then skipped). Raises
        ProviderError: BAD_KEY when the key is refused, UNAVAILABLE when it cannot be reached."""
        ...

    def lookup_name(self) -> str:
        """The name to look for in list_models(), e.g. without a routing suffix."""
        ...


# ---------- Helpers every provider uses to read its settings ----------

def read(env: Mapping[str, str], name: str) -> str:
    """A setting's value with spaces trimmed; empty when not set."""
    return env.get(name, "").strip()


def read_int(env: Mapping[str, str], name: str, default: int | None, problems: list[str]) -> int | None:
    """A positive whole number, or the default. A bad value is added to `problems`."""
    value = read(env, name)
    if not value:
        return default
    if not value.isdigit() or int(value) < 1:
        problems.append(f"{name} must be a positive whole number")
        return default
    return int(value)


def read_float(env: Mapping[str, str], name: str, default: float, problems: list[str]) -> float:
    """A positive number, or the default. A bad value is added to `problems`."""
    value = read(env, name)
    if not value:
        return default
    try:
        number = float(value)
    except ValueError:
        number = 0.0
    if not number > 0 or number == float("inf"):
        problems.append(f"{name} must be a positive number")
        return default
    return number


def read_limits(env: Mapping[str, str], prefix: str, problems: list[str], default_max: int = 2000) -> Limits:
    """The size settings <PREFIX>_CONTEXT_TOKENS, _MAX_TOKENS and _CHARS_PER_TOKEN.

    `default_max` is the reply cap when none is set: small for local servers (they are slow and
    their context is small), larger for hosted models, whose replies may carry whole files."""
    context_setting, max_setting = f"{prefix}_CONTEXT_TOKENS", f"{prefix}_MAX_TOKENS"
    context = read_int(env, context_setting, None, problems)
    max_tokens = read_int(env, max_setting, default_max, problems)
    if context is not None and max_tokens is not None and context <= max_tokens:
        problems.append(f"{context_setting} must be larger than {max_setting}")
    return Limits(
        context_tokens=context,
        max_tokens=max_tokens or default_max,
        chars_per_token=read_float(env, f"{prefix}_CHARS_PER_TOKEN", 3.5, problems),
        context_setting=context_setting,
        max_tokens_setting=max_setting,
    )


def check_address(url: str, setting: str, problems: list[str]) -> str:
    """The address without a trailing slash. Prompts and the key travel there, so it must be
    https, except for a server on this machine or a host listed in TRUSTED_HTTP_HOSTS."""
    url = url.rstrip("/")
    parts = urlsplit(url)
    if not parts.hostname or parts.username or parts.password:
        problems.append(f"{setting} must be a web address such as https://host/v1, without a user name or password")
    elif parts.scheme != "https" and not (parts.scheme == "http" and plain_http_allowed(parts.hostname)):
        problems.append(f"{setting} must be https, except for a model on this machine or in TRUSTED_HTTP_HOSTS")
    return url


MAX_WAIT_HINT_S = 60.0


def retry_after_seconds(headers: httpx.Headers) -> float | None:
    """The provider's "wait this long" hint (Retry-After, or OpenAI's retry-after-ms), at most
    MAX_WAIT_HINT_S. Only plain numbers are read; anything else is ignored."""
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        value = headers.get(name, "").strip()
        try:
            seconds = float(value) * scale
        except ValueError:
            continue
        if 0 <= seconds < float("inf"):
            return min(seconds, MAX_WAIT_HINT_S)
    return None


def clean_detail(response: httpx.Response, key: str = "") -> str:
    """The provider's own explanation, made safe to show: the error message from its JSON when
    there is one, else its text; on one line, without control characters, at most 300
    characters, and with the key blanked out in case the provider repeated it."""
    text = ""
    try:
        data = response.json()
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            text = error["message"]
        elif isinstance(error, str):
            text = error
        elif isinstance(data, dict) and isinstance(data.get("message"), str):
            text = data["message"]
    except ValueError:
        pass
    text = text or response.text
    if key:
        text = text.replace(key, "***")
    text = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(text.split())[:300]


def error_code(response: httpx.Response) -> str:
    """The machine-readable error code in a provider's JSON error, lowercased, or ""."""
    try:
        data = response.json()
    except ValueError:
        return ""
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return ""
    details = error.get("details") if isinstance(error.get("details"), dict) else {}
    for value in (details.get("error_code"), error.get("code"), error.get("type")):
        if isinstance(value, str) and value:
            return value.lower()
    return ""
