"""The gates: may the change go out as a pull request? Decided in code, not by the model.

  track()       update one stage's findings after a review round (open / resolved, new ones added)
  evaluate()    the gates over the code review and security findings
  prioritized() findings most severe first, blocking ones before the rest
  describe()    one finding as one line

One set of rules, used by the orchestrator (rework loop, outcome, the release stage's input) and
by the release agent (when no summary was passed to it).

Rules:
  First round   any critical or high finding blocks.
  Rework round  review and security re-check: each earlier finding is reported resolved or still
                open (one that is not mentioned stays open), and only new problems are listed as
                findings. A new finding blocks only if it is critical, so rounds converge instead
                of chasing fresh findings forever. Whether a finding blocks is fixed when it first
                appears.
  Always        a code review decision of BLOCKED fails the review gate.
                CHANGES_REQUESTED without blocking findings is a warning: the gate passes.
Open findings that do not block go on the pull request and into the run's pending list.

Reports come from other agents, so they are validated here before they are used. The
severities themselves were set by the model; the gates trust them.
"""

from pydantic import ValidationError

from schemas.code_review import CodeReviewReport, ReviewDecision
from schemas.common import CheckResult, GateFinding, GateSummary, Severity
from schemas.security import SecurityAssessment

BLOCKING_SEVERITIES = (Severity.CRITICAL, Severity.HIGH)
SEVERITY_ORDER = [Severity.CRITICAL, Severity.HIGH, Severity.MEDIUM, Severity.LOW, Severity.INFO]
REPORT_TYPES = {"code_review": CodeReviewReport, "security": SecurityAssessment}
CHECK_NAMES = {"code_review": "code review", "security": "security"}


def _read(stage: str, report: dict | None):
    if report is None:
        return None
    try:
        return REPORT_TYPES[stage].model_validate(report)
    except ValidationError:
        return None


def track(stage: str, report: dict | None, earlier: list[GateFinding], round_number: int) -> list[GateFinding]:
    """One stage's findings after this round: the earlier ones with their new status, then the new ones."""
    parsed = _read(stage, report)
    if parsed is None:
        return earlier
    verdicts = {s.id: s.status for s in parsed.earlier_findings_status}
    updated = [
        f.model_copy(update={"status": "resolved"}) if f.status == "open" and verdicts.get(f.id) == "resolved" else f
        for f in earlier
    ]
    taken = {f.id for f in updated}
    new = []
    for finding in parsed.findings:
        finding_id = f"R{round_number}-{stage}-{finding.id}"
        while finding_id in taken:  # the model may repeat an id
            finding_id += "'"
        taken.add(finding_id)
        blocks = finding.severity in BLOCKING_SEVERITIES if round_number == 0 else finding.severity == Severity.CRITICAL
        new.append(GateFinding(
            id=finding_id, stage=stage, severity=finding.severity, title=finding.title, file=finding.file,
            line=finding.start_line, description=finding.description, recommendation=finding.recommendation,
            blocking=blocks,
        ))
    return updated + new


def prioritized(findings: list[GateFinding]) -> list[GateFinding]:
    """Blocking first, then by severity: critical, high, medium, low, info."""
    return sorted(findings, key=lambda f: (not f.blocking, SEVERITY_ORDER.index(f.severity)))


def _check(stage: str, report: dict | None, findings: list[GateFinding] | None) -> CheckResult:
    name = CHECK_NAMES[stage]
    parsed = _read(stage, report)
    if parsed is None and not findings:
        missing = "No report." if report is None else "The report could not be read."
        return CheckResult(name=name, status="not_available", details=missing)
    open_items = [f for f in findings or [] if f.status == "open"]
    blocking = [f for f in open_items if f.blocking]
    reasons = [f"{len(blocking)} blocking finding(s) open"] if blocking else []
    review_blocked = isinstance(parsed, CodeReviewReport) and parsed.decision == ReviewDecision.BLOCKED
    if review_blocked:
        reasons.append("decision BLOCKED")
    if reasons:
        return CheckResult(name=name, status="failed", details="; ".join(reasons))
    resolved = sum(1 for f in findings or [] if f.status == "resolved")
    counts = f"{len(open_items)} open finding(s), none blocking" + (f"; {resolved} resolved" if resolved else "")
    if isinstance(parsed, CodeReviewReport) and parsed.decision == ReviewDecision.CHANGES_REQUESTED:
        return CheckResult(name=name, status="warning", details=f"Changes requested; {counts}.")
    return CheckResult(name=name, status="passed", details=counts)


def evaluate(
    review: dict | None = None,
    security: dict | None = None,
    findings: dict[str, list[GateFinding]] | None = None,
) -> GateSummary:
    """The gates. `findings` is the record kept across rework rounds (stage -> findings);
    without it, the reports are read as a first round."""
    reports = {"code_review": review, "security": security}
    if findings is None:
        findings = {stage: track(stage, report, [], 0) for stage, report in reports.items() if report is not None}
    checks = [_check(stage, reports[stage], findings.get(stage)) for stage in ("code_review", "security")]
    everything = [f for stage_findings in findings.values() for f in stage_findings]
    return GateSummary(
        passed=all(c.status != "failed" for c in checks),
        checks=checks,
        blocking=prioritized([f for f in everything if f.status == "open" and f.blocking]),
        open=prioritized([f for f in everything if f.status == "open" and not f.blocking]),
        resolved=prioritized([f for f in everything if f.status == "resolved"]),
    )


def check(summary: GateSummary, name: str) -> CheckResult:
    """One named check from a summary."""
    return next(
        (c for c in summary.checks if c.name == name),
        CheckResult(name=name, status="not_available", details="Not checked."),
    )


def describe(finding: GateFinding) -> str:
    """One finding as one line, e.g. "[security] high: SQL injection (app.py:12)"."""
    where = f" ({finding.file}{':' + str(finding.line) if finding.line else ''})" if finding.file else ""
    return f"[{finding.stage}] {finding.severity.value}: {finding.title}{where}"
