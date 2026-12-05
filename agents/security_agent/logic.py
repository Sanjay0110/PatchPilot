"""Security agent: the work.

  1. get what to assess: the work branch's changes, or chosen files of the repository
  2. LLM call: write the security assessment
"""

import json

from common import llm
from common.stage import DATA_RULE, parse_input, review_material
from schemas.security import SecurityAssessment

from .prompts import SYSTEM_PROMPT


async def run(task: str) -> SecurityAssessment:
    stage_input = parse_input(task)
    material = {
        "request": stage_input.request,
        "repository": stage_input.repo,
        "previous_stage": stage_input.previous_stage,
        "previous_report": stage_input.previous_result,
        **await review_material(stage_input),
    }
    return await llm.call_llm(f"{SYSTEM_PROMPT}\n\n{DATA_RULE}", json.dumps(material), SecurityAssessment)