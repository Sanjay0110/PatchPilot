"""The run report: what one orchestrator run did, stage by stage.

Written to runs/<started>-<run id>/ as report.json (this model) and report.md (the same,
for reading). See orchestrator/report.py.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from schemas.common import GateFinding, GateSummary

StageStatus = Literal["completed", "failed", "blocked", "not_run"]
RunStatus = Literal["running", "completed", "failed", "error"]
# What a completed run means (orchestrator/outcome.py):
#   ready            nothing left to do: e.g. the pull request is open and every gate passed
#   needs_attention  finished, but `pending` lists findings or open items for a person
#   blocked          a gate or an agent stopped the run on purpose (no pull request)
#   no_changes       the work branch has no changes, so there was nothing to release
Outcome = Literal["ready", "needs_attention", "blocked", "no_changes"]


class StageRecord(BaseModel):
    """One stage of the run."""
    stage: str
    round: int = 0                      # 0: the first pass; 1, 2, ...: rework rounds
    attempt: int = 1                    # which try of the run ran it (--resume adds tries)
    status: StageStatus = "not_run"
    started_at: datetime | None = None
    finished_at: datetime | None = None
    seconds: float | None = None
    # What the stage received. The earlier report it was given is not copied here:
    # `received_report_of` names the stage whose `report` (above it) was passed on.
    received: dict | None = None
    received_report_of: str | None = None
    report: dict | None = None          # the agent's report, when it sent one
    error: str | None = None
    steps: list[dict] = Field(default_factory=list)  # what the agent recorded while working


class Attempt(BaseModel):
    """One try of a run: the first start, or a --resume."""
    number: int
    started_at: datetime
    finished_at: datetime | None = None
    restarted_at: str | None = None     # where a resume picked up, e.g. "security (rework round 1)"
    status: RunStatus = "running"
    outcome: Outcome | None = None
    error: str | None = None


class RunReport(BaseModel):
    run_id: str
    # completed: the pipeline ran to its end, or a stage stopped it on purpose (blocked; see
    # `outcome`). failed: a stage failed. error: the run could not start or stopped unexpectedly.
    status: RunStatus = "running"
    outcome: Outcome | None = None      # set when status is completed
    pending: list[str] = Field(default_factory=list)  # what a person still has to look at or do
    started_at: datetime
    finished_at: datetime | None = None
    seconds: float | None = None

    request: str
    repo_link: str
    repo: str | None = None             # owner/repo, once the link was checked
    scope: str | None = None
    branch: str | None = None           # the work branch, when the run had one
    issue: int | None = None
    allow_write: bool = False

    stages: list[StageRecord] = Field(default_factory=list)
    gates: GateSummary | None = None    # the gates over the review and security findings, when there were any
    findings: dict[str, list[GateFinding]] = Field(default_factory=dict)  # the gates' record per stage, for --resume
    rework_rounds: int = 0              # rework rounds used (see orchestrator/scope.py REWORK)
    attempt: int = 1                    # the current try; earlier ones are in `attempts`
    attempts: list[Attempt] = Field(default_factory=list)
    failed_stage: str | None = None
    blocked_stage: str | None = None
    error: str | None = None
    orchestrator_steps: list[dict] = Field(default_factory=list)  # scope choice, agent checks
