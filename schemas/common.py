"""The contract between agents and orchestrator: the shapes of the data they exchange."""

from enum import StrEnum

from pydantic import BaseModel, Field


MAX_AGENT_INPUT_CHARS = 200_000

# Names of the artifacts an agent attaches to its task: its report, and the steps it took.
RESULT_ARTIFACT = "result"
TRACE_ARTIFACT = "trace"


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


class BlockingFinding(BaseModel):
    """A finding that blocks the pull request, and where it came from."""
    stage: str
    severity: Severity
    title: str
    file: str | None = None
    line: int | None = None


class GateSummary(BaseModel):
    """The gates, decided in code from the review and security reports (common/gates.py)."""
    passed: bool
    checks: list[CheckResult] = Field(default_factory=list)
    blocking: list[BlockingFinding] = Field(default_factory=list)


class StageInput(BaseModel):
    """What the orchestrator sends to every agent."""
    request: str
    repo: str                             # owner/repo
    branch: str | None = None             # the work branch: written by development, read by the others
    issue: int | None = None              # an issue number, when the request is about one
    previous_stage: str | None = None
    previous_result: dict | None = None   # the report of the stage just before this one
    gates: GateSummary | None = None      # for the release stage: the gates over all earlier reports
