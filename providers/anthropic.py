"""anthropic: Claude, through Anthropic's own API (the Messages API).

  MODEL=anthropic:<model>       e.g. anthropic:claude-sonnet-5-5 (see providers/catalog.py)
  ANTHROPIC_API_KEY             required
  ANTHROPIC_BASE_URL            optional; default https://api.anthropic.com (set it for a proxy)
  ANTHROPIC_MAX_TOKENS          optional; the longest reply, default 16000
  ANTHROPIC_CONTEXT_TOKENS, ANTHROPIC_CHARS_PER_TOKEN   optional

Anthropic also offers an OpenAI-style address, but says it is not meant for production use,
so this file speaks Claude's own format: the instructions go in "system", the reply comes
back as a list of blocks, and errors carry a type such as "overloaded_error".
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass

import httpx

from providers import catalog
from providers.base import (
    Answer, Failure, Limits, ProviderError, Request, SetupError, Stop,
    check_address, clean_detail, error_code, read, read_limits, retry_after_seconds,
)

log = logging.getLogger(__name__)

INFO = catalog.PROVIDERS["anthropic"]
API_VERSION = "2023-06-01"
MAX_MODEL_PAGES = 5
NO_CREDIT_CODES = ("enforced_spend_limit_reached", "billing_error")
NO_CREDIT_WORDS = ("credit balance", "spend limit", "usage limit")


@dataclass(frozen=True)
class AnthropicProvider:
    name: str
    model: str
    model_setting: str
    key_setting: str
    address_setting: str
    limits: Limits
    base_url: str
    key: str

    def __repr__(self) -> str:  # never show the key
        return f"AnthropicProvider({self.name}:{self.model} at {self.base_url})"

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self.key, "anthropic-version": API_VERSION}

    def body(self, request: Request) -> dict:
        return {
            "model": self.model,
            "max_tokens": self.limits.max_tokens,
            "system": request.system,
            "messages": [{"role": "user", "content": request.text}],
        }

    async def send(self, http: httpx.AsyncClient, request: Request) -> Answer:
        try:
            response = await http.post(f"{self.base_url}/v1/messages", json=self.body(request), headers=self._headers())
        except httpx.TransportError as err:
            raise ProviderError(Failure.UNAVAILABLE, f"network problem ({type(err).__name__})") from None
        if response.status_code != 200:
            raise self.failure(response)
        try:
            data = response.json()
            blocks = data["content"]
            # Only text blocks are the answer; thinking blocks, if any, are left out.
            text = "".join(b["text"] for b in blocks if isinstance(b, dict) and b.get("type") == "text"
                           and isinstance(b.get("text"), str))
        except (ValueError, KeyError, TypeError):
            raise ProviderError(Failure.BAD_RESPONSE, "the provider's response was not in the expected format") from None
        stop = {"end_turn": Stop.FINISHED, "stop_sequence": Stop.FINISHED, "max_tokens": Stop.LENGTH}.get(
            data.get("stop_reason"), Stop.OTHER)
        return Answer(text=text, stop=stop, usage=_usage(data))

    def failure(self, response: httpx.Response) -> ProviderError:
        status, code = response.status_code, error_code(response)
        detail = clean_detail(response, self.key)
        if status == 402 or code in NO_CREDIT_CODES or (
                status in (400, 429) and any(w in detail.lower() for w in NO_CREDIT_WORDS)):
            return ProviderError(
                Failure.NO_CREDIT,
                "anthropic: the account has no credit left or reached a spending limit; add credit in the "
                "Claude Console, or choose another model.",
                detail,
            )
        if status in (408, 409, 429, 529):  # 529: Anthropic is overloaded for a moment
            return ProviderError(Failure.BUSY, f"anthropic is busy (HTTP {status})", detail,
                                 retry_after_seconds(response.headers))
        if status >= 500:
            return ProviderError(Failure.UNAVAILABLE, f"anthropic had a problem (HTTP {status})", detail,
                                 retry_after_seconds(response.headers))
        if status in (401, 403):
            return ProviderError(Failure.BAD_KEY, f"anthropic refused the key (HTTP {status}); check {self.key_setting}",
                                 detail)
        return ProviderError(
            Failure.REJECTED,
            f"anthropic rejected the request (HTTP {status}); check the model name in {self.model_setting}",
            detail,
        )

    async def list_models(self, http: httpx.AsyncClient) -> list[str] | None:
        names: list[str] = []
        params: dict[str, str | int] = {"limit": 1000}
        for _ in range(MAX_MODEL_PAGES):
            try:
                response = await http.get(f"{self.base_url}/v1/models", params=params, headers=self._headers())
            except httpx.TransportError as err:
                raise ProviderError(Failure.UNAVAILABLE, f"network problem ({type(err).__name__})") from None
            if response.status_code in (401, 403):
                raise self.failure(response)
            if response.status_code != 200:
                return None
            try:
                data = response.json()
                names += [m["id"] for m in data["data"] if isinstance(m, dict) and isinstance(m.get("id"), str)]
                if not data.get("has_more") or not isinstance(data.get("last_id"), str):
                    return names
                params = {"limit": 1000, "after_id": data["last_id"]}
            except (ValueError, KeyError, TypeError):
                return None
        return names

    def lookup_name(self) -> str:
        return self.model


def _usage(data: dict) -> dict[str, int] | None:
    """Claude's token counts, in the same names every other provider uses."""
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return None
    prompt, completion = usage.get("input_tokens"), usage.get("output_tokens")
    if not isinstance(prompt, int) or not isinstance(completion, int):
        return None
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def build(model: str, model_setting: str, env: Mapping[str, str]) -> AnthropicProvider:
    problems: list[str] = []
    address_setting, key_setting = INFO["address_setting"], INFO["key_setting"]
    url = check_address(read(env, address_setting) or INFO["default_url"], address_setting, problems)
    key = read(env, key_setting)
    if not key:
        problems.append(f"{key_setting} is empty")
    limits = read_limits(env, "ANTHROPIC", problems, default_max=16_000)
    if problems:
        raise SetupError([f"anthropic: {p}" for p in problems])
    return AnthropicProvider(name="anthropic", model=model, model_setting=model_setting, key_setting=key_setting,
                             address_setting=address_setting, limits=limits, base_url=url, key=key)
