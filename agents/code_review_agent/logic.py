"""Code review agent: the work.

  1. get what to review: the work branch's changes, or chosen files of the repository
  2. LLM call: write the review report. Material too large for one call is reviewed in
     parts, and the part reports are merged (see common/stage.py). Nothing is left out.

In a rework round it re-checks: each earlier finding is reported resolved or still open, and
only new problems are listed as findings (see common/gates.py).
"""

from common.stage import (
    DATA_RULE,
    ISSUE_RULE,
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
from schemas.code_review import CodeReviewReport, ReviewDecision

from .prompts import SYSTEM_PROMPT

# The strictest decision of any part wins.
_DECISION_ORDER = [
    ReviewDecision.APPROVED,
    ReviewDecision.APPROVED_WITH_COMMENTS,
    ReviewDecision.CHANGES_REQUESTED,
    ReviewDecision.BLOCKED,
]


def merge(reports: list[CodeReviewReport]) -> CodeReviewReport:
    """One review from the reviews of several parts."""
    return CodeReviewReport(
        status=worst_status(reports),
        review_scope=f"{reports[0].review_scope} (reviewed in {len(reports)} parts)",
        summary=parts_summary([r.summary for r in reports]),
        decision=max((r.decision for r in reports), key=_DECISION_ORDER.index),
        findings=merged_findings(reports),
        earlier_findings_status=merged_verdicts(reports),
        observations=merged_texts(*(r.observations for r in reports)),
        coverage_gaps=merged_texts(*(r.coverage_gaps for r in reports)),
        limitations=merged_texts(*(r.limitations for r in reports), [parts_limitation(len(reports))]),
    )


async def run(task: str) -> CodeReviewReport:
    stage_input = parse_input(task)
    recheck, rule = recheck_material(stage_input.earlier_findings)
    base = {
        "request": stage_input.request,
        "repository": stage_input.repo,
        "brief": stage_input.brief,
        "previous_stage": stage_input.previous_stage,
        "previous_report": stage_input.previous_result,
        **recheck,
    }
    return await review_in_parts(stage_input, base, f"{SYSTEM_PROMPT}\n\n{DATA_RULE}\n\n{ISSUE_RULE}{rule}",
                                 CodeReviewReport, merge, purpose="review")
