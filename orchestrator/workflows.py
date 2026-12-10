"""Run the stages of a scope, one after another.

  run_pipeline()     choose the scope -> check the agents are up -> run each stage in order,
                     then write the run report (see orchestrator/report.py)
  resume_pipeline()  continue a saved run from where it stopped (see orchestrator/resume.py)
  run_stage()        ask one agent once and check what it reports

Both start the same loop (_loop) from a LoopState: empty for a fresh run, rebuilt from the
saved report for a resume. The stages that write always receive the commit PatchPilot last
wrote, and refuse to write if the branch has moved since.

Each stage receives the request, the repository, the work branch, and the report of
the stage just before it.
A stage that fails stops the run. The result says which stage failed and why.
Retries are not done here: each LLM call retries itself (see common/llm.py).

Rework loop: a scope with a rule in REWORK (orchestrator/scope.py) checks the gates after its
last check stage. If they fail and rounds are left, development gets every open finding (the
blocking ones first) and the check stages run again, re-checking their earlier findings. When
the rounds are used up, the release stage opens a pull request only if nothing blocks; open
findings that do not block are listed on it. See common/gates.py for the rules.
"""

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

import httpx
from a2a.types import AgentCard
from pydantic import BaseModel

from common import gates, trace
from common.github import GitHubError, check_branch, parse_repo
from common.config import plain_http_allowed
from orchestrator import live, outcome, preflight, report, resume
from orchestrator.client import AgentError, ask_agent, fetch_card, open_http
from orchestrator.report import RunRecorder
from orchestrator.scope import (
    GATE_STAGES,
    REWORK,
    STAGES,
    WRITE_STAGES,
    ReworkRule,
    Scope,
    choose_scope,
    max_rework_rounds,
)
from orchestrator.state import LoopState
from schemas.analysis_planning import ImplementationPlan
from schemas.code_review import CodeReviewReport
from schemas.common import (
    MAX_AGENT_INPUT_CHARS,
    AgentStatus,
    GateFinding,
    GateSummary,
    ReworkRequest,
    StageInput,
)
from schemas.development_testing import DevelopmentResult
from schemas.run_report import Outcome, RunReport, StageStatus
from schemas.integration_release import IntegrationReleaseReport
from schemas.security import SecurityAssessment

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Agent:
    url: str
    schema: type[BaseModel]  # the shape this agent's answer must have


def _url(env_name: str, port: int) -> str:
    return os.environ.get(env_name, f"http://127.0.0.1:{port}")


# Every agent this orchestrator may use: where it lives and what it returns.
# The keys are the stage names used in orchestrator/scope.py.
# Addresses come from configuration only, never from model output.
AGENTS: dict[str, Agent] = {
    "analysis_planning": Agent(_url("ANALYSIS_PLANNING_AGENT_URL", 9101), ImplementationPlan),
    "development_testing": Agent(_url("DEVELOPMENT_TESTING_AGENT_URL", 9102), DevelopmentResult),
    "code_review": Agent(_url("CODE_REVIEW_AGENT_URL", 9103), CodeReviewReport),
    "security": Agent(_url("SECURITY_AGENT_URL", 9104), SecurityAssessment),
    "integration_release": Agent(_url("INTEGRATION_RELEASE_AGENT_URL", 9105), IntegrationReleaseReport),
}

@dataclass
class StageOutcome:
    """How one stage ended. A failed or blocked stage keeps the report it sent, if any."""
    status: StageStatus
    report: BaseModel | None = None
    error: str | None = None
    steps: list[dict] = field(default_factory=list)


class WorkflowResult(BaseModel):
    """What the orchestrator prints: a summary of the run report."""
    status: Literal["completed", "failed"]
    outcome: Outcome | None = None   # ready, needs_attention, blocked or no_changes, when completed
    pending: list[str] = []          # what a person still has to look at or do
    run_id: str
    attempt: int = 1                 # 1 for a fresh run; each --resume adds one
    scope: str
    repo: str                        # owner/repo
    branch: str | None = None        # the work branch, when the run had one
    results: dict[str, dict]         # stage name -> that agent's report (also for a failed or blocked stage)
    failed_stage: str | None = None
    blocked_stage: str | None = None
    rework_rounds: int = 0           # rework rounds used
    error: str | None = None
    report: str | None = None        # the folder the full run report was written to


# ---------- Small steps ----------

def check_request(request: str) -> str:
    request = request.strip()
    if not request or len(request) > MAX_AGENT_INPUT_CHARS:
        raise ValueError("Request is empty or too long")
    return request


def check_urls(names: list[str]) -> None:
    """Agent addresses must be https, except on this machine or a trusted private network."""
    for name in names:
        parts = urlsplit(AGENTS[name].url)
        if parts.scheme != "https" and not (parts.scheme == "http" and plain_http_allowed(parts.hostname)):
            raise RuntimeError(f"URL for agent {name} must be https")


async def discover(http: httpx.AsyncClient, names: list[str]) -> dict[str, AgentCard]:
    """Read the cards of the agents this run needs. All of them must be up."""
    cards = await asyncio.gather(*(fetch_card(http, n, AGENTS[n].url) for n in names))
    down = [n for n, card in zip(names, cards) if card is None]
    if down:
        raise RuntimeError(f"Agents not available: {', '.join(down)}")
    return dict(zip(names, cards))


def new_branch_name(run_id: str) -> str:
    """The work branch for this run, named after the run, for example patchpilot/3f9a1c2e."""
    return os.environ.get("GITHUB_BRANCH_PREFIX", "patchpilot/") + run_id


def build_input(
    request: str,
    repo: str,
    branch: str | None,
    issue: int | None,
    previous_stage: str | None,
    previous: dict | None,
    gates: GateSummary | None = None,
    rework: ReworkRequest | None = None,
    earlier_findings: list[GateFinding] | None = None,
    expected_head: str | None = None,
    brief: dict | None = None,
) -> StageInput:
    """What one stage receives. Only the report of the stage just before it is passed on.
    The release stage also receives the gates; in a rework round development receives the
    findings to fix, and review and security their earlier open findings to re-check. The
    stages that write receive the commit PatchPilot last wrote, to refuse a branch that moved."""
    return StageInput(
        request=request,
        repo=repo,
        branch=branch,
        issue=issue,
        previous_stage=previous_stage,
        previous_result=previous,
        gates=gates,
        rework=rework,
        earlier_findings=earlier_findings,
        expected_head=expected_head,
        brief=brief,
    )


def task_brief(plan: dict | None) -> dict | None:
    """What the change is meant to do, from the planning report: short enough for every later
    stage. None when there is no plan (then the request, and the issue, say what is wanted)."""
    try:
        parsed = ImplementationPlan.model_validate(plan)
    except Exception:
        return None
    files = list(dict.fromkeys([f.path for f in parsed.relevant_files]
                               + [p for step in parsed.implementation_plan for p in step.files]))
    brief = {
        "goal": parsed.task_summary,
        "requirements": [{"requirement": r.description, "acceptance_criteria": r.acceptance_criteria}
                         for r in parsed.requirements],
        "approach": parsed.selected_approach,
        "files_to_change": files[:30],
    }
    return {k: v for k, v in brief.items() if v}


def failed_reason(result) -> str:
    """The run's error when an agent reports FAILED: its own summary and first unresolved items,
    so the person sees why (for example, which files were refused) without opening the report."""
    summary = next((str(getattr(result, f)) for f in ("implementation_summary", "summary", "integration_summary")
                    if getattr(result, f, None)), "")
    items = [str(i) for i in getattr(result, "unresolved_items", [])[:3]]
    return " ".join(["agent reported FAILED:", summary, *items]).strip()[:800]


async def run_stage(
    http: httpx.AsyncClient, name: str, card: AgentCard, stage_input: StageInput, run_id: str
) -> StageOutcome:
    """Run one stage: ask the agent once, then check what the agent itself reports."""
    text = stage_input.model_dump_json(exclude_none=True)
    live.sent(name, describe_input(stage_input))
    try:
        result, steps = await ask_agent(http, card, text, AGENTS[name].schema, run_id,
                                        on_progress=lambda line: live.progress(name, line))
    except AgentError as err:
        live.received(name, None, f"failed: {err}")
        return StageOutcome("failed", error=str(err), steps=err.steps)
    live.received(name, result)
    live.blank()
    # The call worked, but the agent may report that the work did not. Keep its report.
    if result.status == AgentStatus.FAILED:
        return StageOutcome("failed", result, failed_reason(result), steps)
    if result.status == AgentStatus.BLOCKED:
        return StageOutcome("blocked", result, "agent reported BLOCKED", steps)
    log.info("stage %s completed", name)
    return StageOutcome("completed", result, steps=steps)


def describe_input(stage_input: StageInput) -> str:
    """One line for the live view: what this stage is asked to do."""
    if stage_input.rework:
        return (f"fix {len(stage_input.rework.findings)} findings "
                f"(rework round {stage_input.rework.round} of {stage_input.rework.max_rounds})")
    parts = [stage_input.request[:80]]
    if stage_input.earlier_findings:
        parts.append(f"and re-check {len(stage_input.earlier_findings)} earlier findings")
    if stage_input.previous_stage:
        parts.append(f"with the {live.name(stage_input.previous_stage)} report")
    if stage_input.branch:
        parts.append(f"on branch {stage_input.branch}")
    return ", ".join(parts)


# ---------- The pipeline ----------

def _rounds(max_rework: int | None) -> int:
    """The most rework rounds: --max-rework, else REWORK_MAX_ROUNDS (default 2); 0 turns them off."""
    if max_rework is not None and max_rework < 0:
        raise ValueError("--max-rework must be 0 or more")
    return max_rework if max_rework is not None else max_rework_rounds()


async def run_pipeline(
    request: str,
    repo_link: str,
    forced: Scope | None = None,
    branch: str | None = None,
    issue: int | None = None,
    allow_write: bool = False,
    max_rework: int | None = None,
) -> WorkflowResult:
    """Run the pipeline and write the run report, also when the run fails or cannot start."""
    recorder = RunRecorder(request, repo_link, branch, issue, allow_write)
    return await _execute(recorder, lambda: _start(recorder, request, repo_link, forced, branch, issue, allow_write,
                                                   _rounds(max_rework)))


async def resume_pipeline(run_id: str, allow_write: bool = False, max_rework: int | None = None) -> WorkflowResult:
    """Continue a saved run from where it stopped (see orchestrator/resume.py).

    The request, repository, scope, branch and issue come from the saved report. Writing still
    needs `allow_write`. A refused resume raises ValueError and leaves the saved report as it was.
    """
    rounds = _rounds(max_rework)
    run, folder = resume.load(run_id)
    with resume.lock(folder):
        try:
            scope = Scope(run.scope or "")
        except ValueError:
            raise ValueError(f"run {run_id} has no scope to resume; start a new run") from None
        names = STAGES[scope]
        state, restarted_at = resume.plan(run, names, REWORK.get(scope), rounds)
        if WRITE_STAGES & set(names):
            if not allow_write:
                raise ValueError(f"Run {run_id} changes the repository; allow it with --allow-write")
            if run.branch != new_branch_name(run_id):
                # PatchPilot only writes to a branch it created for this run.
                raise ValueError(f"run {run_id} wrote to {run.branch}, a branch it did not create; it cannot be resumed")
        check_urls(names)
        log.info("resuming run %s at %s", run_id, restarted_at)
        saved = (folder / "report.json").read_text(encoding="utf-8")
        recorder = RunRecorder.resumed(run, restarted_at, allow_write)
        extra_round = state.round_number > run.rework_rounds  # a blocked run: the resume starts a new round

        async def body() -> None:
            live.say("PatchPilot", f"resuming run {run_id} at {restarted_at}   repo {run.repo}")
            preflight.check_settings()
            await preflight.check_model_names()
            live.blank()
            if extra_round:
                recorder.rework_round(state.round_number)
                trace.record("rework_round", round=state.round_number, of=state.rounds_allowed, resumed=True,
                             findings_to_fix=len(state.rework.findings) if state.rework else 0)
            await _loop(recorder, run.request, run.repo or "", run.branch, run.issue, names, REWORK.get(scope), state)

        try:
            return await _execute(recorder, body)
        except (ValueError, RuntimeError):
            # Nothing ran in this attempt (a setting is missing, the agents are down): the run keeps
            # the state it had, so the next resume restarts at the same point, rework round included.
            # The attempt that could not start is still listed, with its error.
            if not any(s.attempt == recorder.report.attempt and s.started_at for s in recorder.report.stages):
                before = RunReport.model_validate_json(saved)
                before.attempts, before.attempt = recorder.report.attempts, recorder.report.attempt
                before.seconds = recorder.report.seconds
                report.save(before)
            raise


async def _execute(recorder: RunRecorder, body) -> WorkflowResult:
    """Run `body`, then write the run report, also when the run fails or stops unexpectedly."""
    with trace.collect(recorder.run_id) as steps:
        try:
            await body()
        except (ValueError, RuntimeError) as err:   # bad request, missing setting, agent down
            report.save(recorder.finish(steps, error=str(err)))
            raise
        except BaseException:
            report.save(recorder.finish(steps, error="the run stopped unexpectedly; see the orchestrator log"))
            raise
    run = recorder.finish(steps)
    run = recorder.assessed(*outcome.assess(run))
    folder = report.save(run)
    return WorkflowResult(
        status="completed" if run.status == "completed" else "failed",
        outcome=run.outcome,
        pending=run.pending,
        run_id=run.run_id,
        attempt=run.attempt,
        scope=run.scope or "",
        repo=run.repo or "",
        branch=run.branch,
        results=outcome.latest_reports(run),
        failed_stage=run.failed_stage,
        blocked_stage=run.blocked_stage,
        rework_rounds=run.rework_rounds,
        error=run.error,
        report=str(folder) if folder else None,
    )


async def _start(
    recorder: RunRecorder,
    request: str,
    repo_link: str,
    forced: Scope | None,
    branch: str | None,
    issue: int | None,
    allow_write: bool,
    rounds: int,
) -> None:
    """A fresh run: check the input, choose the scope, then run the stages from the first."""
    request = check_request(request)
    if issue is not None and issue < 1:
        raise ValueError("Issue number is not valid")
    try:
        repo = parse_repo(repo_link)              # the link becomes owner/repo, or is refused
        if branch is not None:
            check_branch(branch)
    except GitHubError as err:
        raise ValueError(str(err)) from None

    live.say("PatchPilot", f"run {recorder.run_id}   repo {repo}")
    preflight.check_settings()                    # 0. is every stage's model set up and known?
    await preflight.check_model_names()
    scope = await choose_scope(request, forced)   # 1. which stages does this need?
    live.say("Scope", f"{scope.value} ({'set with --scope' if forced else 'chosen by the model'})")
    live.blank()
    names = STAGES[scope]
    check_urls(names)
    if WRITE_STAGES & set(names):
        # Writing is never decided by the LLM alone: the caller must have allowed it.
        if not allow_write:
            raise ValueError(f"Scope '{scope.value}' changes the repository; allow it with --allow-write")
        if branch is not None:
            # PatchPilot writes only to a branch it creates in this run, never to one given to it.
            raise ValueError(
                f"Scope '{scope.value}' writes to a new branch of its own ({new_branch_name(recorder.run_id)}); "
                "leave out --branch, which is only for reviewing an existing branch"
            )
        branch = new_branch_name(recorder.run_id)
    recorder.planned(repo, scope.value, names, branch)
    await _loop(recorder, request, repo, branch, issue, names, REWORK.get(scope), LoopState(rounds_allowed=rounds))


async def _loop(
    recorder: RunRecorder,
    request: str,
    repo: str,
    branch: str | None,
    issue: int | None,
    names: list[str],
    rule: ReworkRule | None,
    state: LoopState,
) -> None:
    """Run the stages from `state.position`, looping back on rework. Everything that happens is
    written into `recorder`; `state` says where to start (a fresh run starts at the first stage)."""
    # The agents needed from here on, including the one a rework round goes back to.
    first = min([state.position] + ([names.index(rule.back_to)] if rule and rule.back_to in names else []))
    async with open_http() as http:
        cards = await discover(http, names[first:])  # 2. are those agents up, with today's settings?
        preflight.check_agents(cards)
        trace.record("agents_checked", agents=names[first:])
        while state.position < len(names):        # 3. one stage after another, looping back on rework
            name = names[state.position]
            stage_input = build_input(
                request, repo, branch, issue, state.previous_stage, state.previous,
                gates=recorder.gated(outcome.gate_summary(state.reports, state.findings)) if name in GATE_STAGES else None,
                rework=state.rework if rule and name == rule.back_to else None,
                earlier_findings=[f for f in state.findings.get(name, []) if f.status == "open"]
                if state.round_number and rule and name in rule.checks else None,
                expected_head=state.last_head if name in WRITE_STAGES else None,
                brief=task_brief(state.reports.get("analysis_planning")) if name != "analysis_planning" else None,
            )
            recorder.stage_started(
                name,
                received=stage_input.model_dump(mode="json", exclude={"previous_result"}, exclude_none=True),
                received_report_of=state.previous_stage,
                round_number=state.round_number,
            )
            ended = await run_stage(http, name, cards[name], stage_input, recorder.run_id)
            dumped = ended.report.model_dump(mode="json") if ended.report is not None else None
            recorder.stage_finished(name, ended.status, dumped, ended.error, ended.steps, round_number=state.round_number)
            if ended.status != "completed":
                log.error("stage %s %s: %s", name, ended.status, ended.error)
                return
            state.previous_stage, state.previous = name, dumped
            state.reports[name] = dumped
            if name in gates.REPORT_TYPES:
                state.findings[name] = gates.track(name, dumped, state.findings.get(name, []), state.round_number)
                recorder.tracked(state.findings)
            if isinstance(ended.report, DevelopmentResult):
                written = ended.report.files_created + ended.report.files_modified
                state.changed += [p for p in written if p not in state.changed]
                state.last_head = ended.report.head_commit or state.last_head

            # 4. After the last check of a round: if the gates fail and rounds are left, go back and fix.
            if rule and name == rule.checks[-1]:
                summary = recorder.gated(outcome.gate_summary(state.reports, state.findings))
                if not summary.passed and state.round_number < state.rounds_allowed:
                    state.round_number += 1
                    state.rework = ReworkRequest(
                        round=state.round_number,
                        max_rounds=state.rounds_allowed,
                        findings=gates.prioritized(summary.blocking + summary.open),  # every open finding
                        plan=state.reports.get("analysis_planning"),
                        changed_files=list(state.changed),
                    )
                    log.info("gates failed: rework round %d of %d", state.round_number, state.rounds_allowed)
                    trace.record("rework_round", round=state.round_number, of=state.rounds_allowed,
                                 blocking=len(summary.blocking), open_not_blocking=len(summary.open))
                    recorder.rework_round(state.round_number)
                    state.position = names.index(rule.back_to)
                    continue
            state.position += 1

# ---------- --check ----------

AGENT_START_WAIT_S = 30   # --check right after `docker compose up` gives the agents this long to come up
AGENT_START_POLL_S = 2


async def _cards_when_up(http: httpx.AsyncClient, names: list[str]) -> list[AgentCard | None]:
    """Every agent's card. An agent that does not answer yet is asked again for a short while:
    right after the containers start (./start), a server may not be listening yet."""
    cards = list(await asyncio.gather(*(fetch_card(http, n, AGENTS[n].url) for n in names)))
    waited = 0.0
    while any(card is None for card in cards) and waited < AGENT_START_WAIT_S:
        if waited == 0:
            live.say("", "waiting for the agents to start ...")
        await asyncio.sleep(AGENT_START_POLL_S)
        waited += AGENT_START_POLL_S
        missing = [i for i, card in enumerate(cards) if card is None]
        found = await asyncio.gather(*(fetch_card(http, names[i], AGENTS[names[i]].url) for i in missing))
        for i, card in zip(missing, found):
            cards[i] = card
    return cards

async def run_check() -> int:
    """--check: the start-of-run checks, one tiny request to each model, and whether the agents
    are up with today's settings. Prints what it finds; returns the exit code (0: all good)."""
    live.say("PatchPilot", "checking the model settings, the models and the agents")
    try:
        preflight.check_settings()
    except RuntimeError as err:
        lines = str(err).splitlines()
        if lines and lines[0].startswith("Stopped before any work"):
            lines = lines[1:]  # the title says "stopped": --check stops anyway
        live.blank()
        live.say("Problems", "")
        for line in lines:
            live.say("", line)
        return 1
    problems: list[str] = []
    try:
        await preflight.check_model_names()
    except RuntimeError as err:
        problems += [line.strip(" -") for line in str(err).splitlines()[1:-1]]
    live.blank()
    live.say("Models", "one small request to each model:")
    problems += await preflight.test_models()

    live.blank()
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as http:
        cards = await _cards_when_up(http, list(AGENTS))
    first = True
    for name, card in zip(AGENTS, cards):
        if card is None:
            state = "not running: start the agents with docker compose up -d"
            problems.append(f"the {live.name(name)} agent is not running")
        elif preflight.setup_problem(card):
            state = f"running, but not set up: {preflight.setup_problem(card)}"
        else:
            state = f"running with {preflight.running_model(card) or 'an unknown model'}"
        live.say("Agents" if first else "", f"{live.name(name):<18} {state}")
        first = False
    up = {n: c for n, c in zip(AGENTS, cards) if c is not None}
    try:
        preflight.check_agents(up)
    except RuntimeError as err:
        problems += [line.strip(" -") for line in str(err).splitlines()[1:-1]]

    live.blank()
    if problems:
        live.say("Problems", "")
        for p in problems:
            live.say("", p)
        return 1
    live.say("All good", "you can start a run")
    return 0
