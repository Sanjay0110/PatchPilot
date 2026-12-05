"""The contract between agents and orchestrator: the shapes of the data they exchange."""

from enum import StrEnum

from pydantic import BaseModel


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


class StageInput(BaseModel):
    """What the orchestrator sends to every agent."""
    request: str
    repo: str                             # owner/repo
    branch: str | None = None             # the work branch: written by development, read by the others
    issue: int | None = None              # an issue number, when the request is about one
    previous_stage: str | None = None
    previous_result: dict | None = None   # the report of the stage just before this one
