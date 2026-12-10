
from pydantic import BaseModel, Field, model_validator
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

class TextEdit(BaseModel):
    find: str      # an exact excerpt of the current file (whole lines), found exactly once in it
    replace: str   # the new text for that excerpt


class FileChange(BaseModel):
    """One file to write. An existing file is usually changed with `edits`, which costs far fewer
    reply tokens than rewriting it; a new file, or a rewrite of most of a file, gives `content`.
    The agent's code turns edits into the file's complete new content before anything is written."""
    path: str
    content: str | None = None                             # the complete new content of the file
    edits: list[TextEdit] = Field(default_factory=list)    # or: changes to the current content
    summary: str   # one line: what changed and why

    @model_validator(mode="after")
    def _one_way(self) -> "FileChange":
        if (self.content is None) == (not self.edits):
            raise ValueError("give either the file's complete `content` or its `edits`, not both or neither")
        return self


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
