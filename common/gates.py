"""The gates: may the change go out as a pull request? Decided in code, not by the model.

  evaluate()  read the code review and security reports and return a GateSummary

One function, used by the orchestrator (to report the outcome and to tell the release
stage) and by the release agent (when no summary was passed to it).

Rules:
  code review  fails on any critical or high finding, or a BLOCKED decision.
               CHANGES_REQUESTED with only medium or low findings is a warning: the gate passes.
  security     fails on any critical or high finding.
A report that is missing or cannot be read is "not_available" and does not block.

The reports come from other agents, so they are validated here before they are used.
The severities themselves were set by the model; the gate trusts them.
"""

from pydantic import ValidationError

from schemas.code_review import CodeReviewReport, ReviewDecision
from schemas.common import BlockingFinding, CheckResult, Finding, GateSummary, Severity
from schemas.security import SecurityAssessment

BLOCKING_SEVERITIES = (Severity.CRITICAL, Severity.HIGH)


def _blocking(stage: str, findings: list[Finding]) -> list[BlockingFinding]:
    return [
        BlockingFinding(stage=stage, severity=f.severity, title=f.title, file=f.file, line=f.start_line)
        for f in findings
        if f.severity in BLOCKING_SEVERITIES
    ]


def _review_check(report: dict | None) -> tuple[CheckResult, list[BlockingFinding]]:
    name = "code review"
    if report is None:
        return CheckResult(name=name, status="not_available", details="No code review report."), []
    try:
        review = CodeReviewReport.model_validate(report)
    except ValidationError:
        return CheckResult(name=name, status="not_available", details="The code review report could not be read."), []
    blocking = _blocking("code_review", review.findings)
    if blocking or review.decision == ReviewDecision.BLOCKED:
        reasons = [f"{len(blocking)} critical or high finding(s)"] if blocking else []
        if review.decision == ReviewDecision.BLOCKED:
            reasons.append("decision BLOCKED")
        return CheckResult(name=name, status="failed", details="; ".join(reasons)), blocking
    if review.decision == ReviewDecision.CHANGES_REQUESTED:
        return CheckResult(
            name=name, status="warning", details="Changes requested; no critical or high findings."
        ), []
    return CheckResult(name=name, status="passed", details=f"{review.decision.value}, {len(review.findings)} finding(s)"), []


def _security_check(report: dict | None) -> tuple[CheckResult, list[BlockingFinding]]:
    name = "security"
    if report is None:
        return CheckResult(name=name, status="not_available", details="No security report."), []
    try:
        assessment = SecurityAssessment.model_validate(report)
    except ValidationError:
        return CheckResult(name=name, status="not_available", details="The security report could not be read."), []
    blocking = _blocking("security", assessment.findings)
    if blocking:
        return CheckResult(name=name, status="failed", details=f"{len(blocking)} critical or high finding(s)"), blocking
    return CheckResult(
        name=name, status="passed", details=f"{len(assessment.findings)} finding(s), none critical or high"
    ), []


def evaluate(review: dict | None = None, security: dict | None = None) -> GateSummary:
    """The gates over whichever of the two reports exist."""
    review_check, review_blocking = _review_check(review)
    security_check, security_blocking = _security_check(security)
    checks = [review_check, security_check]
    return GateSummary(
        passed=all(c.status != "failed" for c in checks),
        checks=checks,
        blocking=review_blocking + security_blocking,
    )


def check(summary: GateSummary, name: str) -> CheckResult:
    """One named check from a summary."""
    return next(
        (c for c in summary.checks if c.name == name),
        CheckResult(name=name, status="not_available", details="Not checked."),
    )


def describe(finding: BlockingFinding) -> str:
    """One blocking finding as one line, e.g. "[security] high: SQL injection (app.py:12)"."""
    where = f" ({finding.file}{':' + str(finding.line) if finding.line else ''})" if finding.file else ""
    return f"[{finding.stage}] {finding.severity.value}: {finding.title}{where}"
