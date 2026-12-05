"""Integration and release agent: the work.

  1. check the work branch really has changes
  2. security gate, decided in code: any critical or high finding blocks the release
  3. LLM call: write the pull request title and description
  4. open the pull request

The readiness verdict is set by this code from facts, not by the model.
"""

import json

from pydantic import ValidationError

from common import github, llm
from common.stage import DATA_RULE, parse_input
from schemas.common import AgentStatus, Severity, StageInput
from schemas.integration_release import (
    CheckResult,
    IntegrationReleaseReport,
    PullRequest,
    ReleaseDraft,
    ReleaseReadiness,
)
from schemas.security import SecurityAssessment

from .prompts import SYSTEM_PROMPT

PR_RULE = """Write only the pull request title, its description, and a short integration summary.
Describe what the diff really changes. Do not claim that tests or CI passed."""

BLOCKING = (Severity.CRITICAL, Severity.HIGH)


def security_gate(stage_input: StageInput) -> CheckResult:
    """Pass or fail from the security report. The report came from another agent, so check it."""
    if stage_input.previous_stage != "security":
        return CheckResult(name="security", status="not_available", details="No security report reached this stage.")
    try:
        report = SecurityAssessment.model_validate(stage_input.previous_result)
    except ValidationError:
        return CheckResult(name="security", status="not_available", details="The security report could not be read.")
    blocking = [f for f in report.findings if f.severity in BLOCKING]
    if blocking:
        return CheckResult(name="security", status="failed", details=f"{len(blocking)} critical or high finding(s)")
    return CheckResult(
        name="security", status="passed", details=f"{len(report.findings)} finding(s), none critical or high"
    )


async def run(task: str) -> IntegrationReleaseReport:
    stage_input = parse_input(task)
    repo, branch = stage_input.repo, stage_input.branch
    if not branch:
        raise RuntimeError("no work branch was given")
    github.check_branch(branch, writing=True)

    base = await github.get_default_branch(repo)
    diff = await github.get_diff(repo, base, branch)
    gate = security_gate(stage_input)
    facts = dict(
        status=AgentStatus.COMPLETED,
        repository=repo,
        source_branch=branch,
        target_branch=base,
        changeset_valid=bool(diff.strip()),
        review_gate=CheckResult(
            name="code review",
            status="not_available",
            details="This stage receives only the report of the stage before it.",
        ),
        security_gate=gate,
        limitations=["CI results were not read.", "Tests were not run by PatchPilot."],
    )

    if not diff.strip():
        return IntegrationReleaseReport(
            **facts,
            integration_summary="The work branch has no changes, so no pull request was opened.",
            readiness=ReleaseReadiness.NOT_READY,
            readiness_reasons=["The work branch has no changes."],
        )
    if gate.status == "failed":
        return IntegrationReleaseReport(
            **facts,
            integration_summary="The security gate failed, so no pull request was opened.",
            readiness=ReleaseReadiness.BLOCKED,
            readiness_reasons=[gate.details or "security gate failed"],
            pending_actions=["Fix the critical and high security findings, then run again."],
        )

    material = {"request": stage_input.request, "repository": repo, "diff": diff}
    draft = await llm.call_llm(
        f"{SYSTEM_PROMPT}\n\n{DATA_RULE}\n\n{PR_RULE}", json.dumps(material), ReleaseDraft
    )
    title = draft.pr_title.strip()[:200] or f"PatchPilot: {branch}"
    pr = await github.open_pull_request(
        repo, branch, base, title, draft.pr_description[: github.MAX_TEXT_CHARS]
    )
    opened = "opened" if pr["created"] else "found the already open"
    return IntegrationReleaseReport(
        **facts,
        integration_summary=draft.integration_summary,
        git_operations=[f"{opened} pull request #{pr['number']} from {branch} into {base}"],
        pull_request=PullRequest(created=pr["created"], number=pr["number"], url=pr["url"], title=title),
        readiness=ReleaseReadiness.READY_WITH_WARNINGS,
        readiness_reasons=["A pull request is open.", "Tests and CI were not checked."],
        pending_actions=["Review the pull request.", "Check CI on the pull request before merging."],
    )