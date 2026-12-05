
from enum import StrEnum
from pydantic import BaseModel, Field
from schemas.common import AgentStatus


class ReleaseReadiness(StrEnum):
    READY = "READY"
    READY_WITH_WARNINGS = "READY_WITH_WARNINGS"
    NOT_READY = "NOT_READY"
    BLOCKED = "BLOCKED"


class CheckResult(BaseModel):
    name: str
    status: str
    details: str | None = None


class PullRequest(BaseModel):
    created: bool = False
    number: int | None = None
    url: str | None = None
    title: str | None = None

class ReleaseDraft(BaseModel):
    """What the release agent's LLM call returns: the words for the pull request."""
    pr_title: str
    pr_description: str
    integration_summary: str

class IntegrationReleaseReport(BaseModel):
    status: AgentStatus
    integration_summary: str
    repository: str
    source_branch: str | None = None
    target_branch: str | None = None
    changeset_valid: bool
    review_gate: CheckResult
    security_gate: CheckResult
    git_operations: list[str] = Field(default_factory=list)
    pull_request: PullRequest = Field(default_factory=PullRequest)
    ci_checks: list[CheckResult] = Field(default_factory=list)
    readiness: ReleaseReadiness
    readiness_reasons: list[str] = Field(default_factory=list)
    pending_actions: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
