"""openai: OpenAI's own API, through Chat Completions.

  MODEL=openai:<model>      e.g. openai:gpt-6.2-sol (see providers/catalog.py)
  OPENAI_API_KEY            required
  OPENAI_BASE_URL           optional; default https://api.openai.com/v1 (set it for a proxy)
  OPENAI_MAX_TOKENS         optional; the longest reply, default 16000
  OPENAI_CONTEXT_TOKENS, OPENAI_CHARS_PER_TOKEN, OPENAI_JSON_MODE   optional

Chat Completions is still supported for current models. Only tool calls need OpenAI's newer
Responses API, and PatchPilot does not use tools yet. The reply cap is sent as
max_completion_tokens (OpenAI replaced max_tokens), and temperature is never sent, which
current models want left out. The reply cap includes the model's hidden reasoning, so it is
generous by default.
"""

from collections.abc import Mapping

from providers import catalog, openai_style

INFO = catalog.PROVIDERS["openai"]


def build(model: str, model_setting: str, env: Mapping[str, str]) -> openai_style.OpenAIStyleProvider:
    return openai_style.build(
        env,
        name="openai",
        model=model,
        model_setting=model_setting,
        prefix="OPENAI",
        key_required=True,
        default_url=INFO["default_url"],
        default_max=16_000,
        max_tokens_field="max_completion_tokens",
        no_credit_hint="See your OpenAI billing page.",
    )
