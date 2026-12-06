"""Analysis and planning agent: the work.

  1. read the file list (and the issue, if one was given: all of it)
  2. LLM call: which files matter for this request?
  3. read those files
  4. LLM call: write the implementation plan

The plan must name every file to create or change: the development stage may change only
those, and never a protected file (common/github.py).
"""

import json

from common import github, llm
from common.stage import DATA_RULE, MAX_LISTED, issue_task, parse_input, pick_files, read_files, read_issue, useful_paths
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
    picked = await pick_files(issue_task(stage_input.request, issue), paths)

    material = {
        "request": stage_input.request,
        "repository": repo,
        "branch": base,
        "issue": issue,
        "all_file_paths": useful_paths(paths)[:MAX_LISTED],
        "files": await read_files(repo, base, picked),
    }
    system = f"{SYSTEM_PROMPT}\n\n{DATA_RULE}\n\n{scope_rule()}"
    return await llm.call_llm(system, json.dumps(material), ImplementationPlan)
