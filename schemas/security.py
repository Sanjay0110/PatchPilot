
from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema
from schemas.common import (
    AgentStatus,
    EarlierFindingStatus,
    Finding,
    ValidationStatus,
)


class SecurityFinding(Finding):
    attack_scenario: str | None = None
    validation_status: ValidationStatus = ValidationStatus.UNVERIFIED


class SecurityAssessment(BaseModel):
    status: AgentStatus
    assessment_scope: str
    summary: str
    overall_risk: str
    findings: list[SecurityFinding] = Field(default_factory=list)  # in a re-check: new problems only
    earlier_findings_status: list[EarlierFindingStatus] = Field(default_factory=list)  # in a re-check only
    dependency_assessment: list[str] = Field(default_factory=list)
    secret_assessment: list[str] = Field(default_factory=list)
    configuration_assessment: list[str] = Field(default_factory=list)
    # Kept so earlier reports still load; not asked of the model, which runs no tools.
    tools_used: SkipJsonSchema[list[str]] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    recommended_actions: list[str] = Field(default_factory=list)
