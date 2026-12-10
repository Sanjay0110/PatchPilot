"""Checks before any work: is every stage's model set up, do the model names exist, and are
the agents running with the settings that .env holds now?

  check_settings()     every stage's provider has what it needs (key, address); free, no network
  check_model_names()  each provider's free "list models" request knows the model name
  check_agents()       each agent's card says it runs with the model .env names now
  test_models()        one tiny real request per distinct model (only for --check; costs a few tokens)

All six stages are checked on every run, whatever the scope, so a wrong line in .env is found
at once instead of in the one run that happens to use it. Every problem is listed together.
Nothing here prints or stores a key.
"""

import difflib
import os
import re
import time
from collections.abc import Mapping

import httpx
from a2a.types import AgentCard
from pydantic import BaseModel

from common import llm
from orchestrator import live
from providers import catalog, registry
from providers.base import Provider, ProviderError
from schemas.common import MODEL_EXTENSION, SETUP_EXTENSION, SETUP_HINT
from providers.base import Failure

# The orchestrator's names for the agents' stages -> the stage names used in MODEL_<STAGE>.
AGENT_STAGE = {
    "analysis_planning": "planning",
    "development_testing": "development",
    "code_review": "review",
    "security": "security",
    "integration_release": "release",
}
LIST_TIMEOUT_S = 20
RESTART_HINT = "Fix .env (python3 configure.py can write it for you), then restart the agents with: docker compose up -d"
NOT_SET_UP = ("PatchPilot is not set up yet. Run python3 configure.py: it asks a few questions and writes .env.\n"
              "(Or copy .env.example to .env and fill it in.) Then start the agents with: docker compose up -d")


def _fail(title: str, problems: list[str], hint: str = RESTART_HINT) -> RuntimeError:
    lines = "\n".join(f"  - {p}" for p in problems)
    return RuntimeError(f"{title}\n{lines}\n{hint}")


# ---------- 1. Settings ----------

def check_settings(env: Mapping[str, str] | None = None) -> list[registry.StageCheck]:
    """Show which providers are set up and which model each stage uses; stop with every
    problem listed when a stage's provider is not set up."""
    env = os.environ if env is None else env
    secret = bool(env.get("A2A_SERVICE_TOKEN", "").strip())
    if not secret and not any(env.get(n, "").strip() for n in ("MODEL", "LLM_MODEL")):
        raise RuntimeError(NOT_SET_UP)  # nothing is set up: say how to start, not what is missing
    checks = registry.check_stages(env)
    _show(checks, env)
    broken = [c for c in checks if c.problems]
    problems = _grouped([p for c in broken for p in c.problems])
    if not secret:
        problems.append("A2A_SERVICE_TOKEN (the agents' shared secret) is empty; python3 configure.py creates one")
    if problems:
        stages = len(broken)
        title = (f"Stopped before any work: {stages} stage{'s' if stages > 1 else ''} "
                 f"use{'' if stages > 1 else 's'} a model that is not set up." if stages
                 else "Stopped before any work: a setting is missing.")
        raise _fail(title, problems)
    return checks


_STAGE_PROBLEM = re.compile(r"^stage (\w+) \(([^)]+)\): (.*)$")


def _grouped(problems: list[str]) -> list[str]:
    """One line per distinct problem, naming every stage it affects, instead of one per stage."""
    stages_of: dict[tuple[str, str], list[str]] = {}
    others: list[str] = []
    for problem in problems:
        match = _STAGE_PROBLEM.match(problem)
        if match:
            stages_of.setdefault((match.group(2), match.group(3)), []).append(match.group(1))
        else:
            others.append(problem)
    grouped = [f"{'stage' if len(s) == 1 else 'stages'} {', '.join(s)} ({setting}): {text}"
               for (setting, text), s in stages_of.items()]
    return grouped + list(dict.fromkeys(others))


def _show(checks: list[registry.StageCheck], env: Mapping[str, str]) -> None:
    used = {c.label.split(":", 1)[0] for c in checks if c.label}
    names = list(catalog.PROVIDERS) + sorted(used - set(catalog.PROVIDERS))
    first = True
    for name in names:
        provider, problems = registry.provider_status(name, env)
        if provider is None and name not in used:
            continue  # neither set up nor used: not mentioned
        if provider is not None:
            state = "ready" + ("" if name in used else ", not used") + f"   {provider.base_url}"
        else:
            state = "not set up: " + "; ".join(problems)
        live.say("Providers" if first else "", f"{name:<18} {state}")
        first = False
    by_label: dict[str, list[str]] = {}
    for c in checks:
        by_label.setdefault(c.label or "(no model chosen)", []).append(c.stage)
    first = True
    for label, stages in by_label.items():
        broken = any(c.problems for c in checks if c.stage in stages)
        live.say("Stages" if first else "", f"{', '.join(stages):<44} {label}{'   not set up' if broken else ''}")
        first = False


# ---------- 2. Model names ----------

def _distinct(env: Mapping[str, str]) -> dict[str, tuple[Provider, list[str]]]:
    """provider:model -> (the provider, the stages that use it)."""
    found: dict[str, tuple[Provider, list[str]]] = {}
    for stage in registry.STAGES:
        p = registry.provider_for(stage, env)
        label = llm.label(p)
        if label in found:
            found[label][1].append(stage)
        else:
            found[label] = (p, [stage])
    return found


async def check_model_names(env: Mapping[str, str] | None = None) -> None:
    """Ask each provider which models it offers (free) and stop when a model name is unknown,
    with the closest names. A provider without such a list, or one that cannot be reached
    right now, is skipped with a note: the run then finds out on its first call."""
    env = os.environ if env is None else env
    problems: list[str] = []
    lists: dict[tuple[str, str], list[str] | None] = {}
    async with httpx.AsyncClient(timeout=LIST_TIMEOUT_S, transport=llm._transport) as http:
        for label, (p, stages) in _distinct(env).items():
            where = ", ".join(stages)
            key = (p.name, getattr(p, "base_url", ""))
            try:
                if key not in lists:
                    lists[key] = await p.list_models(http)
            except ProviderError as err:
                if err.kind == Failure.UNAVAILABLE:
                    problems.append(f"{where}: cannot reach {p.name} at {getattr(p, 'base_url', '?')}: "
                                    f"is it running, and is the address right? ({err})")
                else:
                    problems.append(f"{where}: {err}" + (f" (the provider said: {err.detail})" if err.detail else ""))
                lists[key] = None
                continue
            names = lists[key]
            if names is None:
                live.say("", f"{label:<44} model name not checked: {p.name} did not list its models")
                continue
            wanted = p.lookup_name()
            if wanted not in names:
                close = difflib.get_close_matches(wanted, names, n=3, cutoff=0.4)
                hint = f"; did you mean {', '.join(close)}?" if close else ""
                problems.append(f"{where}: {p.name} has no model named '{wanted}'{hint} "
                                f"(set in {p.model_setting})")
    if problems:
        raise _fail("Stopped before any work: a model could not be reached or found, or a key was refused.", problems)


# ---------- 3. The agents ----------

def setup_problem(card: AgentCard) -> str | None:
    """What an agent says is missing from its settings, or None when it is set up."""
    for ext in card.capabilities.extensions:
        if ext.uri == SETUP_EXTENSION and "problem" in ext.params:
            return live.safe(str(ext.params["problem"]), 500)
    return None


def running_model(card: AgentCard) -> str | None:
    """The provider:model an agent's card says it runs with, or None for an older agent."""
    for ext in card.capabilities.extensions:
        if ext.uri == MODEL_EXTENSION and "model" in ext.params:
            return live.safe(str(ext.params["model"]), 250)
    return None


def check_agents(cards: Mapping[str, AgentCard], env: Mapping[str, str] | None = None) -> None:
    """Stop when an agent still runs with an older .env: it was not restarted after a change."""
    env = os.environ if env is None else env
    problems = []
    for name, card in cards.items():
        stage = AGENT_STAGE.get(name)
        problem = setup_problem(card)
        if problem:
            problems.append(f"the {live.name(name)} agent is not set up: {problem}")
            continue
        running = running_model(card)
        if stage is None or running is None:
            continue
        choice = registry.choose(stage, env)
        expected = f"{choice.provider}:{choice.model}"
        if running != expected:
            problems.append(f"the {live.name(name)} agent runs with {running}, but .env now says {expected}")
    if problems:
        raise _fail("Stopped before any work: the agents are not running with today's settings.", problems,
                    f"If .env is fixed, restart them with: docker compose up -d. Otherwise: {SETUP_HINT}")


# ---------- 4. A real request (--check only) ----------

class _Pong(BaseModel):
    ok: bool


async def test_models(env: Mapping[str, str] | None = None) -> list[str]:
    """One tiny request to each distinct model. Returns the problems found (empty: all answered)."""
    env = os.environ if env is None else env
    problems = []
    for label, (p, stages) in _distinct(env).items():
        started = time.monotonic()
        try:
            await llm.call_with(p, "This is a connection test.", 'Reply with {"ok": true}.', _Pong)
        except llm.LLMError as err:
            live.say("", f"{label:<44} did not answer: {err}")
            problems.append(f"{', '.join(stages)}: {label} did not answer: {err}")
            continue
        live.say("", f"{label:<44} answered in {time.monotonic() - started:.1f}s")
    return problems

