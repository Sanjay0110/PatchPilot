"""The shared code for every provider that speaks the OpenAI way: one POST to
<address>/chat/completions with a list of messages, one answer back.

OpenAI, Hugging Face's router, Ollama and most local model servers (LM Studio, vLLM,
llama.cpp, MLX) use this format, so one class covers them. Each such provider has its own
small file that builds an OpenAIStyleProvider from its own settings; the request, the answer
and the error handling live here, once. A bug here would touch all of them, which is why
tests/test_providers.py (SharedOpenAIStyleChecks) runs the same checks against every one.

The JSON schema for the answer goes into the prompt (see common/llm.py), because that works
with every server. <PREFIX>_JSON_MODE=json_object additionally asks the server to force
JSON; some servers reject it, so it is off by default.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass

import httpx

from providers.base import (
    Answer, Failure, Limits, ProviderError, Request, SetupError, Stop,
    check_address, clean_detail, error_code, read, read_limits, retry_after_seconds,
)

log = logging.getLogger(__name__)

JSON_MODES = ("none", "json_object")
# Error codes that mean "no money left": retrying cannot help, the person must act.
NO_CREDIT_CODES = ("insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached")
MAX_MODEL_PAGES_BYTES = 20_000_000  # a model list larger than this is not read


@dataclass(frozen=True)
class OpenAIStyleProvider:
    name: str
    model: str
    model_setting: str
    key_setting: str
    address_setting: str
    limits: Limits
    base_url: str
    key: str                              # may be empty for a server that needs no key
    json_mode: str = "none"
    max_tokens_field: str = "max_tokens"  # OpenAI's own API wants max_completion_tokens
    no_credit_hint: str = ""              # added to the "no credit" message, e.g. where to buy credits

    def __repr__(self) -> str:  # never show the key, not even by accident in a log
        return f"{type(self).__name__}({self.name}:{self.model} at {self.base_url})"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"} if self.key else {}

    def body(self, request: Request) -> dict:
        body: dict = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.text},
            ],
            # Always sent: the same room is kept free in the context window, and some servers
            # cut replies short unless told how long they may be (local ones often at 512).
            self.max_tokens_field: self.limits.max_tokens,
        }
        if self.json_mode == "json_object":
            body["response_format"] = {"type": "json_object"}
        return body

    async def send(self, http: httpx.AsyncClient, request: Request) -> Answer:
        try:
            response = await http.post(f"{self.base_url}/chat/completions", json=self.body(request), headers=self._headers())
        except httpx.TransportError as err:  # cannot connect, connection dropped, timed out
            raise ProviderError(Failure.UNAVAILABLE, f"network problem ({type(err).__name__})") from None
        if response.status_code != 200:
            raise self.failure(response)

        try:
            data = response.json()
            choice = data["choices"][0]
            content = choice["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise ProviderError(Failure.BAD_RESPONSE, "the provider's response was not in the expected format") from None
        if content is not None and not isinstance(content, str):
            raise ProviderError(Failure.BAD_RESPONSE, "the provider's response was not in the expected format")
        stop = {"stop": Stop.FINISHED, "length": Stop.LENGTH}.get(choice.get("finish_reason"), Stop.OTHER)
        return Answer(text=content or "", stop=stop, usage=_usage(data))

    def failure(self, response: httpx.Response) -> ProviderError:
        """Turn a refused request into the common failure kinds, with the provider's own words."""
        status, code = response.status_code, error_code(response)
        detail = clean_detail(response, self.key)
        if status == 402 or code in NO_CREDIT_CODES:
            hint = f" {self.no_credit_hint}" if self.no_credit_hint else ""
            return ProviderError(
                Failure.NO_CREDIT,
                f"{self.name}: the account has no credit left or reached a spending limit; add credit, "
                f"or choose another model.{hint}",
                detail,
            )
        if status in (408, 409, 429):
            return ProviderError(Failure.BUSY, f"{self.name} is busy (HTTP {status})", detail,
                                 retry_after_seconds(response.headers))
        if status >= 500:
            return ProviderError(Failure.UNAVAILABLE, f"{self.name} had a problem (HTTP {status})", detail,
                                 retry_after_seconds(response.headers))
        if status in (401, 403):
            return ProviderError(Failure.BAD_KEY, f"{self.name} refused the key (HTTP {status}); check {self.key_setting}",
                                 detail)
        # Wrong address, wrong model name, or a field not accepted: trying again will not help.
        return ProviderError(
            Failure.REJECTED,
            f"{self.name} rejected the request (HTTP {status}); check {self.address_setting} "
            f"and the model name in {self.model_setting}",
            detail,
        )

    async def list_models(self, http: httpx.AsyncClient) -> list[str] | None:
        try:
            response = await http.get(f"{self.base_url}/models", headers=self._headers())
        except httpx.TransportError as err:
            raise ProviderError(Failure.UNAVAILABLE, f"network problem ({type(err).__name__})") from None
        if response.status_code in (401, 403):
            raise self.failure(response)
        if response.status_code != 200 or len(response.content) > MAX_MODEL_PAGES_BYTES:
            return None
        try:
            items = response.json()["data"]
            return [m["id"] for m in items if isinstance(m, dict) and isinstance(m.get("id"), str)]
        except (ValueError, KeyError, TypeError):
            return None

    def lookup_name(self) -> str:
        return self.model


def _usage(data: dict) -> dict[str, int] | None:
    """Token counts, if the provider reports them. Only whole numbers are kept."""
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return None
    keys = ("prompt_tokens", "completion_tokens", "total_tokens")
    kept = {k: usage[k] for k in keys if isinstance(usage.get(k), int) and not isinstance(usage.get(k), bool)}
    return kept or None


def settings(
    env: Mapping[str, str],
    *,
    name: str,
    prefix: str,
    key_required: bool,
    default_url: str | None = None,
    key_setting: str | None = None,
    default_max: int = 2000,
) -> tuple[dict, list[str]]:
    """Read the settings that start with `prefix`. Returns the values and every problem found:

      <PREFIX>_BASE_URL         the address, ending at /v1 (required unless default_url is given)
      <PREFIX>_API_KEY          the key (required when key_required); key_setting renames it
      <PREFIX>_CONTEXT_TOKENS, <PREFIX>_MAX_TOKENS, <PREFIX>_CHARS_PER_TOKEN   sizes (optional)
      <PREFIX>_JSON_MODE        none (default) or json_object
    """
    problems: list[str] = []
    address_setting, key_setting = f"{prefix}_BASE_URL", key_setting or f"{prefix}_API_KEY"

    url = read(env, address_setting) or (default_url or "")
    if url:
        url = check_address(url, address_setting, problems)
    else:
        problems.append(f"{address_setting} is empty")

    key = read(env, key_setting)
    if key_required and not key:
        problems.append(f"{key_setting} is empty")

    limits = read_limits(env, prefix, problems, default_max)

    json_mode = read(env, f"{prefix}_JSON_MODE") or "none"
    if json_mode not in JSON_MODES:
        problems.append(f"{prefix}_JSON_MODE must be 'none' or 'json_object'")

    values = dict(key_setting=key_setting, address_setting=address_setting, limits=limits,
                  base_url=url, key=key, json_mode=json_mode)
    return values, [f"{name}: {p}" for p in problems]


def build(
    env: Mapping[str, str],
    *,
    name: str,
    model: str,
    model_setting: str,
    prefix: str,
    key_required: bool,
    default_url: str | None = None,
    key_setting: str | None = None,
    default_max: int = 2000,
    cls: type[OpenAIStyleProvider] = OpenAIStyleProvider,
    **extra,
) -> OpenAIStyleProvider:
    """Build a provider from its own settings (see settings()). Every problem is raised
    together as one SetupError."""
    values, problems = settings(env, name=name, prefix=prefix, key_required=key_required,
                                default_url=default_url, key_setting=key_setting, default_max=default_max)
    if problems:
        raise SetupError(problems)
    return cls(name=name, model=model, model_setting=model_setting, **values, **extra)
