"""The live view: short lines on the screen while a run goes on, showing the hand-offs.

  orchestrator → code review      review the changes on branch feature/login
    code review                   asking openai:gpt-6.2-sol (21,340 characters)
  code review → orchestrator      APPROVED_WITH_COMMENTS, 2 findings (1 medium, 1 low)

Lines go to standard error, so the JSON summary on standard output stays clean for scripts.
They hold sizes, counts and decisions, never prompts or file contents. --quiet turns them off.

Text that arrives from an agent comes from another process: control characters are removed
before it is printed, so it cannot move the cursor or change the terminal.
"""

import sys

from pydantic import BaseModel

_enabled = True
WIDTH = 30
MAX_TEXT = 200

STAGE_NAMES = {
    "scope": "scope choice",
    "analysis_planning": "planning",
    "development_testing": "development",
    "code_review": "code review",
    "security": "security",
    "integration_release": "release",
}


def enable(on: bool) -> None:
    global _enabled
    _enabled = on


def enabled() -> bool:
    return _enabled


def safe(text: str, limit: int = MAX_TEXT) -> str:
    """One line of plain printable text, cut to `limit` characters."""
    text = "".join(c if c.isprintable() else " " for c in str(text)).rstrip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def say(left: str, text: str = "") -> None:
    if _enabled:
        line = f"{safe(left, 60):<{WIDTH}} {safe(text)}".rstrip()
        print(plain(line, sys.stderr.encoding), file=sys.stderr, flush=True)


def plain(line: str, encoding: str | None) -> str:
    """The line as it is, or with -> and ... when the terminal cannot show → and … (an older
    Windows code page, or output captured to a file there)."""
    try:
        line.encode(encoding or "utf-8")
        return line
    except (UnicodeEncodeError, LookupError):
        return line.replace("→", "->").replace("…", "...")


def blank() -> None:
    if _enabled:
        print(file=sys.stderr, flush=True)


def name(stage: str) -> str:
    return STAGE_NAMES.get(stage, stage)


def sent(stage: str, what: str) -> None:
    say(f"orchestrator → {name(stage)}", what)


def progress(stage: str, text: str) -> None:
    say(f"  {name(stage)}", text)


def received(stage: str, report: BaseModel | None, error: str | None = None) -> None:
    say(f"{name(stage)} → orchestrator", error if error else summary(report))


def summary(report: BaseModel | None) -> str:
    """A one-line summary of any stage's report, from the fields it has."""
    if report is None:
        return "no report"
    parts = [str(getattr(report, "status", ""))]
    for field in ("decision", "overall_risk", "readiness"):
        value = getattr(report, field, None)
        if value:
            parts.append(f"{field.replace('_', ' ')}: {value}")
    findings = getattr(report, "findings", None)
    if isinstance(findings, list):
        severities: dict[str, int] = {}
        for f in findings:
            level = str(getattr(f, "severity", "")) or "unrated"
            severities[level] = severities.get(level, 0) + 1
        detail = ", ".join(f"{n} {s}" for s, n in severities.items())
        parts.append(f"{len(findings)} finding{'' if len(findings) == 1 else 's'}" + (f" ({detail})" if detail else ""))
    steps = getattr(report, "implementation_plan", None)
    if isinstance(steps, list):
        parts.append(f"a plan of {len(steps)} steps")
    created, modified = getattr(report, "files_created", None), getattr(report, "files_modified", None)
    if isinstance(created, list) and isinstance(modified, list):
        parts.append(f"{len(created)} files created, {len(modified)} changed")
    pull = getattr(report, "pull_request", None)
    if pull is not None and getattr(pull, "url", None):
        parts.append(f"pull request {pull.url}")
    return ", ".join(p for p in parts if p)
