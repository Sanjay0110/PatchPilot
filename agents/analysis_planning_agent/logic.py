"""Analysis and planning agent: the work.

  1. read the file list (and the issue, if one was given)
  2. LLM call: which files matter for this request?
  3. read those files
  4. LLM call: write the implementation plan
"""

import json

from common import github, llm
from common.stage import DATA_RULE, MAX_LISTED, parse_input, pick_files, read_files, useful_paths
from schemas.analysis_planning import ImplementationPlan

from .prompts import SYSTEM_PROMPT


async def run(task: str) -> ImplementationPlan:
    stage_input = parse_input(task)
    repo = stage_input.repo
    base = await github.get_default_branch(repo)
    issue = await github.get_issue(repo, stage_input.issue) if stage_input.issue else None
    paths = await github.list_files(repo, base)

    what_to_do = stage_input.request if issue is None else f"{stage_input.request}\n\n{json.dumps(issue)}"
    picked = await pick_files(what_to_do, paths)

    material = {
        "request": stage_input.request,
        "repository": repo,
        "branch": base,
        "issue": issue,
        "all_file_paths": useful_paths(paths)[:MAX_LISTED],
        "files": await read_files(repo, base, picked),
    }
    return await llm.call_llm(f"{SYSTEM_PROMPT}\n\n{DATA_RULE}", json.dumps(material), ImplementationPlan)