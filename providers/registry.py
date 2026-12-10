"""The chooser: which provider and model a stage uses, built from .env.

Each stage reads its own line, or the shared one:

  MODEL=provider:model                 every stage, unless it has its own line
  MODEL_SCOPE / MODEL_PLANNING / MODEL_DEVELOPMENT / MODEL_REVIEW / MODEL_SECURITY / MODEL_RELEASE

The value is split at the first colon, so model names with their own colons still work
(ollama:qwen3:4b). The provider is always written; it is never guessed.

With no MODEL line at all, today's settings still work: LLM_MODEL means
openai_compatible:<LLM_MODEL>.

Providers:
  - built in: a file in this folder, loaded only when a stage uses it, so a problem in one
    provider's file or settings cannot affect a stage that uses another;
  - your own name for any other OpenAI-compatible server, with its own settings
    <NAME>_BASE_URL and <NAME>_API_KEY (see providers/openai_style.py).
"""

import importlib
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass

from providers import openai_style
from providers.base import Provider, SetupError, read

log = logging.getLogger(__name__)

STAGES = ("scope", "planning", "development", "review", "security", "release")

# Built-in providers: name -> the module that builds it. Each module has
# build(model, model_setting, env) -> Provider.
BUILT_IN = {
    "anthropic": "providers.anthropic",
    "openai": "providers.openai",
    "huggingface": "providers.huggingface",
    "ollama": "providers.ollama",
    "openai_compatible": "providers.openai_compatible",
}
# Names kept for providers that are planned. They cannot be used as your own names.
PLANNED: tuple[str, ...] = ()
# Names whose settings would clash with built-in ones (LLM_*, HF_*), or with MODEL itself.
CLASHING = ("llm", "hf", "model")

_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
MAX_MODEL_CHARS = 200


@dataclass(frozen=True)
class Choice:
    """What a stage's setting says: which provider, which model, and which line said so."""

    stage: str | None
    provider: str
    model: str
    setting: str   # e.g. MODEL_REVIEW, MODEL or LLM_MODEL


def choose(stage: str | None, env: Mapping[str, str]) -> Choice:
    """Read the setting for `stage` (None: the shared MODEL line only)."""
    if stage is not None and stage not in STAGES:
        raise ValueError(f"unknown stage {stage!r}")
    if stage is not None:
        setting = f"MODEL_{stage.upper()}"
        if value := read(env, setting):
            return _split(stage, setting, value)
    if value := read(env, "MODEL"):
        return _split(stage, "MODEL", value)
    if legacy := read(env, "LLM_MODEL"):
        return Choice(stage, "openai_compatible", _checked_model(legacy, "LLM_MODEL"), "LLM_MODEL")
    raise SetupError(["no model chosen: set MODEL=provider:model in .env, for example MODEL=openai_compatible:<model>"])


def _split(stage: str | None, setting: str, value: str) -> Choice:
    provider, colon, model = value.partition(":")
    provider = provider.strip().lower()
    if not colon or not provider or not model.strip():
        raise SetupError([f"{setting} must look like provider:model, for example openai_compatible:<model>"])
    if not _NAME.fullmatch(provider):
        raise SetupError([f"{setting}: a provider name uses only lowercase letters, digits and _, and starts with a letter"])
    return Choice(stage, provider, _checked_model(model.strip(), setting), setting)


def _checked_model(model: str, setting: str) -> str:
    """A model name is sent to the provider as is; refuse anything that is not plain text."""
    if len(model) > MAX_MODEL_CHARS or not model.isprintable() or any(c.isspace() for c in model):
        raise SetupError([f"{setting}: the model name must be one word of plain text, at most {MAX_MODEL_CHARS} characters"])
    return model


def build(choice: Choice, env: Mapping[str, str]) -> Provider:
    """Build the chosen provider from its own settings. Raises SetupError naming every problem."""
    try:
        return _build(choice.provider, choice.model, choice.setting, env)
    except SetupError as err:
        where = f"stage {choice.stage}" if choice.stage else "the default model"
        raise SetupError([f"{where} ({choice.setting}): {p}" for p in err.problems]) from None


def _build(name: str, model: str, setting: str, env: Mapping[str, str]) -> Provider:
    if name in BUILT_IN:
        return _load_built_in(name).build(model, setting, env)
    if name in PLANNED:
        raise SetupError([
            f"the provider '{name}' is planned but not available yet; use another provider, "
            f"or your own name for an OpenAI-compatible server (see .env.example)"
        ])
    if name in CLASHING:
        raise SetupError([f"'{name}' cannot be a provider name, because its settings would clash with built-in ones"])
    # Your own name: any other OpenAI-compatible server, with its own address and key.
    return openai_style.build(env, name=name, model=model, model_setting=setting,
                              prefix=name.upper(), key_required=False)


def provider_status(name: str, env: Mapping[str, str]) -> tuple[Provider | None, list[str]]:
    """Is this provider set up, whichever stage uses it? (the provider, []) when it is,
    (None, problems) when it is not. Used to list the providers in the start-of-run check."""
    try:
        return _build(name, "-", "MODEL", env), []
    except SetupError as err:
        return None, [p.split(": ", 1)[-1] for p in err.problems]


def _load_built_in(name: str):
    """Import one provider's file. A broken file disables only that provider."""
    try:
        return importlib.import_module(BUILT_IN[name])
    except Exception as err:  # any import-time failure stays inside this provider
        log.exception("provider %s could not be loaded", name)
        raise SetupError([f"the provider '{name}' could not be loaded ({type(err).__name__}); see the log"]) from None


def provider_for(stage: str | None, env: Mapping[str, str]) -> Provider:
    """The provider a stage uses, built and checked."""
    return build(choose(stage, env), env)


@dataclass(frozen=True)
class StageCheck:
    stage: str
    label: str | None      # provider:model, when the setting could be read
    problems: list[str]    # empty: ready


def check_stages(env: Mapping[str, str]) -> list[StageCheck]:
    """Check every stage's provider at once, for the start-of-run check."""
    checks = []
    for stage in STAGES:
        label = None
        try:
            choice = choose(stage, env)
            label = f"{choice.provider}:{choice.model}"
            build(choice, env)
        except SetupError as err:
            checks.append(StageCheck(stage, label, err.problems))
            continue
        checks.append(StageCheck(stage, label, []))
    return checks
