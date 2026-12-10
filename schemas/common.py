"""The contract between agents and orchestrator: the shapes of the data they exchange."""

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


MAX_AGENT_INPUT_CHARS = 200_000

# Names of the artifacts an agent attaches to its task: its report, and the steps it took.
RESULT_ARTIFACT = "result"
TRACE_ARTIFACT = "trace"
# An agent card extension naming the model the agent runs with (provider:model, never a key),
# so the orchestrator can tell when agents still use an older .env.
MODEL_EXTENSION = "urn:patchpilot:model"
# An agent card extension saying the agent is not set up yet, and why (no secrets in it).
SETUP_EXTENSION = "urn:patchpilot:not-set-up"
SETUP_HINT = "run python3 configure.py (or fill in .env by hand), then docker compose up -d"


class AgentStatus(StrEnum):
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"

class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"

class ValidationStatus(StrEnum):
    CONFIRMED = "confirmed"
    POTENTIAL = "potential"
    UNVERIFIED = "unverified"


class Finding(BaseModel):
    id: str
    severity: Severity
    category: str
    title: str
    description: str
    file: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    evidence: str | None = None
    impact: str | None = None
    recommendation: str | None = None


class FileReference(BaseModel):
    path: str
    start_line: int | None = None
    end_line: int | None = None
    reason: str | None = None


class CheckResult(BaseModel):
    """One check, such as a gate: passed, warning, failed or not_available."""
    name: str
    status: str
    details: str | None = None


class GateFinding(BaseModel):
    """One finding as the gates track it across rework rounds (common/gates.py).

    `id` is unique within the run, e.g. "R0-security-F1" (round, stage, the model's id).
    `blocking` is fixed when the finding first appears: in the first round any critical or high
    finding blocks; in a rework round only a new critical one does.
    """
    id: str
    stage: str
    severity: Severity
    title: str
    file: str | None = None
    line: int | None = None
    description: str | None = None
    recommendation: str | None = None
    blocking: bool = False
    status: Literal["open", "resolved"] = "open"


class GateSummary(BaseModel):
    """The gates, decided in code from the review and security reports (common/gates.py)."""
    passed: bool
    checks: list[CheckResult] = Field(default_factory=list)
    blocking: list[GateFinding] = Field(default_factory=list)   # open and blocking: no pull request
    open: list[GateFinding] = Field(default_factory=list)       # open, not blocking: listed on the pull request
    resolved: list[GateFinding] = Field(default_factory=list)   # fixed in a rework round


class EarlierFindingStatus(BaseModel):
    """A re-check's verdict on one finding from the round before."""
    id: str
    status: Literal["resolved", "still_open"]
    note: str | None = None


class ReworkRequest(BaseModel):
    """What development receives in a rework round: what to fix, and where it worked before."""
    round: int
    max_rounds: int
    findings: list[GateFinding]            # every open finding, most severe first; blocking ones must be fixed
    plan: dict | None = None               # the plan from the first round
    changed_files: list[str] = Field(default_factory=list)  # files development wrote in earlier rounds


class StageInput(BaseModel):
    """What the orchestrator sends to every agent."""
    request: str
    repo: str                             # owner/repo
    branch: str | None = None             # the work branch: written by development, read by the others
    issue: int | None = None              # an issue number, when the request is about one
    previous_stage: str | None = None
    previous_result: dict | None = None   # the report of the stage just before this one
    gates: GateSummary | None = None      # for the release stage: the gates over all earlier reports
    rework: ReworkRequest | None = None   # for development in a rework round
    earlier_findings: list[GateFinding] | None = None  # for review and security in a rework round: their open findings
    # For the stages that write: the commit PatchPilot last wrote to the work branch. If the
    # branch has moved since (someone else pushed), the stage refuses to write.
    expected_head: str | None = None
    # What the change is meant to do, from the plan (goal, requirements with acceptance criteria,
    # approach, files): given to every stage after planning, so each checks the work against it.
    brief: dict | None = None
