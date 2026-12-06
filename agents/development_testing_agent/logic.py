"""Development and testing agent: the work.

  1. read the files the plan names
  2. LLM call: return the full new content of every file to create or change
  3. check every file, then write them to the work branch, one commit per file

In a rework round (StageInput.rework) it fixes review and security findings instead: it reads
the files from the work branch, gets every open finding with the blocking ones first, and
writes the fixes to the same branch.

Tests are not run: this version cannot execute code. The report says so.
"""

import json
import logging

from pydantic import ValidationError

from common import github, llm, trace
from common.stage import DATA_RULE, MAX_LISTED, MAX_PICKED, parse_input, pick_files, read_files, useful_paths
from schemas.analysis_planning import ImplementationPlan
from schemas.common import AgentStatus, ReworkRequest, StageInput
from schemas.development_testing import DevelopmentDraft, DevelopmentResult, FileChange, ImplementationChange

from .prompts import SYSTEM_PROMPT

log = logging.getLogger(__name__)

MAX_CHANGED_FILES = 20

WRITE_RULE = """Return every file you create or change in `files`, each with its complete new content.
Give whole files, never fragments or diffs. Leave out files you did not change.
You cannot delete or rename files. Keep the change as small as the plan allows."""

REWORK_RULE = """This is a rework round. Reviewers checked the change already on the work branch and
found problems, listed in `findings_to_fix` with the most important first. Every finding marked
"blocking": true must be fixed. Fix the others too where you can do so safely. The files you
receive are the current versions on the work branch: keep the earlier changes unless a finding
requires changing them. List every finding you could not fix in `unresolved_items`, with its id."""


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


def rework_findings(rework: ReworkRequest, detail: str) -> list[dict]:
    """The findings for the prompt. `detail`: "all" (every finding with its explanation),
    "blocking" (explanations only for blocking ones), or "blocking_only" (only blocking ones)."""
    fields = {"id", "stage", "severity", "blocking", "title", "file", "line"}
    chosen = [f for f in rework.findings if f.blocking] if detail == "blocking_only" else rework.findings
    return [
        f.model_dump(mode="json", include=fields | ({"description", "recommendation"} if detail == "all" or f.blocking else set()))
        for f in chosen
    ]


async def run(task: str) -> DevelopmentResult:
    stage_input = parse_input(task)
    repo, branch = stage_input.repo, stage_input.branch
    if not branch:
        raise RuntimeError("no work branch was given")
    github.check_branch(branch, writing=True)
    if stage_input.expected_head:  # PatchPilot wrote to this branch before: it must not have moved
        await github.require_head(repo, branch, stage_input.expected_head)
    if stage_input.rework is not None:
        return await rework_round(stage_input, stage_input.rework)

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
    check_changes(changes)  # before the first write, including the branch itself
    await github.create_branch(repo, branch, base)
    return await write_changes(repo, branch, changes, existing, draft)


async def rework_round(stage_input: StageInput, rework: ReworkRequest) -> DevelopmentResult:
    """Fix review and security findings on the work branch. Files are read from the branch, not
    the default branch, so the changes of earlier rounds are kept."""
    repo, branch = stage_input.repo, stage_input.branch
    base = await github.get_default_branch(repo)
    on_branch = set(await github.list_files(repo, branch))
    on_base = set(await github.list_files(repo, base))
    named = rework.changed_files + [f.file for f in rework.findings if f.file]
    to_read = [p for p in dict.fromkeys(named) if p in on_branch][:MAX_PICKED]
    files = await read_files(repo, branch, to_read)

    system = f"{SYSTEM_PROMPT}\n\n{DATA_RULE}\n\n{WRITE_RULE}\n\n{REWORK_RULE}"
    material = {}
    # Every finding goes back, most important first. Only if they do not all fit are the
    # explanations of non-blocking ones, and then the non-blocking ones, left out.
    for detail in ("all", "blocking", "blocking_only"):
        material = {
            "request": stage_input.request,
            "repository": repo,
            "round": f"{rework.round} of {rework.max_rounds}",
            "plan": plan_for_development(rework.plan),
            "findings_to_fix": rework_findings(rework, detail),
            "files": files,
        }
        if llm.prompt_chars(system, json.dumps(material), DevelopmentDraft) <= llm.prompt_limit_chars():
            break
    trace.record("rework_material", round=rework.round, findings=len(rework.findings),
                 blocking=sum(f.blocking for f in rework.findings), detail=detail, files_read=list(files))
    draft = await llm.call_llm(system, json.dumps(material), DevelopmentDraft)

    changes = list({change.path: change for change in draft.files}.values())
    if not changes or len(changes) > MAX_CHANGED_FILES:
        # Not a failure of the run: review and security check the branch again, and the gates decide.
        return DevelopmentResult(
            status=AgentStatus.COMPLETED,
            implementation_summary=draft.implementation_summary,
            branch=branch,
            unresolved_items=draft.unresolved_items
            + [f"Rework round {rework.round}: no file changes were made, or too many to write safely."],
        )
    return await write_changes(repo, branch, changes, on_base, draft)


def check_changes(changes: list[FileChange]) -> None:
    """Check every file before the first write, so a bad path cannot leave half a change behind."""
    for change in changes:
        github.check_file(change.path, change.content)


async def write_changes(
    repo: str, branch: str, changes: list[FileChange], on_base: set[str], draft: DevelopmentDraft
) -> DevelopmentResult:
    """Check every file, then write them, one commit per file. Created or modified is relative
    to the default branch. The report states what the code did, not what the model says it did."""
    check_changes(changes)
    commit = None
    for change in changes:
        message = (change.summary.strip() or f"Update {change.path}")[:200]
        commit = await github.write_file(repo, branch, change.path, change.content, message)
    log.info("wrote %d file(s) to %s", len(changes), branch)
    return DevelopmentResult(
        status=AgentStatus.COMPLETED,
        implementation_summary=draft.implementation_summary,
        branch=branch,
        head_commit=commit,
        files_created=[c.path for c in changes if c.path not in on_base],
        files_modified=[c.path for c in changes if c.path in on_base],
        changes=[
            ImplementationChange(
                path=c.path,
                change_type="modified" if c.path in on_base else "created",
                summary=c.summary,
            )
            for c in changes
        ],
        known_issues=draft.known_issues,
        environment_limitations=["Tests and static checks were not run: this version cannot execute code."],
        unresolved_items=draft.unresolved_items,
    )