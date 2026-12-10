"""A record of the steps taken during one piece of work, for the run report.

Code that does work calls record() at each step: GitHub calls, LLM calls, files picked.
It does not know who reads the record, or whether anyone does. When no record has been
started, record() does nothing, so the same code runs unchanged in tests and scripts.

  collect()      start a record for this task and the code it awaits; yields its steps
  record()       add one step to the current record
  progress()     a short line saying what is happening now, for the live view; also recorded
  listen()       inside collect(): send every progress line to a function (the agent's A2A updates)
  run_id()       the id of the run this work belongs to, or "-"
  full_detail()  whether steps may also carry prompts and model replies

The record lives in a context variable, so concurrent tasks (an agent serves up to four
at once) each keep their own. Tasks started inside collect(), for example by
asyncio.gather, add to the same record.

Steps hold metadata: paths, sizes, counts, timings, errors. File contents and prompts are
left out unless RUN_REPORT_DETAIL=full, because the report is written to disk.
"""

import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Callable, Iterator

MAX_STEPS = 500           # a record stops growing after this many steps
MAX_DETAIL_CHARS = 50_000  # one prompt or reply, in full-detail mode

_RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

_steps: ContextVar[list[dict] | None] = ContextVar("patchpilot_trace_steps", default=None)
_listener: ContextVar[Callable[[str], None] | None] = ContextVar("patchpilot_trace_listener", default=None)
MAX_PROGRESS_CHARS = 300
_run_id: ContextVar[str] = ContextVar("patchpilot_run_id", default="-")


def clean_run_id(value: str | None) -> str:
    """A run id arrives from another process: keep it only if it is plain characters."""
    return value if value and _RUN_ID.fullmatch(value) else "-"


@contextmanager
def collect(run_id: str | None = None) -> Iterator[list[dict]]:
    """Record the steps of the work done inside this block. Yields the list of steps."""
    steps: list[dict] = []
    steps_token = _steps.set(steps)
    id_token = _run_id.set(clean_run_id(run_id))
    try:
        yield steps
    finally:
        _steps.reset(steps_token)
        _run_id.reset(id_token)


def record(kind: str, **details) -> None:
    """Add one step. `kind` names what happened, e.g. "github" or "llm"."""
    steps = _steps.get()
    if steps is None:
        return
    if len(steps) >= MAX_STEPS:
        if len(steps) == MAX_STEPS:
            steps.append({"at": _now(), "kind": "trace", "note": "later steps were left out"})
        return
    steps.append({"at": _now(), "kind": kind, **details})


def progress(text: str) -> None:
    """Say what is happening now, in one short line without file contents or prompts.

    The line is recorded like any step, and sent to the listener when there is one."""
    text = " ".join(text.split())[:MAX_PROGRESS_CHARS]
    record("progress", text=text)
    listener = _listener.get()
    if listener is not None:
        try:
            listener(text)
        except Exception:  # a broken live view must never break the work
            logging.getLogger(__name__).debug("progress listener failed", exc_info=True)


@contextmanager
def listen(listener: Callable[[str], None]) -> Iterator[None]:
    """Send every progress() line inside this block to `listener`."""
    token = _listener.set(listener)
    try:
        yield
    finally:
        _listener.reset(token)


def run_id() -> str:
    return _run_id.get()


def full_detail() -> bool:
    """RUN_REPORT_DETAIL=full also records prompts and model replies (cut to a maximum)."""
    return os.environ.get("RUN_REPORT_DETAIL", "summary").strip().lower() == "full"


def clip(text: str) -> str:
    """Cut a prompt or reply for full-detail mode."""
    return text if len(text) <= MAX_DETAIL_CHARS else text[:MAX_DETAIL_CHARS] + " [cut]"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class RunIdFilter(logging.Filter):
    """Adds the current run id to every log line, as %(run_id)s."""

    def filter(self, log_record: logging.LogRecord) -> bool:
        log_record.run_id = _run_id.get()
        return True


def setup_logging() -> None:
    """Log at INFO with the run id on each line. Call once when a process starts."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:[run %(run_id)s] %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(RunIdFilter())
