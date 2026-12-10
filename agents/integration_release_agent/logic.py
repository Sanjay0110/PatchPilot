"""Integration and release agent: the work.

  1. check the work branch really has changes
  2. gates, decided in code (common/gates.py): a critical or high finding from code review or
     security, or a BLOCKED review, blocks the release
  3. LLM call: write the pull request title and description
  4. open the pull request; open findings that did not block, and those fixed during rework,
     are added to its description by code, and so is "Refs #N" for the run's issue

The readiness verdict is set by this code from facts, not by the model.
A PatchPilot pull request never closes an issue by itself: closing keywords the model writes
("Fixes #12") are turned into "Refs #12" (see no_closing_keywords()).
"""


from common import gates, github, llm, trace
from common.github import no_closing_keywords  # also used for commit messages (development)
from common.stage import DATA_RULE, parse_input, read_issue
from schemas.common import AgentStatus, GateSummary, StageInput
from schemas.integration_release import (
    IntegrationReleaseReport,
    PullRequest,
    ReleaseDraft,
    ReleaseReadiness,
)

from .prompts import SYSTEM_PROMPT

PR_RULE = """Write only the pull request title, its description, and a short integration summary.
Describe what the diff really changes. Do not claim that tests or CI passed."""


def diff_stat(diff: str) -> list[dict]:
    """Per changed file: lines added and removed."""
    stats: list[dict] = []
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            stats.append({"file": line.split(" b/", 1)[-1], "added": 0, "removed": 0})
        elif stats and line.startswith("+") and not line.startswith("+++"):
            stats[-1]["added"] += 1
        elif stats and line.startswith("-") and not line.startswith("---"):
            stats[-1]["removed"] += 1
    return stats


def pr_material(request: str, repo: str, diff: str, system: str, issue: dict | None = None,
                brief: dict | None = None) -> dict:
    """What the model needs to describe the change. The whole diff when it fits; otherwise the
    changed files with line counts. This stage only writes the pull request text: the review
    and security stages have already examined every line, and the pull request shows them all."""
    about = {"issue": {"number": issue["number"], "title": issue["title"]}} if issue else {}
    material = {"request": request, "repository": repo, **about, "brief": brief, "diff": diff}
    if llm.prompt_chars(system, llm.render(material), ReleaseDraft) <= llm.prompt_limit_chars():
        return material
    stat = diff_stat(diff)
    trace.record("pr_material", diff_chars=len(diff), described_from="changed files with line counts", files=len(stat))
    return {
        "request": request,
        "repository": repo,
        **about,
        "brief": brief,
        "note": "The diff is too large to include. Describe the change from the changed files and line counts.",
        "changed_files": stat,
    }


def gate_summary(stage_input: StageInput) -> GateSummary:
    """The orchestrator passes the gates over all earlier reports. Without them, fall back to
    the security report, when that is the report this stage received."""
    if stage_input.gates is not None:
        return stage_input.gates
    security = stage_input.previous_result if stage_input.previous_stage == "security" else None
    return gates.evaluate(security=security)


async def run(task: str) -> IntegrationReleaseReport:
    stage_input = parse_input(task)
    repo, branch = stage_input.repo, stage_input.branch
    if not branch:
        raise RuntimeError("no work branch was given")
    github.check_branch(branch, writing=True)
    if stage_input.expected_head:  # open a pull request only for the commits PatchPilot wrote
        await github.require_head(repo, branch, stage_input.expected_head)

    base = await github.get_default_branch(repo)
    diff = await github.get_diff(repo, base, branch)
    summary = gate_summary(stage_input)
    review_gate, security_gate = gates.check(summary, "code review"), gates.check(summary, "security")
    facts = dict(
        status=AgentStatus.COMPLETED,
        repository=repo,
        source_branch=branch,
        target_branch=base,
        changeset_valid=bool(diff.strip()),
        review_gate=review_gate,
        security_gate=security_gate,
        limitations=["CI results were not read.", "Tests were not run by PatchPilot."],
    )

    if not diff.strip():
        return IntegrationReleaseReport(
            **facts,
            integration_summary="The work branch has no changes, so no pull request was opened.",
            readiness=ReleaseReadiness.NOT_READY,
            readiness_reasons=["The work branch has no changes."],
        )
    if not summary.passed:
        failed = [c for c in summary.checks if c.status == "failed"]
        return IntegrationReleaseReport(
            **{**facts, "status": AgentStatus.BLOCKED},
            integration_summary="A gate failed, so no pull request was opened.",
            readiness=ReleaseReadiness.BLOCKED,
            readiness_reasons=[f"{c.name}: {c.details}" for c in failed],
            pending_actions=[f"Fix {gates.describe(f)}" for f in summary.blocking]
            or ["Fix what the failed gate reports, then run again."],
        )

    issue = await read_issue(stage_input)
    system = f"{SYSTEM_PROMPT}\n\n{DATA_RULE}\n\n{PR_RULE}"
    material = pr_material(stage_input.request, repo, diff, system, issue, stage_input.brief)
    draft = await llm.call_llm(system, llm.render(material), ReleaseDraft)
    title = no_closing_keywords(draft.pr_title).strip()[:200] or f"PatchPilot: {branch}"
    issue_note = f"Refs #{issue['number']}\n\n" if issue else ""
    findings_note = findings_section(summary)
    room = github.MAX_TEXT_CHARS - len(issue_note) - len(findings_note)
    if room < MIN_DESCRIPTION_CHARS:  # very many findings: keep the description, shorten the list
        findings_note = _cut_findings(findings_note, github.MAX_TEXT_CHARS - len(issue_note) - MIN_DESCRIPTION_CHARS)
        room = github.MAX_TEXT_CHARS - len(issue_note) - len(findings_note)
    description = issue_note + no_closing_keywords(draft.pr_description)[:room] + findings_note
    pr = await github.open_pull_request(repo, branch, base, title, description)
    return IntegrationReleaseReport(
        **facts,
        integration_summary=draft.integration_summary,
        git_operations=[f"opened pull request #{pr['number']} from {branch} into {base}"],
        pull_request=PullRequest(created=pr["created"], number=pr["number"], url=pr["url"], title=title),
        readiness=ReleaseReadiness.READY_WITH_WARNINGS,
        readiness_reasons=["A pull request is open.", "Tests and CI were not checked."]
        + [f"{c.name}: {c.details}" for c in summary.checks if c.status == "warning"]
        + ([f"{len(summary.open)} open finding(s), none blocking, are listed on the pull request."] if summary.open else []),
        pending_actions=["Review the pull request.", "Check CI on the pull request before merging."]
        + ([f"Look at {gates.describe(f)}" for f in summary.open]),
    )


MIN_DESCRIPTION_CHARS = 4_000  # the model's own description always keeps at least this much room
MORE_FINDINGS = "\n- …and more: see the PatchPilot run report for every finding."


def _cut_findings(section: str, limit: int) -> str:
    """The findings section cut at a whole line to fit `limit`, with a note that more exist."""
    if len(section) <= limit:
        return section
    cut = section.rfind("\n", 0, max(0, limit - len(MORE_FINDINGS)))
    return section[: max(cut, 0)] + MORE_FINDINGS


def findings_section(summary: GateSummary) -> str:
    """Markdown added to the pull request description by code, so the model cannot leave it out:
    the open findings that did not block, and the ones fixed during rework."""
    parts = []
    if summary.open:
        parts.append("### Open findings (not blocking)\n\nReviewed by PatchPilot; please look at these before merging.\n\n"
                     + "\n".join(f"- {_md(gates.describe(f))}" for f in summary.open))
    if summary.resolved:
        parts.append("### Fixed during review rounds\n\n" + "\n".join(f"- {_md(gates.describe(f))}" for f in summary.resolved))
    return ("\n\n---\n\n" + "\n\n".join(parts)) if parts else ""


def _md(text: str) -> str:
    """Finding text comes from the model: keep it on one line and render it as plain text."""
    return "`" + " ".join(text.split()).replace("`", "'")[:300] + "`"