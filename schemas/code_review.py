
from enum import StrEnum
from pydantic import BaseModel, Field
from schemas.common import AgentStatus, Finding


class ReviewDecision(StrEnum):
    APPROVED = "APPROVED"
    APPROVED_WITH_COMMENTS = "APPROVED_WITH_COMMENTS"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    BLOCKED = "BLOCKED"


class CodeReviewReport(BaseModel):
    status: AgentStatus
    review_scope: str
    summary: str
    decision: ReviewDecision
    findings: list[Finding] = Field(default_factory=list)
    observations: list[str] = Field(default_factory=list)
    coverage_gaps: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
