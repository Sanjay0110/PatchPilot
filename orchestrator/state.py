"""Where the pipeline loop stands. A fresh run starts from an empty state; --resume rebuilds
one from the saved run report (orchestrator/resume.py), so the loop can start at any stage."""

from dataclasses import dataclass, field

from schemas.common import GateFinding, ReworkRequest


@dataclass
class LoopState:
    position: int = 0                      # index of the next stage in the scope's stage list
    round_number: int = 0                  # 0: first pass; 1, 2, ...: rework rounds
    rounds_allowed: int = 0                # the loop starts a new rework round only below this
    rework: ReworkRequest | None = None    # what development fixes in the current round
    previous_stage: str | None = None      # the stage whose report the next stage receives
    previous: dict | None = None
    reports: dict[str, dict] = field(default_factory=dict)          # each stage's latest report
    findings: dict[str, list[GateFinding]] = field(default_factory=dict)  # the gates' record
    changed: list[str] = field(default_factory=list)                # files development wrote
    last_head: str | None = None           # the commit PatchPilot last wrote to the work branch
