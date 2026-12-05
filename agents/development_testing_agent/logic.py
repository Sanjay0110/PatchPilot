"""Development and testing agent: the work.

  1. read the files the plan names
  2. LLM call: return the full new content of every file to create or change
  3. check every file, then write them to the work branch, one commit per file

Tests are not run: this version cannot execute code. The report says so.
"""

import json
import logging

from pydantic import ValidationError

from common import github, llm
from common.stage import DATA_RULE, MAX_LISTED, MAX_PICKED, parse_input, pick_files, read_files, useful_paths
from schemas.analysis_planning import ImplementationPlan
from schemas.common import AgentStatus
from schemas.development_testing import DevelopmentDraft, DevelopmentResult, ImplementationChange

from .prompts import SYSTEM_PROMPT

log = logging.getLogger(__name__)

MAX_CHANGED_FILES = 20

WRITE_RULE = """Return every file you create or change in `files`, each with its complete new content.
Give whole files, never fragments or diffs. Leave out files you did not change.
You cannot delete or rename files. Keep the change as small as the plan allows."""


def plan_for_development(previous_result: dict | None) -> dict | None:
    """The parts of the plan that development needs. Alternatives, risks and the repository
    summary stay in the plan's own report; leaving them out keeps the prompt small."""
    try:
        plan = ImplementationPlan.model_validate(previous_result)
    except ValidationError:
        return previous_result  # not a plan we know: pass it on as it came
    return plan.model_dump(
        mode="json",
        include={"task_summary", "selected_approach", "requirements", "relevant_files",
                 "implementation_plan", "testing_requirements"},
    )


def files_named_in_plan(previous_result: dict | None, existing: set[str]) -> list[str]:
    """The existing files the plan points at. The plan came from another agent, so check it."""
    try:
        plan = ImplementationPlan.model_validate(previous_result)
    except ValidationError:
        return []
    named = [f.path for f in plan.relevant_files] + [p for step in plan.implementation_plan for p in step.files]
    return [p for p in dict.fromkeys(named) if p in existing][:MAX_PICKED]


async def run(task: str) -> DevelopmentResult:
    stage_input = parse_input(task)
    repo, branch = stage_input.repo, stage_input.branch
    if not branch:
        raise RuntimeError("no work branch was given")
    github.check_branch(branch, writing=True)

    base = await github.get_default_branch(repo)
    paths = await github.list_files(repo, base)
    existing = set(paths)
    to_read = files_named_in_plan(stage_input.previous_result, existing)
    if not to_read:  # no usable plan: let the LLM choose from the file list
        to_read = await pick_files(stage_input.request, paths)

    material = {
        "request": stage_input.request,
        "repository": repo,
        "plan": plan_for_development(stage_input.previous_result),
        "all_file_paths": useful_paths(paths)[:MAX_LISTED],
        "files": await read_files(repo, base, to_read),
    }
    draft = await llm.call_llm(
        f"{SYSTEM_PROMPT}\n\n{DATA_RULE}\n\n{WRITE_RULE}", json.dumps(material), DevelopmentDraft
    )

    changes = list({change.path: change for change in draft.files}.values())  # one entry per path
    if not changes or len(changes) > MAX_CHANGED_FILES:
        return DevelopmentResult(
            status=AgentStatus.FAILED,
            implementation_summary=draft.implementation_summary,
            unresolved_items=["The model returned no file changes, or too many to write safely."],
        )
    # Check every file before the first write, so a bad path cannot leave half a change behind.
    for change in changes:
        github.check_file(change.path, change.content)

    await github.create_branch(repo, branch, base)
    commit = None
    for change in changes:
        message = (change.summary.strip() or f"Update {change.path}")[:200]
        commit = await github.write_file(repo, branch, change.path, change.content, message)
    log.info("wrote %d file(s) to %s", len(changes), branch)

    # The report states what the code did, not what the model says it did.
    return DevelopmentResult(
        status=AgentStatus.COMPLETED,
        implementation_summary=draft.implementation_summary,
        branch=branch,
        head_commit=commit,
        files_created=[c.path for c in changes if c.path not in existing],
        files_modified=[c.path for c in changes if c.path in existing],
        changes=[
            ImplementationChange(
                path=c.path,
                change_type="modified" if c.path in existing else "created",
                summary=c.summary,
            )
            for c in changes
        ],
        known_issues=draft.known_issues,
        environment_limitations=["Tests and static checks were not run: this version cannot execute code."],
        unresolved_items=draft.unresolved_items,
    )