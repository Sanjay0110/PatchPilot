"""The run report: what one orchestrator run did, stage by stage.

Written to runs/<started>-<run id>/ as report.json (this model) and report.md (the same,
for reading). See orchestrator/report.py.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

StageStatus = Literal["completed", "failed", "blocked", "not_run"]
RunStatus = Literal["running", "completed", "failed", "error"]


class StageRecord(BaseModel):
    """One stage of the run."""
    stage: str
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


class RunReport(BaseModel):
    run_id: str
    # completed: every stage completed. failed: a stage failed or was blocked.
    # error: the run could not start or stopped unexpectedly (see `error`).
    status: RunStatus = "running"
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
    failed_stage: str | None = None
    error: str | None = None
    orchestrator_steps: list[dict] = Field(default_factory=list)  # scope choice, agent checks
