
from pydantic import BaseModel, Field
from schemas.common import AgentStatus, FileReference


class Requirement(BaseModel):
    description: str
    acceptance_criteria: list[str] = Field(default_factory=list)


class ImplementationApproach(BaseModel):
    name: str
    description: str
    advantages: list[str] = Field(default_factory=list)
    disadvantages: list[str] = Field(default_factory=list)


class PlanStep(BaseModel):
    step: int
    description: str
    files: list[str] = Field(default_factory=list)


class ImplementationPlan(BaseModel):
    status: AgentStatus
    task_summary: str
    repository_summary: str
    requirements: list[Requirement] = Field(default_factory=list)
    relevant_files: list[FileReference] = Field(default_factory=list)
    implementation_approaches: list[ImplementationApproach] = Field(
        default_factory=list
    )
    selected_approach: str
    implementation_plan: list[PlanStep] = Field(default_factory=list)
    testing_requirements: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
