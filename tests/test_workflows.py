"""The pipeline (orchestrator/workflows.py, orchestrator/state.py) with the agents faked.

discover() and ask_agent() are replaced: each stage answers from its own scripted list, and every
input it received is kept, so a test can check what each stage was given and in which order.
The start-of-run checks (orchestrator/preflight.py) are switched off; run reports go to a
temporary folder.
"""

import asyncio
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from a2a.types import AgentCard
from pydantic import BaseModel

from orchestrator import live, preflight, workflows
from orchestrator.client import AgentError
from orchestrator.scope import STAGES, Scope
from orchestrator.state import LoopState
from schemas.analysis_planning import ImplementationPlan
from schemas.code_review import CodeReviewReport
from schemas.common import MAX_AGENT_INPUT_CHARS, GateFinding, ReworkRequest, StageInput
from schemas.development_testing import DevelopmentResult
from schemas.integration_release import IntegrationReleaseReport
from schemas.run_report import RunReport
from schemas.security import SecurityAssessment

TOKEN = "workflow-test-" + "t" * 40


def setUpModule():
    logging.disable(logging.CRITICAL)  # failed stages log errors on purpose


def tearDownModule():
    logging.disable(logging.NOTSET)


# ---------- What the fake agents answer ----------

def finding(fid: str, severity: str, title: str = "weak check") -> dict:
    return {"id": fid, "severity": severity, "category": "c", "title": title, "description": "d", "file": "app.py"}


def plan(status: str = "COMPLETED", questions: tuple[str, ...] = ()) -> ImplementationPlan:
    return ImplementationPlan(
        status=status, task_summary="t", repository_summary="r", selected_approach="a",
        implementation_plan=[{"step": 1, "description": "check the password safely", "files": ["app.py"]}],
        open_questions=list(questions),
    )


def dev(head: str = "c1", status: str = "COMPLETED", files: tuple[str, ...] = ("app.py",),
        unresolved: tuple[str, ...] = ()) -> DevelopmentResult:
    return DevelopmentResult(status=status, implementation_summary="changed the check", files_modified=list(files),
                             head_commit=head, unresolved_items=list(unresolved))


def review(*findings: dict, decision: str = "APPROVED", earlier: tuple = (), status: str = "COMPLETED") -> CodeReviewReport:
    return CodeReviewReport(
        status=status, review_scope="app.py", summary="review summary", decision=decision, findings=list(findings),
        earlier_findings_status=[{"id": i, "status": s} for i, s in earlier],
    )


def security(*findings: dict, earlier: tuple = (), status: str = "COMPLETED") -> SecurityAssessment:
    return SecurityAssessment(
        status=status, assessment_scope="app.py", summary="security summary", overall_risk="low",
        findings=list(findings), earlier_findings_status=[{"id": i, "status": s} for i, s in earlier],
    )


def release(readiness: str = "READY", status: str = "COMPLETED", changeset_valid: bool = True) -> IntegrationReleaseReport:
    return IntegrationReleaseReport(
        status=status, integration_summary="released", repository="demo/app", changeset_valid=changeset_valid,
        review_gate={"name": "code review", "status": "passed"},
        security_gate={"name": "security", "status": "passed"}, readiness=readiness,
        pull_request={"created": True, "number": 7, "url": "https://github.com/demo/app/pull/7"},
    )


def dumped(report: BaseModel) -> dict:
    return report.model_dump(mode="json")


class FakeAgents:
    """Stands in for ask_agent: each stage answers from its own list, in order."""

    def __init__(self, **script) -> None:
        self.script = {stage: list(answers) for stage, answers in script.items()}
        self.calls: list[tuple[str, StageInput]] = []

    async def __call__(self, http, card, text, schema, run_id=None, on_progress=None):
        stage = card.name
        self.calls.append((stage, StageInput.model_validate_json(text)))
        answer = self.script[stage].pop(0)
        if isinstance(answer, BaseException):
            raise answer
        if not isinstance(answer, schema):
            raise AssertionError(f"{stage} must answer with {schema.__name__}")
        return answer, [{"kind": "fake_step", "stage": stage}]

    def stages(self) -> list[str]:
        return [stage for stage, _ in self.calls]

    def inputs(self, stage: str) -> list[StageInput]:
        return [given for name, given in self.calls if name == stage]


def cards(http, names):
    return {name: AgentCard(name=name) for name in names}


class PipelineTest(unittest.TestCase):
    """A temporary runs folder, a quiet live view, no start-of-run checks, agents faked."""

    def setUp(self) -> None:
        runs = tempfile.TemporaryDirectory()
        self.addCleanup(runs.cleanup)
        self.runs = Path(runs.name)
        self.discover = mock.AsyncMock(side_effect=cards)
        for patch in (
            mock.patch.dict(os.environ, {"A2A_SERVICE_TOKEN": TOKEN, "PATCHPILOT_RUNS_DIR": runs.name}, clear=True),
            mock.patch.object(preflight, "check_settings"),
            mock.patch.object(preflight, "check_model_names", mock.AsyncMock()),
            mock.patch.object(preflight, "check_agents"),
            mock.patch.object(workflows, "discover", self.discover),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        live.enable(False)
        self.addCleanup(live.enable, True)

    def agents(self, **script) -> FakeAgents:
        fake = FakeAgents(**script)
        patch = mock.patch.object(workflows, "ask_agent", mock.AsyncMock(side_effect=fake.__call__))
        patch.start()
        self.addCleanup(patch.stop)
        return fake

    def start(self, scope: Scope | None, request: str = "Fix the login check", repo: str = "demo/app", **kwargs):
        return asyncio.run(workflows.run_pipeline(request, repo, forced=scope, **kwargs))

    def reports(self) -> list[RunReport]:
        return [RunReport.model_validate_json(p.read_text(encoding="utf-8")) for p in sorted(self.runs.glob("*/report.json"))]

    def saved(self) -> RunReport:
        reports = self.reports()
        self.assertEqual(len(reports), 1, "exactly one run report is written")
        return reports[0]


ANSWERS = {
    "analysis_planning": plan,
    "development_testing": dev,
    "code_review": review,
    "security": security,
    "integration_release": release,
}


# ---------- Scopes ----------

class ReadOnlyScopes(PipelineTest):
    def test_each_read_only_scope_runs_exactly_its_stages_in_order(self):
        for scope in (Scope.PLAN, Scope.CODE_REVIEW, Scope.SECURITY, Scope.REVIEW_AND_SECURITY):
            with self.subTest(scope=scope.value):
                answers = {name: ANSWERS[name]() for name in STAGES[scope]}
                fake = self.agents(**{name: [answer] for name, answer in answers.items()})
                result = self.start(scope)
                self.assertEqual(fake.stages(), STAGES[scope])
                self.assertEqual((result.status, result.scope, result.branch), ("completed", scope.value, None))
                self.assertEqual(list(result.results), STAGES[scope])
                self.assertEqual(self.discover.await_args.args[1], STAGES[scope])

    def test_each_stage_gets_the_previous_stages_report_only(self):
        first, second = review(finding("F1", "low")), security()
        fake = self.agents(code_review=[first], security=[second])
        self.start(Scope.REVIEW_AND_SECURITY, issue=12)
        given_review, given_security = fake.inputs("code_review")[0], fake.inputs("security")[0]
        self.assertIsNone(given_review.previous_stage)
        self.assertIsNone(given_review.previous_result)
        self.assertEqual(given_security.previous_stage, "code_review")
        self.assertEqual(given_security.previous_result, dumped(first))
        for given in (given_review, given_security):
            self.assertEqual((given.request, given.repo, given.issue), ("Fix the login check", "demo/app", 12))
            # Read-only scopes never get gates, rework, earlier findings or a head to keep.
            self.assertIsNone(given.gates)
            self.assertIsNone(given.rework)
            self.assertIsNone(given.earlier_findings)
            self.assertIsNone(given.expected_head)
        # The report records who received whose report, without copying the report again.
        stages = self.saved().stages
        self.assertEqual([s.received_report_of for s in stages], [None, "code_review"])
        self.assertNotIn("previous_result", stages[1].received)

    def test_a_given_branch_is_passed_to_every_read_only_stage(self):
        fake = self.agents(code_review=[review()], security=[security()])
        result = self.start(Scope.REVIEW_AND_SECURITY, branch="feature/login")
        self.assertEqual(result.branch, "feature/login")
        self.assertEqual({i.branch for _, i in fake.calls}, {"feature/login"})

    def test_a_repository_link_becomes_owner_and_repo(self):
        fake = self.agents(code_review=[review()])
        result = self.start(Scope.CODE_REVIEW, repo="https://github.com/demo/app.git")
        self.assertEqual(result.repo, "demo/app")
        self.assertEqual(fake.inputs("code_review")[0].repo, "demo/app")


class WritingScopes(PipelineTest):
    def test_writing_scopes_are_refused_without_allow_write(self):
        for scope in (Scope.PLAN_DEVELOP, Scope.FULL):
            with self.subTest(scope=scope.value):
                fake = self.agents()
                with self.assertRaises(ValueError) as caught:
                    self.start(scope)
                self.assertIn("allow it with --allow-write", str(caught.exception))
                self.assertEqual(fake.calls, [])
                self.discover.assert_not_awaited()

    def test_branch_is_refused_with_a_writing_scope(self):
        fake = self.agents()
        with self.assertRaises(ValueError) as caught:
            self.start(Scope.PLAN_DEVELOP, allow_write=True, branch="main")
        self.assertIn("leave out --branch", str(caught.exception))
        self.assertIn("patchpilot/", str(caught.exception))
        self.assertEqual(fake.calls, [])

    def test_a_writing_run_works_on_its_own_branch_named_after_the_run(self):
        fake = self.agents(analysis_planning=[plan()], development_testing=[dev()])
        result = self.start(Scope.PLAN_DEVELOP, allow_write=True)
        self.assertEqual(result.branch, f"patchpilot/{result.run_id}")
        self.assertEqual({i.branch for _, i in fake.calls}, {result.branch})
        self.assertEqual(self.saved().branch, result.branch)
        # The first write has no earlier commit to expect.
        self.assertIsNone(fake.inputs("development_testing")[0].expected_head)

    def test_the_branch_prefix_can_be_configured(self):
        with mock.patch.dict(os.environ, {"GITHUB_BRANCH_PREFIX": "bots/"}):
            self.assertEqual(workflows.new_branch_name("3f9a1c2e"), "bots/3f9a1c2e")
        self.assertEqual(workflows.new_branch_name("3f9a1c2e"), "patchpilot/3f9a1c2e")


# ---------- The rework loop ----------

class ReworkLoop(PipelineTest):
    F1 = "R0-code_review-F1"
    S1 = "R0-security-S1"

    def test_blocking_findings_send_work_back_to_development(self):
        first_plan = plan()
        fake = self.agents(
            analysis_planning=[first_plan],
            development_testing=[dev("c1"), dev("c2", files=("app.py", "auth.py"))],
            code_review=[review(finding("F1", "high"), decision="CHANGES_REQUESTED"),
                         review(earlier=((self.F1, "resolved"),))],
            security=[security(finding("S1", "medium")), security(earlier=((self.S1, "still_open"),))],
            integration_release=[release()],
        )
        result = self.start(Scope.FULL, allow_write=True)
        self.assertEqual(fake.stages(), ["analysis_planning", "development_testing", "code_review", "security",
                                         "development_testing", "code_review", "security", "integration_release"])
        self.assertEqual((result.status, result.rework_rounds), ("completed", 1))

        # Every stage after planning gets the task brief, in every round; planning does not.
        self.assertIsNone(fake.inputs("analysis_planning")[0].brief)
        for name in ("development_testing", "code_review", "security", "integration_release"):
            for received in fake.inputs(name):
                self.assertEqual(received.brief, {"goal": "t", "approach": "a", "files_to_change": ["app.py"]}, name)

        first_dev, second_dev = fake.inputs("development_testing")
        self.assertIsNone(first_dev.rework)
        rework = second_dev.rework
        self.assertEqual((rework.round, rework.max_rounds), (1, 2))
        self.assertEqual([f.id for f in rework.findings], [self.F1, self.S1])  # blocking first, then the rest
        self.assertTrue(rework.findings[0].blocking)
        self.assertFalse(rework.findings[1].blocking)
        self.assertEqual(rework.plan, dumped(first_plan))
        self.assertEqual(rework.changed_files, ["app.py"])
        self.assertEqual(second_dev.expected_head, "c1")  # the commit the first round wrote

        # Review and security re-check their own earlier open findings in the rework round only.
        first_review, second_review = fake.inputs("code_review")
        self.assertIsNone(first_review.earlier_findings)
        self.assertEqual([f.id for f in second_review.earlier_findings], [self.F1])
        self.assertEqual(second_review.previous_stage, "development_testing")
        self.assertEqual([f.id for f in fake.inputs("security")[1].earlier_findings], [self.S1])

        # Release gets the gates over every round, and the last commit.
        given = fake.inputs("integration_release")[0]
        self.assertTrue(given.gates.passed)
        self.assertEqual([f.id for f in given.gates.resolved], [self.F1])
        self.assertEqual([f.id for f in given.gates.open], [self.S1])
        self.assertEqual(given.expected_head, "c2")
        # Only release gets the gates.
        self.assertTrue(all(i.gates is None for s, i in fake.calls if s != "integration_release"))
        # The open finding that does not block is left for a person.
        self.assertEqual(result.outcome, "needs_attention")
        self.assertIn("[security] medium: weak check (app.py)", result.pending)

        saved = self.saved()
        self.assertEqual(saved.rework_rounds, 1)
        ran = [(s.stage, s.round) for s in saved.stages if s.status != "not_run"]
        self.assertEqual(ran, [
            ("analysis_planning", 0), ("development_testing", 0), ("code_review", 0), ("security", 0),
            ("development_testing", 1), ("code_review", 1), ("security", 1), ("integration_release", 1)])

    def test_a_completed_run_with_rework_lists_no_stage_as_not_run(self):
        # Fixed (was a bug): RunRecorder._stage (orchestrator/report.py:96-105) reuses a waiting record only for the
        # same round. The release record planned in round 0 is never used when release runs in a
        # rework round, so a finished run keeps "integration_release (not_run)" in report.json and
        # report.md says "Not run, because an earlier stage did not complete".
        self.agents(
            analysis_planning=[plan()], development_testing=[dev("c1"), dev("c2")],
            code_review=[review(finding("F1", "high")), review(earlier=((self.F1, "resolved"),))],
            security=[security(), security()], integration_release=[release()],
        )
        result = self.start(Scope.FULL, allow_write=True)
        self.assertEqual(result.outcome, "ready")
        self.assertEqual([s.stage for s in self.saved().stages if s.status == "not_run"], [])

    def test_rework_stops_after_max_rounds_and_release_is_blocked_by_the_gates(self):
        still_open = review(decision="CHANGES_REQUESTED", earlier=((self.F1, "still_open"),))
        fake = self.agents(
            analysis_planning=[plan()],
            development_testing=[dev("c1"), dev("c2")],
            code_review=[review(finding("F1", "critical"), decision="CHANGES_REQUESTED"), still_open],
            security=[security(), security()],
            integration_release=[release(readiness="BLOCKED", status="BLOCKED")],
        )
        result = self.start(Scope.FULL, allow_write=True, max_rework=1)
        self.assertEqual(fake.stages().count("development_testing"), 2)
        self.assertEqual(result.rework_rounds, 1)
        gates = fake.inputs("integration_release")[0].gates
        self.assertFalse(gates.passed)
        self.assertEqual([f.id for f in gates.blocking], [self.F1])
        self.assertEqual((result.status, result.outcome, result.blocked_stage),
                         ("completed", "blocked", "integration_release"))
        self.assertIn("[code_review] critical: weak check (app.py) (blocking)", result.pending)

    def test_the_default_is_two_rounds(self):
        still_open = review(decision="CHANGES_REQUESTED", earlier=((self.F1, "still_open"),))
        fake = self.agents(
            analysis_planning=[plan()],
            development_testing=[dev("c1"), dev("c2"), dev("c3")],
            code_review=[review(finding("F1", "high")), still_open, still_open],
            security=[security()] * 3,
            integration_release=[release(readiness="BLOCKED", status="BLOCKED")],
        )
        result = self.start(Scope.FULL, allow_write=True)
        self.assertEqual(fake.stages().count("development_testing"), 3)
        self.assertEqual(result.rework_rounds, 2)
        self.assertEqual([i.rework.round for i in fake.inputs("development_testing")[1:]], [1, 2])
        self.assertEqual({i.rework.max_rounds for i in fake.inputs("development_testing")[1:]}, {2})

    def test_rounds_come_from_the_environment_and_zero_turns_the_loop_off(self):
        with mock.patch.dict(os.environ, {"REWORK_MAX_ROUNDS": "0"}):
            fake = self.agents(
                analysis_planning=[plan()], development_testing=[dev()],
                code_review=[review(finding("F1", "high"))], security=[security()],
                integration_release=[release(readiness="BLOCKED", status="BLOCKED")],
            )
            result = self.start(Scope.FULL, allow_write=True)
        self.assertEqual(fake.stages().count("development_testing"), 1)
        self.assertEqual(result.rework_rounds, 0)
        self.assertFalse(fake.inputs("integration_release")[0].gates.passed)

    def test_findings_that_do_not_block_go_straight_to_release(self):
        fake = self.agents(
            analysis_planning=[plan()], development_testing=[dev()],
            code_review=[review(finding("F1", "medium"), decision="CHANGES_REQUESTED")],
            security=[security(finding("S1", "low"))], integration_release=[release()],
        )
        result = self.start(Scope.FULL, allow_write=True)
        self.assertEqual(fake.stages().count("development_testing"), 1)
        gates = fake.inputs("integration_release")[0].gates
        self.assertTrue(gates.passed)
        self.assertEqual(sorted(f.id for f in gates.open), [self.F1, self.S1])
        self.assertEqual(result.outcome, "needs_attention")

    def test_a_review_decision_of_blocked_fails_the_gate_without_findings(self):
        fake = self.agents(
            analysis_planning=[plan()], development_testing=[dev("c1"), dev("c2")],
            code_review=[review(decision="BLOCKED"), review()],
            security=[security(), security()], integration_release=[release()],
        )
        result = self.start(Scope.FULL, allow_write=True, max_rework=1)
        self.assertEqual(fake.stages().count("development_testing"), 2)
        self.assertEqual(fake.inputs("development_testing")[1].rework.findings, [])
        self.assertEqual(result.outcome, "ready")

    def test_a_negative_max_rework_is_refused(self):
        self.agents()
        with self.assertRaises(ValueError):
            self.start(Scope.FULL, allow_write=True, max_rework=-1)

    def test_a_refused_max_rework_still_writes_a_report(self):
        # Fixed (was a bug): run_pipeline (orchestrator/workflows.py:245) checks max_rework before the RunRecorder
        # exists, so a bad --max-rework or REWORK_MAX_ROUNDS stops the run without a run report,
        # although its docstring says the report is written "also when the run ... cannot start".
        self.agents()
        with self.assertRaises(ValueError):
            self.start(Scope.FULL, allow_write=True, max_rework=-1)
        self.assertEqual(len(self.reports()), 1)


# ---------- Failures, blocks and outcomes ----------

class StoppedRuns(PipelineTest):
    def test_a_failed_stage_stops_the_run(self):
        fake = self.agents(code_review=[AgentError("agent timed out", steps=[{"kind": "llm", "error": "timeout"}])],
                           security=[security()])
        result = self.start(Scope.REVIEW_AND_SECURITY)
        self.assertEqual(fake.stages(), ["code_review"])
        self.assertEqual((result.status, result.failed_stage, result.error), ("failed", "code_review", "agent timed out"))
        self.assertIsNone(result.outcome)
        self.assertEqual(result.results, {})
        saved = self.saved()
        self.assertEqual(saved.status, "failed")
        self.assertEqual([s.status for s in saved.stages], ["failed", "not_run"])
        self.assertEqual(saved.stages[0].steps, [{"kind": "llm", "error": "timeout"}])
        self.assertTrue(Path(result.report, "report.md").is_file())

    def test_an_agent_that_reports_failed_stops_the_run_and_keeps_its_report(self):
        failed = dev(status="FAILED", unresolved=("refused .github/workflows/ci.yml", "b", "c", "d"))
        fake = self.agents(analysis_planning=[plan()], development_testing=[failed])
        result = self.start(Scope.PLAN_DEVELOP, allow_write=True)
        self.assertEqual(fake.stages(), ["analysis_planning", "development_testing"])
        self.assertEqual((result.status, result.failed_stage), ("failed", "development_testing"))
        self.assertEqual(result.error, "agent reported FAILED: changed the check refused .github/workflows/ci.yml b c")
        self.assertEqual(result.results["development_testing"]["status"], "FAILED")

    def test_a_blocked_stage_stops_the_run_on_purpose(self):
        fake = self.agents(analysis_planning=[plan(status="BLOCKED")], development_testing=[dev()])
        result = self.start(Scope.PLAN_DEVELOP, allow_write=True)
        self.assertEqual(fake.stages(), ["analysis_planning"])
        self.assertEqual((result.status, result.outcome, result.blocked_stage, result.failed_stage),
                         ("completed", "blocked", "analysis_planning", None))
        self.assertEqual(self.saved().stages[1].status, "not_run")

    def test_outcomes(self):
        cases = [
            ("ready", Scope.PLAN, {"analysis_planning": [plan()]}),
            ("needs_attention", Scope.PLAN, {"analysis_planning": [plan(questions=("which database?",))]}),
            ("needs_attention", Scope.CODE_REVIEW, {"code_review": [review(finding("F1", "low"))]}),
        ]
        for expected, scope, script in cases:
            with self.subTest(expected=expected, scope=scope.value):
                self.agents(**script)
                result = self.start(scope)
                self.assertEqual((result.status, result.outcome), ("completed", expected))
                if expected == "needs_attention" and scope == Scope.PLAN:
                    self.assertEqual(result.pending, ["[analysis_planning] which database?"])

    def test_a_high_security_finding_in_a_read_only_scope_needs_attention(self):
        # The gates only stop a run through a stage; a security scope has no release to block.
        self.agents(security=[security(finding("S1", "high"))])
        result = self.start(Scope.SECURITY)
        self.assertEqual(result.outcome, "needs_attention")
        self.assertIn("[security] high: weak check (app.py) (blocking)", result.pending)

    def test_a_release_without_changes(self):
        self.agents(analysis_planning=[plan()], development_testing=[dev()], code_review=[review()],
                    security=[security()], integration_release=[release(changeset_valid=False)])
        result = self.start(Scope.FULL, allow_write=True)
        self.assertEqual(result.outcome, "no_changes")


class ReportAlwaysWritten(PipelineTest):
    def refused(self, error: type[Exception], **kwargs) -> RunReport:
        with self.assertRaises(error) as caught:
            self.start(**kwargs)
        saved = self.saved()
        self.assertEqual(saved.status, "error")
        self.assertEqual(saved.error, str(caught.exception))
        return saved

    def test_an_empty_or_too_long_request(self):
        self.agents()
        saved = self.refused(ValueError, scope=Scope.PLAN, request="   ")
        self.assertEqual(saved.error, "Request is empty or too long")
        self.assertEqual(saved.stages, [])

    def test_a_request_that_is_too_long(self):
        self.agents()
        self.refused(ValueError, scope=Scope.PLAN, request="x" * (MAX_AGENT_INPUT_CHARS + 1))

    def test_a_repository_on_another_host(self):
        self.agents()
        self.refused(ValueError, scope=Scope.PLAN, repo="https://gitlab.com/demo/app")

    def test_an_issue_number_below_one(self):
        self.agents()
        self.refused(ValueError, scope=Scope.PLAN, issue=0)

    def test_a_writing_scope_without_allow_write(self):
        self.agents()
        self.refused(ValueError, scope=Scope.FULL)

    def test_agents_that_are_down(self):
        self.agents()
        self.discover.side_effect = RuntimeError("Agents not available: security")
        saved = self.refused(RuntimeError, scope=Scope.REVIEW_AND_SECURITY)
        self.assertEqual(saved.scope, "review_and_security")
        self.assertEqual([s.status for s in saved.stages], ["not_run", "not_run"])

    def test_a_missing_service_token(self):
        self.agents()
        with mock.patch.dict(os.environ, {"A2A_SERVICE_TOKEN": ""}):
            saved = self.refused(RuntimeError, scope=Scope.PLAN)
        self.assertIn("A2A_SERVICE_TOKEN", saved.error)

    def test_a_run_that_stops_unexpectedly(self):
        self.agents(code_review=[KeyError("bug")])
        with self.assertRaises(KeyError):
            self.start(Scope.CODE_REVIEW)
        saved = self.saved()
        self.assertEqual(saved.status, "error")
        self.assertEqual(saved.error, "the run stopped unexpectedly; see the orchestrator log")


# ---------- Small steps ----------

class SmallSteps(unittest.TestCase):
    def test_check_urls_needs_https_except_on_trusted_hosts(self):
        def check(url: str, trusted: str = "") -> bool:
            agents = {"code_review": workflows.Agent(url, CodeReviewReport)}
            with mock.patch.dict(workflows.AGENTS, agents), \
                    mock.patch.dict(os.environ, {"TRUSTED_HTTP_HOSTS": trusted}, clear=True):
                try:
                    workflows.check_urls(["code_review"])
                    return True
                except RuntimeError as err:
                    self.assertEqual(str(err), "URL for agent code_review must be https")
                    return False

        self.assertTrue(check("https://review.example.com"))
        self.assertTrue(check("http://127.0.0.1:9103"))
        self.assertTrue(check("http://localhost:9103"))
        self.assertTrue(check("http://[::1]:9103"))
        self.assertFalse(check("http://review.example.com"))
        self.assertFalse(check("http://code-review:9103"))
        self.assertTrue(check("http://code-review:9103", trusted="security, code-review"))
        self.assertFalse(check("http://code-review.evil:9103", trusted="code-review"))
        self.assertFalse(check("ftp://127.0.0.1/agent"))
        self.assertFalse(check("127.0.0.1:9103"))

    def test_check_request(self):
        self.assertEqual(workflows.check_request("  review it \n"), "review it")
        self.assertEqual(len(workflows.check_request("x" * MAX_AGENT_INPUT_CHARS)), MAX_AGENT_INPUT_CHARS)
        for bad in ("", " \n\t", "x" * (MAX_AGENT_INPUT_CHARS + 1)):
            with self.assertRaises(ValueError):
                workflows.check_request(bad)

    def test_failed_reason(self):
        self.assertEqual(workflows.failed_reason(security(status="FAILED")),
                         "agent reported FAILED: security summary")
        self.assertEqual(workflows.failed_reason(release(status="FAILED")), "agent reported FAILED: released")
        self.assertEqual(workflows.failed_reason(plan(status="FAILED")), "agent reported FAILED:")
        long = dev(status="FAILED", unresolved=("x" * 500, "y" * 500))
        self.assertEqual(len(workflows.failed_reason(long)), 800)

    def test_describe_input(self):
        base = {"request": "Review the login code", "repo": "demo/app"}
        self.assertEqual(workflows.describe_input(StageInput(**base)), "Review the login code")
        self.assertEqual(
            workflows.describe_input(StageInput(**base, previous_stage="code_review", branch="feature/x")),
            "Review the login code, with the code review report, on branch feature/x",
        )
        earlier = [GateFinding(id="R0-security-S1", stage="security", severity="high", title="t")]
        self.assertEqual(
            workflows.describe_input(StageInput(**base, earlier_findings=earlier, previous_stage="development_testing")),
            "Review the login code, and re-check 1 earlier findings, with the development report",
        )
        rework = ReworkRequest(round=1, max_rounds=2, findings=earlier * 3)
        self.assertEqual(workflows.describe_input(StageInput(**base, rework=rework)),
                         "fix 3 findings (rework round 1 of 2)")
        self.assertEqual(len(workflows.describe_input(StageInput(request="r" * 300, repo="demo/app"))), 80)

    def test_loop_states_do_not_share_their_lists(self):
        one, two = LoopState(), LoopState()
        one.reports["plan"] = {}
        one.changed.append("app.py")
        one.findings["security"] = []
        self.assertEqual((two.reports, two.changed, two.findings), ({}, [], {}))
        self.assertEqual((two.position, two.round_number, two.rounds_allowed, two.rework, two.last_head),
                         (0, 0, 0, None, None))


if __name__ == "__main__":
    unittest.main()
