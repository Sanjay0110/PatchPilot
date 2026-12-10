"""ollama: models on your own machine through Ollama, free and private.

  MODEL=ollama:<model>      e.g. ollama:qwen3:8b; the model must be pulled first
  OLLAMA_BASE_URL           optional; default http://host.docker.internal:11434/v1 inside
                            Docker, http://localhost:11434/v1 outside it
  OLLAMA_CONTEXT_TOKENS     strongly advised: the context Ollama runs with (see below)
  OLLAMA_MAX_TOKENS         optional; the longest reply, default 2000
  OLLAMA_CHARS_PER_TOKEN, OLLAMA_JSON_MODE, OLLAMA_API_KEY   optional

Two things about Ollama matter:
  - Its default context is small (4,096 tokens on machines with less than 24 GB of graphics
    memory). Start it with OLLAMA_CONTEXT_LENGTH=16384 or more, and set OLLAMA_CONTEXT_TOKENS
    here to the same number, so PatchPilot checks every prompt before sending it.
  - When a prompt is too long it does not fail: it silently drops part of it. PatchPilot
    compares the tokens Ollama says it read with its own estimate after every call, and stops
    with a clear message when far fewer were read.
"""

import os
from collections.abc import Mapping

from providers import openai_style
from providers.base import Answer, Failure, ProviderError, Request

IN_DOCKER_URL = "http://host.docker.internal:11434/v1"
LOCAL_URL = "http://localhost:11434/v1"
CUT_RATIO = 0.5        # fewer than half the estimated tokens read can mean the prompt was cut ...
NEAR_CONTEXT = 0.75    # ... but only when what was read nearly fills a context Ollama runs with
MIN_CHECKED_TOKENS = 1_000  # short prompts are not checked: the estimate is too rough there
# Context sizes Ollama runs with when it is not told otherwise (they depend on the machine).
OLLAMA_DEFAULT_CONTEXTS = (2_048, 4_096, 8_192, 32_768, 262_144)


def looks_cut(read: int | None, estimated: float, context: int | None) -> bool:
    """Did Ollama shorten the prompt? Ollama cuts a long prompt down to its context, so a cut
    prompt reads far fewer tokens than estimated AND nearly fills that context. Text that only
    tokenizes compactly (repeated characters, generated data) reads few tokens too, but does
    not land at a context size, so it is not mistaken for a cut."""
    if read is None or estimated < MIN_CHECKED_TOKENS or read >= estimated * CUT_RATIO:
        return False
    contexts = (context,) if context else OLLAMA_DEFAULT_CONTEXTS
    return any(NEAR_CONTEXT * size <= read <= size for size in contexts)


class OllamaProvider(openai_style.OpenAIStyleProvider):
    async def send(self, http, request: Request) -> Answer:
        answer = await super().send(http, request)
        read = (answer.usage or {}).get("prompt_tokens")
        estimated = (len(request.system) + len(request.text)) / self.limits.chars_per_token
        if looks_cut(read, estimated, self.limits.context_tokens):
            raise ProviderError(
                Failure.PROMPT_CUT,
                f"Ollama cut the prompt: it read {read} tokens of about {round(estimated)}. Start Ollama with a "
                f"larger context (OLLAMA_CONTEXT_LENGTH) and set OLLAMA_CONTEXT_TOKENS to the same number",
            )
        return answer

    def lookup_name(self) -> str:
        # Ollama lists "qwen3:latest" for a model pulled as "qwen3".
        return self.model if ":" in self.model else f"{self.model}:latest"


def default_url() -> str:
    """Inside a container, "localhost" is the container itself; Ollama runs on the machine."""
    return IN_DOCKER_URL if os.path.exists("/.dockerenv") else LOCAL_URL


def build(model: str, model_setting: str, env: Mapping[str, str]) -> openai_style.OpenAIStyleProvider:
    return openai_style.build(
        env,
        name="ollama",
        model=model,
        model_setting=model_setting,
        prefix="OLLAMA",
        key_required=False,
        default_url=default_url(),
        cls=OllamaProvider,
    )
