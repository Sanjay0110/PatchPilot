"""Resume a run from its saved report: --resume <run id>.

  load()   find and read runs/*-<run id>/report.json
  plan()   where to restart, and the pipeline's state at that point
  lock()   one resume of a run at a time

Where a resume restarts:
  failed, or stopped part-way   the first stage that did not complete (and was not run again by
                                a later attempt), in its rework round
  blocked by the gates          one more rework round (each resume gives exactly one)
  ready, needs_attention or no_changes   refused: the run has finished

Every refusal is a ValueError with a message for the user; nothing in the saved report is
changed by a refused resume.
"""

import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from pydantic import ValidationError

from common import gates, trace
from orchestrator.report import runs_dir
from orchestrator.scope import GATE_STAGES, ReworkRule
from orchestrator.state import LoopState
from schemas.common import GateFinding, ReworkRequest
from schemas.run_report import RunReport, StageRecord


def load(run_id: str) -> tuple[RunReport, Path]:
    """The saved report of this run, and its folder."""
    if trace.clean_run_id(run_id) != run_id:
        raise ValueError("the run id is not valid: use the id from the run's output or folder name")
    matches = sorted(runs_dir().glob(f"*-{run_id}/report.json"))
    if not matches:
        raise ValueError(f"no saved run {run_id} in {runs_dir()}")
    if len(matches) > 1:
        raise ValueError(f"more than one saved run has the id {run_id}")
    try:
        run = RunReport.model_validate_json(matches[0].read_text(encoding="utf-8"))
    except (ValidationError, OSError):
        raise ValueError(
            f"the saved report of run {run_id} could not be read by this version of PatchPilot, so it "
            "cannot be resumed; start a new run"
        ) from None
    return run, matches[0].parent


@contextmanager
def lock(folder: Path) -> Iterator[None]:
    """Hold the run's lock file while it is resumed. A second resume of the same run is refused."""
    path = folder / "resume.lock"
    try:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise ValueError(
            f"this run is already being resumed, or an earlier resume stopped without cleaning up. "
            f"If no resume of it is running, delete {path} and try again."
        ) from None
    os.write(handle, datetime.now(timezone.utc).isoformat().encode())
    os.close(handle)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def label(record: StageRecord) -> str:
    return f"{record.stage} (rework round {record.round})" if record.round else record.stage


def _findings(run: RunReport) -> dict[str, list[GateFinding]]:
    """The gates' record of findings. Older reports kept only the summary: rebuild from it."""
    if run.findings:
        return {stage: list(items) for stage, items in run.findings.items()}
    rebuilt: dict[str, list[GateFinding]] = {}
    if run.gates is not None:
        for finding in run.gates.blocking + run.gates.open + run.gates.resolved:
            rebuilt.setdefault(finding.stage, []).append(finding)
    return rebuilt


def _superseded(stages: list[StageRecord], index: int) -> bool:
    """A record that a later attempt ran again (same stage, same round): the later one counts."""
    record = stages[index]
    return any(s.stage == record.stage and s.round == record.round for s in stages[index + 1:] if s.started_at)


def last_commit(steps: list[dict]) -> str | None:
    """The last commit a stage put on the work branch, from its recorded steps (common/github.py)."""
    commits = [s.get("commit") for s in steps if s.get("kind") == "branch_write" and s.get("commit")]
    return str(commits[-1]) if commits else None


def _rework(state: LoopState, round_number: int, max_rounds: int) -> ReworkRequest:
    summary = gates.evaluate(state.reports.get("code_review"), state.reports.get("security"), state.findings)
    return ReworkRequest(
        round=round_number,
        max_rounds=max_rounds,
        findings=gates.prioritized(summary.blocking + summary.open),
        plan=state.reports.get("analysis_planning"),
        changed_files=list(state.changed),
    )


def plan(run: RunReport, names: list[str], rule: ReworkRule | None, configured_rounds: int) -> tuple[LoopState, str]:
    """The loop's state at the restart point, and a description of where it restarts."""
    if run.status == "completed" and run.outcome != "blocked":
        raise ValueError(f"run {run.run_id} has finished (outcome {run.outcome}); there is nothing to resume")
    if not run.stages:
        raise ValueError(
            f"run {run.run_id} stopped before its stages were planned ({run.error or 'no stages'}); start a new run"
        )

    gate_block = (
        run.status == "completed" and run.outcome == "blocked" and rule is not None
        and run.blocked_stage in GATE_STAGES and run.gates is not None and not run.gates.passed
    )
    restart_at = None if gate_block else next(
        (i for i, s in enumerate(run.stages) if s.status != "completed" and not _superseded(run.stages, i)), None
    )
    if restart_at is None and not gate_block:
        raise ValueError(f"every stage of run {run.run_id} has completed; there is nothing to resume")

    # Rebuild what the loop knew from the stages before the restart point, in the order they ran.
    state = LoopState(findings=_findings(run))
    for record in run.stages[: restart_at + 1 if restart_at is not None else len(run.stages)]:
        # Every commit PatchPilot put on the branch, also by a stage that failed after writing:
        # the next write expects the branch to be exactly there.
        state.last_head = last_commit(record.steps) or state.last_head
        if record.status != "completed" or record.report is None:
            continue
        state.reports[record.stage] = record.report
        state.previous_stage, state.previous = record.stage, record.report
        if record.stage == "development_testing":
            written = record.report.get("files_created", []) + record.report.get("files_modified", [])
            state.changed += [p for p in written if p not in state.changed]
            state.last_head = record.report.get("head_commit") or state.last_head

    if gate_block:
        # Each resume of a blocked run gives exactly one more rework round.
        state.round_number = run.rework_rounds + 1
        state.rounds_allowed = state.round_number
        state.rework = _rework(state, state.round_number, state.round_number)
        state.position = names.index(rule.back_to)
        return state, f"one more rework round (round {state.round_number})"

    record = run.stages[restart_at]
    if record.stage not in names:
        raise ValueError(f"run {run.run_id} cannot be resumed: stage {record.stage} is not part of its scope")
    state.position = names.index(record.stage)
    state.round_number = record.round
    state.rounds_allowed = max(configured_rounds, run.rework_rounds)
    if rule is not None and record.round and record.stage == rule.back_to:
        state.rework = _rework(state, record.round, state.rounds_allowed)
    return state, label(record)
