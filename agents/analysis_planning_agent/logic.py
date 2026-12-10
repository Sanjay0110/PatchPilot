"""Analysis and planning agent: the work.

  1. read the file list (and the issue, if one was given: all of it)
  2. LLM call: which files matter for this request? (the only call that sees the whole list)
  3. read those files, and list the other files in their folders
  4. LLM call: write the implementation plan

The plan must name every file to create or change: the development stage may change only
those, and never a protected file (common/github.py).
"""

from common import github, llm
from common.stage import (
    DATA_RULE, folder_overview, issue_task, nearby_overview, parse_input, pick_files, read_files, read_issue,
    useful_paths,
)
from schemas.analysis_planning import ImplementationPlan

from .prompts import SYSTEM_PROMPT


def scope_rule() -> str:
    return f"""Name every file to create or change in `relevant_files` or in a step's `files`, with its
full repository path: the development stage may change only the files the plan names.
PatchPilot may never change files matching these patterns: {", ".join(github.protected_patterns())}.
Do not plan changes to them. If the task cannot be done without one, plan the rest and say in
`open_questions` which file a person must change, and why.
When `issue` is given, the run is about that issue only: plan what the issue asks for, nothing else."""


async def run(task: str) -> ImplementationPlan:
    stage_input = parse_input(task)
    repo = stage_input.repo
    base = await github.get_default_branch(repo)
    issue = await read_issue(stage_input, whole=True)
    paths = await github.list_files(repo, base)
    picked = await pick_files(issue_task(stage_input.request, issue), paths, "planning")

    # Only the chosen files and what sits next to them: the whole file list was already used to
    # choose, and sending it again would fill a small model's prompt on a large repository.
    material = {
        "request": stage_input.request,
        "repository": repo,
        "branch": base,
        "issue": issue,
        "repository_folders": folder_overview(useful_paths(paths)),
        "nearby_files": nearby_overview(useful_paths(paths), picked),
        "files": await read_files(repo, base, picked),
    }
    system = f"{SYSTEM_PROMPT}\n\n{DATA_RULE}\n\n{scope_rule()}"
    return await llm.call_llm(system, llm.render(material), ImplementationPlan)
