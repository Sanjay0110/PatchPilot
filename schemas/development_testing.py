
from pydantic import BaseModel, Field
from schemas.common import AgentStatus


class TestResult(BaseModel):
    name: str
    command: str | None = None
    status: str
    summary: str | None = None


class ImplementationChange(BaseModel):
    path: str
    change_type: str
    summary: str

class FileChange(BaseModel):
    path: str
    content: str   # the complete new content of the file
    summary: str   # one line: what changed and why


class DevelopmentDraft(BaseModel):
    """What the development agent's LLM call returns. The agent's code then writes the files."""
    implementation_summary: str
    files: list[FileChange] = Field(default_factory=list)
    known_issues: list[str] = Field(default_factory=list)
    unresolved_items: list[str] = Field(default_factory=list)


class DevelopmentResult(BaseModel):
    status: AgentStatus
    implementation_summary: str
    files_created: list[str] = Field(default_factory=list)
    files_modified: list[str] = Field(default_factory=list)
    changes: list[ImplementationChange] = Field(default_factory=list)
    tests_created: list[str] = Field(default_factory=list)
    tests_executed: list[TestResult] = Field(default_factory=list)
    static_checks: list[TestResult] = Field(default_factory=list)
    known_issues: list[str] = Field(default_factory=list)
    environment_limitations: list[str] = Field(default_factory=list)
    unresolved_items: list[str] = Field(default_factory=list)
    branch: str | None = None
    head_commit: str | None = None
