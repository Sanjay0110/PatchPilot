"""Security agent: the work.

  1. get what to assess: the work branch's changes, or chosen files of the repository
  2. LLM call: write the security assessment. Material too large for one call is assessed in
     parts, and the part reports are merged (see common/stage.py). Nothing is left out.

The earlier code review report is passed on in short form (see earlier_report()).
In a rework round it re-checks: each earlier finding is reported resolved or still open, and
only new problems are listed as findings (see common/gates.py).
"""

import json

from pydantic import ValidationError

from common import trace
from common.stage import (
    DATA_RULE,
    SECURITY_ISSUE_RULE,
    merged_findings,
    merged_texts,
    merged_verdicts,
    parse_input,
    parts_limitation,
    parts_summary,
    recheck_material,
    review_in_parts,
    worst_status,
)
from schemas.code_review import CodeReviewReport
from schemas.security import SecurityAssessment

from .prompts import SYSTEM_PROMPT

# overall_risk is free text from the model; the highest level named in any part wins.
_RISK_ORDER = ["none", "info", "low", "medium", "moderate", "high", "critical"]


def _risk_rank(text: str) -> int:
    words = text.lower()
    return max((i for i, level in enumerate(_RISK_ORDER) if level in words), default=-1)


def merge(reports: list[SecurityAssessment]) -> SecurityAssessment:
    """One assessment from the assessments of several parts."""
    return SecurityAssessment(
        status=worst_status(reports),
        assessment_scope=f"{reports[0].assessment_scope} (assessed in {len(reports)} parts)",
        summary=parts_summary([r.summary for r in reports]),
        overall_risk=max((r.overall_risk for r in reports), key=_risk_rank),
        findings=merged_findings(reports),
        earlier_findings_status=merged_verdicts(reports),
        dependency_assessment=merged_texts(*(r.dependency_assessment for r in reports)),
        secret_assessment=merged_texts(*(r.secret_assessment for r in reports)),
        configuration_assessment=merged_texts(*(r.configuration_assessment for r in reports)),
        tools_used=merged_texts(*(r.tools_used for r in reports)),
        limitations=merged_texts(*(r.limitations for r in reports), [parts_limitation(len(reports))]),
        recommended_actions=merged_texts(*(r.recommended_actions for r in reports)),
    )


def earlier_report(previous_stage: str | None, previous_result: dict | None) -> dict | None:
    """What security needs from the code review: its decision, summary, and where each finding
    is. The reviewer's explanations are left out, which leaves more room for the code itself.
    The gates still read the full review report (the orchestrator keeps it)."""
    if previous_stage != "code_review":
        return previous_result
    try:
        review = CodeReviewReport.model_validate(previous_result)
    except ValidationError:
        return previous_result  # not a review we know: pass it on as it came
    short = review.model_dump(
        mode="json",
        include={"decision": True, "summary": True,
                 "findings": {"__all__": {"id", "severity", "category", "title", "file", "start_line", "end_line"}}},
    )
    trace.record("earlier_report_shortened", stage=previous_stage,
                 chars_before=len(json.dumps(previous_result)), chars_after=len(json.dumps(short)))
    return short


async def run(task: str) -> SecurityAssessment:
    stage_input = parse_input(task)
    recheck, rule = recheck_material(stage_input.earlier_findings)
    base = {
        "request": stage_input.request,
        "repository": stage_input.repo,
        "brief": stage_input.brief,
        "previous_stage": stage_input.previous_stage,
        "previous_report": earlier_report(stage_input.previous_stage, stage_input.previous_result),
        **recheck,
    }
    return await review_in_parts(stage_input, base, f"{SYSTEM_PROMPT}\n\n{DATA_RULE}\n\n{SECURITY_ISSUE_RULE}{rule}",
                                 SecurityAssessment, merge, purpose="security",
                                 reuse=reviewed_files(stage_input.previous_stage, stage_input.previous_result))


def reviewed_files(previous_stage: str | None, previous_result: dict | None) -> list[str] | None:
    """The files the code review just read, when it read chosen files (not a diff). Security reads
    the same ones instead of asking the model to choose again: one model call less, and the two
    reviews look at the same code."""
    if previous_stage != "code_review" or not isinstance(previous_result, dict):
        return None
    files = previous_result.get("files_reviewed")
    if not isinstance(files, list):
        return None
    return [p for p in files if isinstance(p, str)] or None
