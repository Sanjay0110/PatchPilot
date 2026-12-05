"""Run the stages of a scope, one after another.

  run_pipeline()  choose the scope -> check the agents are up -> run each stage in order,
                  then write the run report (see orchestrator/report.py)
  run_stage()     ask one agent once and check what it reports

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
from orchestrator import outcome, report
from orchestrator.client import AgentError, ask_agent, fetch_card, open_http
from orchestrator.report import RunRecorder
from orchestrator.scope import REWORK, STAGES, Scope, choose_scope, max_rework_rounds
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
from schemas.run_report import Outcome, StageStatus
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

# Stages that change the repository. They run only when the caller allows writing.
WRITE_STAGES = {"development_testing", "integration_release"}

# Stages that also receive the gates over all earlier reports (see common/gates.py).
GATE_STAGES = {"integration_release"}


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
    previous: BaseModel | None,
    gates: GateSummary | None = None,
    rework: ReworkRequest | None = None,
    earlier_findings: list[GateFinding] | None = None,
) -> StageInput:
    """What one stage receives. Only the report of the stage just before it is passed on.
    The release stage also receives the gates; in a rework round development receives the
    findings to fix, and review and security their earlier open findings to re-check."""
    return StageInput(
        request=request,
        repo=repo,
        branch=branch,
        issue=issue,
        previous_stage=previous_stage,
        previous_result=previous.model_dump(mode="json") if previous is not None else None,
        gates=gates,
        rework=rework,
        earlier_findings=earlier_findings,
    )


async def run_stage(
    http: httpx.AsyncClient, name: str, card: AgentCard, stage_input: StageInput, run_id: str
) -> StageOutcome:
    """Run one stage: ask the agent once, then check what the agent itself reports."""
    text = stage_input.model_dump_json(exclude_none=True)
    try:
        result, steps = await ask_agent(http, card, text, AGENTS[name].schema, run_id)
    except AgentError as err:
        return StageOutcome("failed", error=str(err), steps=err.steps)
    # The call worked, but the agent may report that the work did not. Keep its report.
    if result.status == AgentStatus.FAILED:
        return StageOutcome("failed", result, "agent reported FAILED", steps)
    if result.status == AgentStatus.BLOCKED:
        return StageOutcome("blocked", result, "agent reported BLOCKED", steps)
    log.info("stage %s completed", name)
    return StageOutcome("completed", result, steps=steps)


# ---------- The pipeline ----------

async def run_pipeline(
    request: str,
    repo_link: str,
    forced: Scope | None = None,
    branch: str | None = None,
    issue: int | None = None,
    allow_write: bool = False,
    max_rework: int | None = None,
) -> WorkflowResult:
    """Run the pipeline and write the run report, also when the run fails or cannot start.

    `max_rework` limits rework rounds; None uses REWORK_MAX_ROUNDS (default 2), 0 turns them off.
    """
    if max_rework is not None and max_rework < 0:
        raise ValueError("--max-rework must be 0 or more")
    recorder = RunRecorder(request, repo_link, branch, issue, allow_write)
    with trace.collect(recorder.run_id) as steps:
        try:
            await _run(recorder, request, repo_link, forced, branch, issue, allow_write, max_rework)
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
        scope=run.scope or "",
        repo=run.repo or "",
        branch=run.branch,
        results={s.stage: s.report for s in run.stages if s.report is not None},
        failed_stage=run.failed_stage,
        blocked_stage=run.blocked_stage,
        rework_rounds=run.rework_rounds,
        error=run.error,
        report=str(folder) if folder else None,
    )


async def _run(
    recorder: RunRecorder,
    request: str,
    repo_link: str,
    forced: Scope | None,
    branch: str | None,
    issue: int | None,
    allow_write: bool,
    max_rework: int | None,
) -> None:
    """The stages themselves. Everything that happens is written into `recorder`."""
    request = check_request(request)
    if issue is not None and issue < 1:
        raise ValueError("Issue number is not valid")
    try:
        repo = parse_repo(repo_link)              # the link becomes owner/repo, or is refused
        if branch is not None:
            check_branch(branch)
    except GitHubError as err:
        raise ValueError(str(err)) from None

    scope = await choose_scope(request, forced)   # 1. which stages does this need?
    names = STAGES[scope]
    check_urls(names)
    if WRITE_STAGES & set(names):
        # Writing is never decided by the LLM alone: the caller must have allowed it.
        if not allow_write:
            raise ValueError(f"Scope '{scope.value}' changes the repository; allow it with --allow-write")
        branch = branch or new_branch_name(recorder.run_id)
    recorder.planned(repo, scope.value, names, branch)

    rule = REWORK.get(scope)
    rounds_allowed = max_rework if max_rework is not None else max_rework_rounds()

    async with open_http() as http:
        cards = await discover(http, names)       # 2. are those agents up?
        trace.record("agents_checked", agents=names)
        previous_stage, previous = None, None
        reports: dict[str, dict] = {}             # each stage's latest report
        findings: dict[str, list[GateFinding]] = {}  # the gates' record of findings across rounds
        changed: list[str] = []                   # files development wrote, over all rounds
        round_number, rework = 0, None
        position = 0
        while position < len(names):              # 3. one stage after another, looping back on rework
            name = names[position]
            stage_input = build_input(
                request, repo, branch, issue, previous_stage, previous,
                gates=recorder.gated(outcome.gate_summary(reports, findings)) if name in GATE_STAGES else None,
                rework=rework if rule and name == rule.back_to else None,
                earlier_findings=[f for f in findings.get(name, []) if f.status == "open"]
                if round_number and rule and name in rule.checks else None,
            )
            recorder.stage_started(
                name,
                received=stage_input.model_dump(mode="json", exclude={"previous_result"}, exclude_none=True),
                received_report_of=previous_stage,
                round_number=round_number,
            )
            ended = await run_stage(http, name, cards[name], stage_input, recorder.run_id)
            dumped = ended.report.model_dump(mode="json") if ended.report is not None else None
            recorder.stage_finished(name, ended.status, dumped, ended.error, ended.steps, round_number=round_number)
            if ended.status != "completed":
                log.error("stage %s %s: %s", name, ended.status, ended.error)
                return
            previous_stage, previous = name, ended.report
            reports[name] = dumped
            if name in gates.REPORT_TYPES:
                findings[name] = gates.track(name, dumped, findings.get(name, []), round_number)
            if isinstance(ended.report, DevelopmentResult):
                changed += [p for p in ended.report.files_created + ended.report.files_modified if p not in changed]

            # 4. After the last check of a round: if the gates fail and rounds are left, go back and fix.
            if rule and name == rule.checks[-1]:
                summary = recorder.gated(outcome.gate_summary(reports, findings))
                if not summary.passed and round_number < rounds_allowed:
                    round_number += 1
                    rework = ReworkRequest(
                        round=round_number,
                        max_rounds=rounds_allowed,
                        findings=gates.prioritized(summary.blocking + summary.open),  # every open finding
                        plan=reports.get("analysis_planning"),
                        changed_files=changed,
                    )
                    log.info("gates failed: rework round %d of %d", round_number, rounds_allowed)
                    trace.record("rework_round", round=round_number, of=rounds_allowed,
                                 blocking=len(summary.blocking), open_not_blocking=len(summary.open))
                    recorder.rework_round(round_number)
                    position = names.index(rule.back_to)
                    continue
            position += 1