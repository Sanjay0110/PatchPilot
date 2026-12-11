"""Command-line entry for the orchestrator.

  uv run --env-file .env python -m orchestrator --repo https://github.com/owner/repo "your request"
  uv run --env-file .env python -m orchestrator --resume 3f9a1c2e --allow-write

Options:
  --scope NAME     run exactly this scope instead of letting the LLM decide
  --branch NAME    an existing branch to review (read-only scopes only: a run that writes always
                   creates its own branch, patchpilot/<run id>)
  --issue N        an open issue the run is about; every stage reads it
  --allow-write    let the run change the repository (commit to a work branch, open a pull request)
  --max-rework N   most rework rounds when review or security block (default 2; 0 turns it off)
  --resume ID      continue a saved run from where it stopped; a blocked run gets one more rework
                   round. The request, repository, scope, branch and issue come from the saved run.
  --check          check the model settings, send one tiny request to each model, and check that
                   the agents run with today's settings; then stop. Run it before the first run.
  --quiet          no live lines while the run goes on (only the JSON summary at the end)
  --verbose        also print the orchestrator's log lines

While a run goes on, short lines on the screen (standard error) show each hand-off between the
orchestrator and the agents. The JSON summary at the end goes to standard output.

Every run writes a report to runs/<started>-<run id>/ (report.md to read, report.json in full),
also when it fails. See orchestrator/report.py.

Exit codes: 0 ready; 2 blocked, no changes, or needs attention (see `pending`); 1 failed or error.
"""

import argparse
import asyncio
import json
import logging
import sys

from common import llm, trace
from orchestrator import live
from orchestrator.scope import STAGES, Scope
from orchestrator.workflows import resume_pipeline, run_check, run_pipeline

log = logging.getLogger("orchestrator")


def _refuse(message: str) -> None:
    log.error("%s", message)
    sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="orchestrator")
    parser.add_argument("request", nargs="*", help="what you want done (not with --resume)")
    parser.add_argument("--repo", help="the repository: a GitHub link or owner/repo (not with --resume)")
    parser.add_argument(
        "--scope",
        choices=[scope.value for scope in STAGES],
        help="run exactly this scope instead of letting the LLM decide",
    )
    parser.add_argument("--branch", help="an existing branch to review (read-only scopes only)")
    parser.add_argument("--issue", type=int, help="an open issue the run is about")
    parser.add_argument("--allow-write", action="store_true", help="let the run change the repository")
    parser.add_argument(
        "--max-rework",
        type=int,
        help="most rework rounds when review or security block (default: REWORK_MAX_ROUNDS, or 2; 0 turns it off)",
    )
    parser.add_argument("--resume", metavar="RUN_ID", help="continue a saved run from where it stopped")
    parser.add_argument("--check", action="store_true", help="check the models and agents, then stop")
    parser.add_argument("--quiet", action="store_true", help="no live lines while the run goes on")
    parser.add_argument("--verbose", action="store_true", help="also print the orchestrator's log lines")
    args = parser.parse_args()

    trace.setup_logging()
    if not args.verbose:  # the live lines say what happens; the log keeps warnings and errors
        logging.getLogger().setLevel(logging.WARNING)
    live.enable(not args.quiet)
    llm.use_stage("scope")  # the scope choice uses MODEL_SCOPE, or MODEL
    if args.check:
        if args.request or args.repo or args.resume:
            _refuse("--check takes no request, --repo or --resume")
        sys.exit(asyncio.run(run_check()))
    if args.resume:
        if args.request or args.repo or args.scope or args.branch or args.issue:
            _refuse("--resume takes the request, repository, scope, branch and issue from the saved run; leave them out")
        work = resume_pipeline(args.resume, allow_write=args.allow_write, max_rework=args.max_rework)
    else:
        if not args.request or not args.repo:
            _refuse("give a request and --repo, or --resume RUN_ID to continue a saved run")
        work = run_pipeline(
            " ".join(args.request),
            args.repo,
            forced=Scope(args.scope) if args.scope else None,
            branch=args.branch,
            issue=args.issue,
            allow_write=args.allow_write,
            max_rework=args.max_rework,
        )
    try:
        result = asyncio.run(work)
    except (ValueError, RuntimeError) as err:  # bad request, missing setting, agent down, refused resume
        _refuse(str(err))
    except Exception:
        log.exception("workflow failed")
        sys.exit(1)

    live.say("Done", f"outcome: {result.outcome or result.status}   report: {result.report}"
                     + (f"   error: {result.error}" if result.error else ""))
    # ASCII-only JSON: any character in a finding prints on every system and terminal.
    print(json.dumps(result.model_dump(mode="json"), indent=2))
    # 0: ready. 2: finished, but blocked, without changes, or with items for a person.
    # 1: a stage failed, or the run could not start.
    if result.status != "completed":
        sys.exit(1)
    sys.exit(0 if result.outcome == "ready" else 2)
