
from enum import StrEnum
from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema
from schemas.common import AgentStatus, EarlierFindingStatus, Finding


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
    findings: list[Finding] = Field(default_factory=list)   # in a re-check: new problems only
    earlier_findings_status: list[EarlierFindingStatus] = Field(default_factory=list)  # in a re-check only
    observations: list[str] = Field(default_factory=list)
    coverage_gaps: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    # Filled by code, not the model: the files the review read (security reads the same ones).
    files_reviewed: SkipJsonSchema[list[str]] = Field(default_factory=list)
