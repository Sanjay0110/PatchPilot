"""Command-line entry for the orchestrator.

  uv run --env-file .env python -m orchestrator --repo https://github.com/owner/repo "your request"

Options:
  --scope NAME     run exactly this scope instead of letting the LLM decide
  --branch NAME    the branch to review, or the work branch to write to
  --issue N        an issue number the request is about
  --allow-write    let the run change the repository (commit to a work branch, open a pull request)
  --max-rework N   most rework rounds when review or security block (default 2; 0 turns it off)

Every run writes a report to runs/<started>-<run id>/ (report.md to read, report.json in full),
also when it fails. See orchestrator/report.py.

Exit codes: 0 ready; 2 blocked, no changes, or needs attention (see `pending`); 1 failed or error.
"""

import argparse
import asyncio
import logging
import sys

from common import trace
from orchestrator.scope import STAGES, Scope
from orchestrator.workflows import run_pipeline

log = logging.getLogger("orchestrator")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="orchestrator")
    parser.add_argument("request", nargs="+", help="what you want done")
    parser.add_argument("--repo", required=True, help="the repository: a GitHub link or owner/repo")
    parser.add_argument(
        "--scope",
        choices=[scope.value for scope in STAGES],
        help="run exactly this scope instead of letting the LLM decide",
    )
    parser.add_argument("--branch", help="the branch to review, or the work branch to write to")
    parser.add_argument("--issue", type=int, help="an issue number the request is about")
    parser.add_argument("--allow-write", action="store_true", help="let the run change the repository")
    parser.add_argument(
        "--max-rework",
        type=int,
        help="most rework rounds when review or security block (default: REWORK_MAX_ROUNDS, or 2; 0 turns it off)",
    )
    args = parser.parse_args()

    trace.setup_logging()
    try:
        result = asyncio.run(
            run_pipeline(
                " ".join(args.request),
                args.repo,
                forced=Scope(args.scope) if args.scope else None,
                branch=args.branch,
                issue=args.issue,
                allow_write=args.allow_write,
                max_rework=args.max_rework,
            )
        )
    except (ValueError, RuntimeError) as err:  # bad request, missing setting, agent down
        log.error("%s", err)
        sys.exit(1)
    except Exception:
        log.exception("workflow failed")
        sys.exit(1)

    print(result.model_dump_json(indent=2))
    # 0: ready. 2: finished, but blocked, without changes, or with items for a person.
    # 1: a stage failed, or the run could not start.
    if result.status != "completed":
        sys.exit(1)
    sys.exit(0 if result.outcome == "ready" else 2)