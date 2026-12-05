"""The run report: built while the pipeline runs, saved when it ends.

  RunRecorder      fills in a RunReport as the run goes. It knows nothing about agents or A2A.
  save()           write the report to runs/<started>-<run id>/ as report.json and report.md
  render_markdown() the readable version

Where reports go: PATCHPILOT_RUNS_DIR (default: runs, next to the code). Inside Docker
that folder is mounted from the project folder, see docker-compose.yml.

Agent reports and steps come from other processes and from the model. In the Markdown
they are placed in code blocks or cleaned table cells, so a viewer never renders them.
"""

import json
import logging
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

from schemas.run_report import RunReport, StageRecord, StageStatus

log = logging.getLogger(__name__)


def new_run_id() -> str:
    return secrets.token_hex(4)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    return round((end - start).total_seconds(), 1) if start and end else None


# ---------- Building the report ----------

class RunRecorder:
    """Fills in one RunReport while the run goes on."""

    def __init__(self, request: str, repo_link: str, branch: str | None, issue: int | None, allow_write: bool):
        self.report = RunReport(
            run_id=new_run_id(),
            started_at=_now(),
            request=request,
            repo_link=repo_link,
            branch=branch,
            issue=issue,
            allow_write=allow_write,
        )

    @property
    def run_id(self) -> str:
        return self.report.run_id

    def planned(self, repo: str, scope: str, stages: list[str], branch: str | None) -> None:
        """The run knows what it will do: every stage starts as not_run."""
        self.report.repo, self.report.scope, self.report.branch = repo, scope, branch
        self.report.stages = [StageRecord(stage=name) for name in stages]

    def _stage(self, name: str, round_number: int) -> StageRecord:
        """The record of this stage in this round. A rework round adds new records, placed before
        the stages that have not run yet, so the report reads in the order things happened."""
        for stage in self.report.stages:
            if stage.stage == name and stage.round == round_number:
                return stage
        record = StageRecord(stage=name, round=round_number)
        waiting = next((i for i, s in enumerate(self.report.stages) if s.status == "not_run" and s.started_at is None), None)
        self.report.stages.insert(len(self.report.stages) if waiting is None else waiting, record)
        return record

    def stage_started(self, name: str, received: dict, received_report_of: str | None, round_number: int = 0) -> None:
        stage = self._stage(name, round_number)
        stage.started_at, stage.received, stage.received_report_of = _now(), received, received_report_of

    def stage_finished(
        self,
        name: str,
        status: StageStatus,
        report: dict | None,
        error: str | None,
        steps: list[dict],
        round_number: int = 0,
    ) -> None:
        stage = self._stage(name, round_number)
        stage.finished_at = _now()
        stage.seconds = _seconds(stage.started_at, stage.finished_at)
        stage.status, stage.report, stage.error, stage.steps = status, report, error, steps
        if status == "failed" and self.report.failed_stage is None:
            self.report.failed_stage, self.report.error = name, error
        elif status == "blocked" and self.report.blocked_stage is None:
            self.report.blocked_stage = name  # stopped on purpose: the run still completes

    def finish(self, orchestrator_steps: list[dict], error: str | None = None) -> RunReport:
        """Close the report. `error` means the run could not start or stopped unexpectedly."""
        report = self.report
        report.finished_at = _now()
        report.seconds = _seconds(report.started_at, report.finished_at)
        report.orchestrator_steps = list(orchestrator_steps)
        if error is not None:
            report.status, report.error = "error", error
        elif report.failed_stage is not None:
            report.status = "failed"
        else:
            report.status = "completed"
        return report

    def gated(self, summary):
        """Keep the latest gate result (it reflects the findings across rework rounds)."""
        if summary is not None:
            self.report.gates = summary
        return summary

    def rework_round(self, round_number: int) -> None:
        self.report.rework_rounds = round_number

    def assessed(self, outcome, pending: list[str], gates) -> RunReport:
        """Add what the run means (see orchestrator/outcome.py)."""
        self.report.outcome, self.report.pending, self.report.gates = outcome, pending, gates
        return self.report


# ---------- Saving ----------

def runs_dir() -> Path:
    return Path(os.environ.get("PATCHPILOT_RUNS_DIR", "runs"))


def save(report: RunReport, root: Path | None = None) -> Path | None:
    """Write report.json and report.md. A report that cannot be written never fails the run."""
    folder = (root or runs_dir()) / f"{report.started_at:%Y%m%d-%H%M%S}-{report.run_id}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
        (folder / "report.md").write_text(render_markdown(report), encoding="utf-8")
    except OSError as err:
        log.error("could not write the run report to %s: %s", folder, err)
        return None
    log.info("run report written to %s", folder)
    return folder


# ---------- Markdown ----------

def _fence(text: str, lang: str = "") -> str:
    """A code block that the text cannot break out of."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}{lang}\n{text}\n{ticks}"


def _cell(value) -> str:
    """One table cell: plain text only, short."""
    if value is None:
        return "-"
    text = re.sub(r"[|`<>\[\]\r\n*_\\]", " ", str(value)).strip()
    return (text[:117] + "...") if len(text) > 120 else (text or "-")


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    minutes, rest = divmod(int(round(seconds)), 60)
    return f"{minutes}m {rest:02d}s" if minutes else f"{seconds:.1f}s"


def _time(at: datetime | None) -> str:
    return f"{at:%Y-%m-%d %H:%M:%S} UTC" if at else "-"


def _headline(report: dict | None) -> str:
    """The few facts worth seeing at a glance, from whichever fields a report has."""
    if not report:
        return "-"
    parts = []
    for key in ("decision", "overall_risk", "readiness"):
        if report.get(key):
            parts.append(f"{key.replace('_', ' ')}: {report[key]}")
    if isinstance(report.get("findings"), list):
        severities = [f.get("severity") for f in report["findings"] if isinstance(f, dict)]
        counts = {s: severities.count(s) for s in dict.fromkeys(severities) if s}
        detail = ", ".join(f"{n} {s}" for s, n in counts.items())
        parts.append(f"{len(severities)} finding(s)" + (f" ({detail})" if detail else ""))
    if isinstance(report.get("implementation_plan"), list):
        parts.append(f"{len(report['implementation_plan'])} plan step(s)")
    changed = len(report.get("files_created") or []) + len(report.get("files_modified") or [])
    if changed:
        parts.append(f"{changed} file(s) written")
    pr = report.get("pull_request")
    if isinstance(pr, dict) and pr.get("url"):
        parts.append(f"PR #{pr.get('number')}")
    return "; ".join(parts) or f"status: {report.get('status', '-')}"


def _describe(step: dict) -> str:
    """One step as one line of plain text."""
    kind = step.get("kind", "?")
    s = {k: v for k, v in step.items() if k not in ("at", "kind")}
    if kind == "github":
        outcome = s.get("status", s.get("error", "?"))
        ref = f" @{s['ref']}" if s.get("ref") else ""
        retry = f" (try {s['attempt']})" if s.get("attempt") else ""
        return f"{s.get('method')} {s.get('path')}{ref} -> {outcome}, {s.get('seconds')}s{retry}"
    if kind == "llm":
        tokens = s.get("tokens") or {}
        used = f", {tokens['total_tokens']} tokens" if "total_tokens" in tokens else ""
        error = f", FAILED: {s['error']}" if s.get("error") else ""
        return (
            f"{s.get('purpose')} (try {s.get('attempt')}): {s.get('seconds')}s, "
            f"prompt {s.get('prompt_chars')} chars, reply {s.get('reply_chars')} chars{used}{error}"
        )
    if kind == "files_picked":
        return (
            f"picked {len(s.get('picked', []))} of {s.get('repository_files')} files: "
            f"{', '.join(s.get('picked', []))}. Reason: {s.get('reason', '')}"
        )
    if kind == "files_read":
        chars = s.get("chars") or {}
        skipped = s.get("skipped") or {}
        text = f"read {len(chars)} file(s), {sum(chars.values())} chars: {', '.join(chars)}"
        return text + (f"; skipped: {json.dumps(skipped)}" if skipped else "")
    return json.dumps(s, default=str)


def _steps_block(steps: list[dict]) -> str:
    if not steps:
        return "_No steps were recorded._"
    lines = []
    for step in steps:
        at = str(step.get("at", ""))[11:23]  # HH:MM:SS.mmm
        lines.append(f"{at}  {str(step.get('kind', '?')):<16} {_describe(step)}")
    return _fence("\n".join(lines))


def _label(stage: StageRecord) -> str:
    return f"{stage.stage} (rework round {stage.round})" if stage.round else stage.stage


def render_markdown(report: RunReport) -> str:
    out = [f"# PatchPilot run {report.run_id}", ""]
    rows = [
        ("Status", report.status),
        ("Outcome", report.outcome),
        ("Repository", report.repo or report.repo_link),
        ("Scope", report.scope),
        ("Work branch", report.branch),
        ("Issue", f"#{report.issue}" if report.issue else None),
        ("Writing allowed", "yes" if report.allow_write else "no"),
        ("Started", _time(report.started_at)),
        ("Duration", _duration(report.seconds)),
    ]
    if report.rework_rounds:
        rows.append(("Rework rounds", report.rework_rounds))
    if report.error:
        rows.append(("Stopped", f"{report.failed_stage or 'before the stages'}: {report.error}"))
    if report.blocked_stage:
        rows.append(("Blocked at", report.blocked_stage))
    out += ["| | |", "|---|---|", *(f"| {k} | {_cell(v)} |" for k, v in rows), ""]
    out += ["**Request**", "", _fence(report.request), ""]

    if report.pending:
        out += ["## Pending", "", _fence("\n".join(f"- {item}" for item in report.pending)), ""]
    if report.gates is not None:
        out += ["## Gates", "", f"Passed: **{'yes' if report.gates.passed else 'no'}**", "",
                "| Gate | Status | Details |", "|---|---|---|"]
        out += [f"| {_cell(c.name)} | {_cell(c.status)} | {_cell(c.details)} |" for c in report.gates.checks]
        out.append("")
        if report.gates.resolved:
            fixed = "\n".join(f"- [{f.stage}] {f.severity.value}: {f.title}" for f in report.gates.resolved)
            out += ["**Fixed during rework**", "", _fence(fixed), ""]

    if report.stages:
        out += ["## Stages", "", "| # | Stage | Status | Time | Received report of | Outcome |", "|---|---|---|---|---|---|"]
        for i, s in enumerate(report.stages, 1):
            out.append(
                f"| {i} | {_label(s)} | {s.status} | {_duration(s.seconds)} | "
                f"{_cell(s.received_report_of or 'none')} | {_cell(_headline(s.report))} |"
            )
        out.append("")

    out += ["## Orchestrator", "", _steps_block(report.orchestrator_steps), ""]

    for i, s in enumerate(report.stages, 1):
        out += [f"## {i}. {_label(s)} ({s.status})", ""]
        if s.status == "not_run":
            out += ["Not run, because an earlier stage did not complete.", ""]
            continue
        out.append(f"Started {_time(s.started_at)}, took {_duration(s.seconds)}.")
        if s.received_report_of:
            out.append(f"It received the request details below and the report of **{s.received_report_of}** (section above).")
        else:
            out.append("It received the request details below and no earlier report.")
        out += ["", "**Received**", "", _fence(json.dumps(s.received, indent=2), "json"), ""]
        if s.error:
            out += ["**Error**", "", _fence(s.error), ""]
        out += ["**Steps**", "", _steps_block(s.steps), ""]
        if s.report is not None:
            passed = i < len(report.stages) and report.stages[i].received_report_of == s.stage
            title = "**Report** (passed to the next stage)" if passed else "**Report**"
            out += [title, "", _fence(json.dumps(s.report, indent=2), "json"), ""]

    out.append("Prompts and model replies, when recorded (RUN_REPORT_DETAIL=full), are in report.json.")
    return "\n".join(out) + "\n"
