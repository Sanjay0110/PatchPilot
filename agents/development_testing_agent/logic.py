"""Development and testing agent: the work.

  1. read the files the plan names
  2. LLM call: edits for every file to change (or the full content of a new file)
  3. apply the edits in code, check every file, then create the work branch and write them,
     one commit per file

Only the files the plan names may be changed, and never a protected file (common/github.py).
The model gets that list. An answer that changes any other file is sent back once with the
refused paths; if it still does, nothing is written.

In a rework round (StageInput.rework) it fixes review and security findings instead: it reads
the files from the work branch, gets every open finding with the blocking ones first, and
writes the fixes to the same branch. It may change the plan's files and the files changed in
earlier rounds; a finding that needs any other file is reported as unresolved.

The work branch is created here, and only if it does not exist yet (PatchPilot writes only to
a branch it created). A resumed run whose earlier try already created it carries on with it,
once the branch is confirmed to be exactly where PatchPilot left it (expected_head).

Tests are not run: this version cannot execute code. The report says so.
"""

import logging
from collections.abc import Awaitable, Callable

from pydantic import ValidationError

from common import github, llm, trace
from common.stage import (
    DATA_RULE,
    MAX_PICKED,
    folder_overview,
    issue_task,
    nearby_overview,
    parse_input,
    pick_files,
    read_files,
    read_issue,
    useful_paths,
)
from schemas.analysis_planning import ImplementationPlan
from schemas.common import AgentStatus, ReworkRequest, StageInput
from schemas.development_testing import DevelopmentDraft, DevelopmentResult, FileChange, ImplementationChange

from .prompts import SYSTEM_PROMPT

log = logging.getLogger(__name__)

MAX_CHANGED_FILES = 20

WRITE_RULE = """Return every file you create or change in `files`, one entry per file:
- An existing file: give `edits`. Each edit has `find`, an exact excerpt of the file's current
  content (whole lines, copied character for character, with enough lines to appear only once),
  and `replace`, the new text for it. Edits apply in order, each to the result of the one before.
- A new file, or a rewrite of most of a file: give its complete `content` instead of edits.
Never both for one file. Leave out files you do not change.
Change only files listed in `files_you_may_change`: a change to any other file is refused.
You cannot delete or rename files. Keep the change as small as the plan allows.
When `issue` is given, the change is for that issue only."""

RETRY_RULE = """Your last answer could not be used as it was: `problems_in_your_last_answer` says
why, for each file (a file you may not change, or an edit whose `find` text was not found exactly
once). Answer again in full. Change only files in `files_you_may_change`, and copy every `find`
exactly from the file's current content. If the task cannot be done without a refused file, leave
that file out and say in `unresolved_items` what a person must change in it."""

REWORK_RULE = """This is a rework round. Reviewers checked the change already on the work branch and
found problems, listed in `findings_to_fix` with the most important first. Every finding marked
"blocking": true must be fixed. Fix the others too where you can do so safely. The files you
receive are the current versions on the work branch: keep the earlier changes unless a finding
requires changing them. List every finding you could not fix in `unresolved_items`, with its id.
If a finding can only be fixed in a file that is not in `files_you_may_change`, do not change
that file: list the finding in `unresolved_items` with its id and "needs a file outside the plan"."""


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


def plan_paths(plan: dict | None) -> list[str]:
    """Every path the plan names, existing or to be created, in the plan's order."""
    try:
        parsed = ImplementationPlan.model_validate(plan)
    except ValidationError:
        return []
    named = [f.path for f in parsed.relevant_files] + [p for step in parsed.implementation_plan for p in step.files]
    cleaned = (p.strip().removeprefix("./").lstrip("/") for p in named)
    return [p for p in dict.fromkeys(cleaned) if p]


def files_named_in_plan(previous_result: dict | None, existing: set[str]) -> list[str]:
    """The existing files the plan points at. The plan came from another agent, so check it."""
    return [p for p in plan_paths(previous_result) if p in existing][:MAX_PICKED]


def may_change(paths: list[str]) -> list[str]:
    """Of these paths, the ones an agent may write: valid and not protected."""
    return [p for p in dict.fromkeys(paths) if github.write_refusal(p) is None]


def refused_paths(changes: list[FileChange], allowed: list[str]) -> dict[str, str]:
    """Each changed path that may not be written, with the reason."""
    refused = {}
    for change in changes:
        reason = github.write_refusal(change.path)
        if reason is None and change.path not in allowed:
            reason = "not in files_you_may_change: the plan does not name it"
        if reason:
            refused[change.path] = reason
    return refused


def refused_items(refused: dict[str, str]) -> list[str]:
    return [f"{path}: {reason}" for path, reason in refused.items()]


MIXED_FORMS = ("one file was given both as complete content and as edits; give each file once, "
               "either as its complete `content` or as `edits`")


def unique_changes(draft: DevelopmentDraft) -> tuple[list[FileChange], dict[str, str]]:
    """One entry per path. Several entries for one file: their edits are kept in order, and
    complete content given after content replaces it. A file given both as content and as edits
    is a problem for the model to fix (applying the edits to either would lose one of them).
    Returns the changes and, per file, such a problem."""
    merged: dict[str, FileChange] = {}
    problems: dict[str, str] = {}
    for change in draft.files:
        earlier = merged.get(change.path)
        if earlier is not None and bool(earlier.edits) != bool(change.edits):
            problems[change.path] = MIXED_FORMS
        elif earlier is not None and change.edits:
            change = earlier.model_copy(update={"edits": earlier.edits + change.edits})
        merged[change.path] = change
    return [c for c in merged.values() if c.path not in problems], problems


ReadFn = Callable[[str], Awaitable[str | None]]


def apply_edit(text: str, find: str, replace: str) -> tuple[str | None, int]:
    """Apply one edit. Returns the new text, or None and how often `find` was found (0 or more
    than 1). Exact text first; when it is not found, lines that differ only in trailing spaces or
    line endings still match, because models often get those wrong."""
    if find:
        count = text.count(find)
        if count == 1:
            return text.replace(find, replace, 1), 1
        if count > 1:
            return None, count
    want = [line.rstrip() for line in find.strip("\r\n").splitlines()]
    if not want or not any(want):
        return None, 0
    lines = text.split("\n")
    plain = [line.rstrip() for line in lines]
    starts = [i for i in range(len(lines) - len(want) + 1) if plain[i:i + len(want)] == want]
    if len(starts) != 1:
        return None, len(starts)
    start = starts[0]
    replacement = replace.strip("\r\n")
    middle = replacement.split("\n") if replacement else []   # an empty replacement deletes the lines
    return "\n".join(lines[:start] + middle + lines[start + len(want):]), 1


async def resolve_changes(
    changes: list[FileChange], current: dict[str, str], read: ReadFn
) -> tuple[list[FileChange], dict[str, str]]:
    """Turn edits into each file's complete new content. `current` holds the files the model was
    given; any other file it edits is read with `read`. Returns the changes, each with complete
    content, and per file the reason its edits could not be applied."""
    resolved: list[FileChange] = []
    problems: dict[str, str] = {}
    for change in changes:
        if not change.edits:
            resolved.append(change)
            continue
        text = current.get(change.path)
        if text is None:
            text = await read(change.path)
        if text is None:
            problems[change.path] = "edits were given, but the file does not exist: give its complete `content`"
            continue
        for number, item in enumerate(change.edits, 1):
            updated, found = apply_edit(text, item.find, item.replace)
            if updated is None:
                problems[change.path] = (f"edit {number}: its `find` text was found {found} times in the current file; "
                                         "it must be found exactly once")
                break
            text = updated
        else:
            resolved.append(FileChange(path=change.path, content=text, summary=change.summary))
    return resolved, problems


async def draft_within(
    system: str, material: dict, allowed: list[str], read: ReadFn
) -> tuple[DevelopmentDraft, list[FileChange], dict[str, str]]:
    """The model's changes, kept to the allowed files and turned into complete files. An answer
    that goes outside the allowed files, or whose edits do not apply, is sent back once with the
    reasons. Returns the draft, the changes (complete content), and per file what is still wrong
    (empty when the answer can be written)."""
    current = material.get("files") or {}

    async def check(draft: DevelopmentDraft) -> tuple[list[FileChange], dict[str, str]]:
        changes, mixed = unique_changes(draft)
        refused = refused_paths(changes, allowed)
        resolved, problems = await resolve_changes([c for c in changes if c.path not in refused], current, read)
        return resolved, {**mixed, **refused, **problems}

    draft = await llm.call_llm(system, llm.render(material), DevelopmentDraft)
    changes, problems = await check(draft)
    if not problems:
        return draft, changes, problems
    trace.record("answer_refused", answer=1, problems=problems)
    retry_system = f"{system}\n\n{RETRY_RULE}"
    again = {**material, "problems_in_your_last_answer": problems}
    if llm.prompt_chars(retry_system, llm.render(again), DevelopmentDraft) > llm.prompt_limit_chars():
        trace.record("answer_refused_not_asked_again", reason="asking again does not fit in the prompt limit")
        return draft, changes, problems
    draft = await llm.call_llm(retry_system, llm.render(again), DevelopmentDraft)
    changes, problems = await check(draft)
    if problems:
        trace.record("answer_refused", answer=2, problems=problems)
    return draft, changes, problems


def reader(repo: str, ref: str) -> ReadFn:
    """Reads a file the model edits but was not given; None when it does not exist."""
    async def read(path: str) -> str | None:
        try:
            return await github.read_file(repo, path, ref)
        except github.GitHubError:
            return None
    return read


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
    issue = await read_issue(stage_input)
    paths = await github.list_files(repo, base)
    existing = set(paths)
    to_read = files_named_in_plan(stage_input.previous_result, existing)
    if not to_read:  # no usable plan: let the LLM choose from the file list
        to_read = await pick_files(issue_task(stage_input.request, issue), paths, "development")
    named = plan_paths(stage_input.previous_result) or to_read
    allowed = may_change(named)
    if not allowed:  # nothing could be written: say so before spending a model call
        return DevelopmentResult(
            status=AgentStatus.FAILED,
            implementation_summary="Nothing was written: the plan names no file PatchPilot may change.",
            unresolved_items=refused_items({p: github.write_refusal(p) or "" for p in named})
            or ["The plan names no files to change."],
        )

    material = {
        "request": stage_input.request,
        "repository": repo,
        "issue": issue,
        "plan": plan_for_development(stage_input.previous_result),
        "files_you_may_change": allowed,
        "repository_folders": folder_overview(useful_paths(paths)),
        "nearby_files": nearby_overview(useful_paths(paths), allowed + to_read),
        "files": await read_files(repo, base, to_read),
    }
    system = f"{SYSTEM_PROMPT}\n\n{DATA_RULE}\n\n{WRITE_RULE}"
    draft, changes, refused = await draft_within(system, material, allowed, reader(repo, base))
    if refused:
        return DevelopmentResult(
            status=AgentStatus.FAILED,
            implementation_summary="Nothing was written: the model changed files it may not change, or gave "
            "edits that could not be applied, also when asked again.",
            unresolved_items=refused_items(refused) + draft.unresolved_items,
        )
    if not changes or len(changes) > MAX_CHANGED_FILES:
        return DevelopmentResult(
            status=AgentStatus.FAILED,
            implementation_summary=draft.implementation_summary,
            unresolved_items=["The model returned no file changes, or too many to write safely."],
        )
    check_changes(changes)  # before the first write, including the branch itself
    if stage_input.expected_head is None:
        await github.create_branch(repo, branch, base)  # refused if the branch already exists
    # Otherwise an earlier try of this run created the branch, and its head was checked above.
    return await write_changes(repo, branch, changes, existing, draft)


async def rework_round(stage_input: StageInput, rework: ReworkRequest) -> DevelopmentResult:
    """Fix review and security findings on the work branch. Files are read from the branch, not
    the default branch, so the changes of earlier rounds are kept."""
    repo, branch = stage_input.repo, stage_input.branch
    base = await github.get_default_branch(repo)
    issue = await read_issue(stage_input)
    on_branch = set(await github.list_files(repo, branch))
    on_base = set(await github.list_files(repo, base))
    named = rework.changed_files + [f.file for f in rework.findings if f.file]
    to_read = [p for p in dict.fromkeys(named) if p in on_branch][:MAX_PICKED]
    files = await read_files(repo, branch, to_read)
    allowed = may_change(plan_paths(rework.plan) + rework.changed_files)

    system = f"{SYSTEM_PROMPT}\n\n{DATA_RULE}\n\n{WRITE_RULE}\n\n{REWORK_RULE}"
    material = {}
    # Every finding goes back, most important first. Only if they do not all fit are the
    # explanations of non-blocking ones, and then the non-blocking ones, left out.
    for detail in ("all", "blocking", "blocking_only"):
        material = {
            "request": stage_input.request,
            "repository": repo,
            "issue": issue,
            "round": f"{rework.round} of {rework.max_rounds}",
            "plan": plan_for_development(rework.plan),
            "findings_to_fix": rework_findings(rework, detail),
            "files_you_may_change": allowed,
            "files": files,
        }
        if llm.prompt_chars(system, llm.render(material), DevelopmentDraft) <= llm.prompt_limit_chars():
            break
    trace.record("rework_material", round=rework.round, findings=len(rework.findings),
                 blocking=sum(f.blocking for f in rework.findings), detail=detail, files_read=list(files))
    draft, changes, refused = await draft_within(system, material, allowed, reader(repo, branch))

    # In a rework round, nothing written is not a failure of the run: review and security check
    # the branch again, and the gates decide. What was refused is listed for a person.
    if refused:
        return DevelopmentResult(
            status=AgentStatus.COMPLETED,
            implementation_summary=draft.implementation_summary,
            branch=branch,
            unresolved_items=draft.unresolved_items
            + [f"Rework round {rework.round}: nothing was written, the model changed files it may not change "
               "or gave edits that could not be applied."]
            + refused_items(refused),
        )
    if not changes or len(changes) > MAX_CHANGED_FILES:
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
        # The summary comes from the model: a "Fixes #7" in it would close the issue on merge.
        message = github.no_closing_keywords(change.summary.strip() or f"Update {change.path}")[:200]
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
