"""What a finished run means, and what is left for a person to do.

  gate_summary()  the gates over the review and security reports the run produced
  assess()        the run's outcome and its pending list

Kept apart from report.py, which only records and writes, and from workflows.py, which only
runs stages. The rules about what counts as pending live here.
"""

from common import gates
from schemas.common import GateSummary
from schemas.run_report import Outcome, RunReport


def gate_summary(reports: dict[str, dict]) -> GateSummary | None:
    """The gates, when the run has a code review or security report. Otherwise None."""
    if "code_review" not in reports and "security" not in reports:
        return None
    return gates.evaluate(review=reports.get("code_review"), security=reports.get("security"))


def _reports(run: RunReport) -> dict[str, dict]:
    return {s.stage: s.report for s in run.stages if s.report is not None}


def assess(run: RunReport) -> tuple[Outcome | None, list[str], GateSummary | None]:
    """Outcome, pending items and gates. A run that failed or errored has no outcome."""
    reports = _reports(run)
    summary = gate_summary(reports)
    if run.status != "completed":
        return None, [], summary

    pending: list[str] = []
    if summary is not None:
        pending += [gates.describe(f) for f in summary.blocking]
        pending += [f"[{c.name}] {c.details}" for c in summary.checks if c.status == "warning"]
    development = reports.get("development_testing") or {}
    pending += [f"[development_testing] {item}" for item in development.get("unresolved_items", [])]
    release = reports.get("integration_release") or {}
    if release.get("readiness") == "NOT_READY":
        pending += [f"[integration_release] {item}" for item in release.get("pending_actions", [])]
    completed = [s.stage for s in run.stages if s.status == "completed"]
    if completed and completed[-1] == "analysis_planning":  # the plan is the result: its open questions count
        pending += [f"[analysis_planning] {q}" for q in (reports.get("analysis_planning") or {}).get("open_questions", [])]

    if run.blocked_stage is not None:
        outcome: Outcome = "blocked"
    elif release and release.get("changeset_valid") is False:
        outcome = "no_changes"
    elif pending:
        outcome = "needs_attention"
    else:
        outcome = "ready"
    return outcome, pending, summary
