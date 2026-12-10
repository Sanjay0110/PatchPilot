"""openai_compatible: any server that speaks the OpenAI way, with today's LLM_* settings.

This is how PatchPilot has always reached a model, kept exactly as it was:

  LLM_BASE_URL         the address, ending at /v1 (required)
  LLM_API_KEY          the key; any non-empty text for a local server (required)
  LLM_CONTEXT_TOKENS   the model's context window (optional)
  LLM_MAX_TOKENS       the longest reply, in tokens (default 2000)
  LLM_CHARS_PER_TOKEN  for the size estimate (default 3.5)
  LLM_JSON_MODE        none (default) or json_object

Chosen with MODEL=openai_compatible:<model>, or, with no MODEL line at all, by LLM_MODEL.
"""

from collections.abc import Mapping

from providers import openai_style


def build(model: str, model_setting: str, env: Mapping[str, str]) -> openai_style.OpenAIStyleProvider:
    return openai_style.build(
        env,
        name="openai_compatible",
        model=model,
        model_setting=model_setting,
        prefix="LLM",
        key_required=True,
    )
