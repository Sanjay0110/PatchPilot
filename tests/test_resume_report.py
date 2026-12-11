"""The run report (orchestrator/report.py) and --resume (orchestrator/resume.py).

The end-to-end resumes drive orchestrator/workflows.py with the agents faked, as in
tests/test_workflows.py.
"""

import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from orchestrator import report, resume, workflows
from orchestrator.client import AgentError
from orchestrator.report import RunRecorder
from orchestrator.scope import REWORK, STAGES, Scope
from schemas.common import GateFinding, GateSummary
from schemas.run_report import RunReport, StageRecord
from tests import test_workflows as tw
from tests.fakes import base_env

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
RUN_ID = "a1b2c3d4"
FULL, RULE = STAGES[Scope.FULL], REWORK[Scope.FULL]
F1 = GateFinding(id="R0-code_review-F1", stage="code_review", severity="high", title="weak check", file="app.py",
                 blocking=True)


def setUpModule():
    tw.setUpModule()


def tearDownModule():
    tw.tearDownModule()


def dumped(model) -> dict:
    return model.model_dump(mode="json")


def record(stage: str, status: str = "completed", report_: dict | None = None, round_: int = 0, attempt: int = 1,
           steps: list[dict] | None = None, started: bool = True) -> StageRecord:
    if report_ is None and status == "completed":
        report_ = dumped(tw.ANSWERS[stage]())
    return StageRecord(stage=stage, status=status, round=round_, attempt=attempt, report=report_, steps=steps or [],
                       started_at=NOW if started else None)


def saved_run(stages: list[StageRecord], status: str = "failed", scope: str = "full", **extra) -> RunReport:
    return RunReport(run_id=RUN_ID, status=status, started_at=NOW, request="Fix the login check",
                     repo_link="demo/app", repo="demo/app", scope=scope, branch=f"patchpilot/{RUN_ID}",
                     stages=stages, **extra)


# ---------- The report ----------

class Report(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        env = mock.patch.dict(os.environ, {"PATCHPILOT_RUNS_DIR": folder.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def recorded(self, request: str = "Review the login code") -> RunReport:
        recorder = RunRecorder(request, "https://github.com/demo/app", None, 12, False)
        recorder.planned("demo/app", "review_and_security", ["code_review", "security"], None)
        recorder.stage_started("code_review", received={"request": request}, received_report_of=None)
        recorder.stage_finished("code_review", "completed", dumped(tw.review(tw.finding("F1", "high"))), None,
                                [{"at": "2026-12-01T10:00:01.000+00:00", "kind": "progress", "text": "reading"}])
        recorder.stage_started("security", received={"request": request}, received_report_of="code_review")
        recorder.stage_finished("security", "failed", None, "agent timed out", [])
        return recorder.finish([{"at": "2026-12-01T10:00:00.000+00:00", "kind": "scope", "scope": "x"}])

    def test_save_and_load_round_trip(self):
        run = self.recorded()
        folder = report.save(run)
        self.assertEqual(folder.parent, self.root)
        self.assertEqual(folder.name, f"{run.started_at:%Y%m%d-%H%M%S}-{run.run_id}")
        self.assertEqual(RunReport.model_validate_json((folder / "report.json").read_text(encoding="utf-8")), run)
        loaded, where = resume.load(run.run_id)
        self.assertEqual((loaded, where), (run, folder))
        self.assertEqual((run.status, run.failed_stage, run.error), ("failed", "security", "agent timed out"))

    def test_a_report_that_cannot_be_written_does_not_fail_the_run(self):
        blocker = self.root / "a-file"
        blocker.write_text("", encoding="utf-8")
        self.assertIsNone(report.save(self.recorded(), root=blocker))

    def test_markdown_basics(self):
        run = self.recorded()
        text = (report.save(run) / "report.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith(f"# PatchPilot run {run.run_id}\n"))
        for expected in ("| Status | failed |", "| Repository | demo/app |", "| Issue | #12 |",
                         "| Writing allowed | no |", "| Stopped | security: agent timed out |",
                         "| 1 | code_review | completed |", "| 2 | security | failed |",
                         "decision: APPROVED; 1 finding(s) (1 high)",
                         "## 1. code_review (completed)", "**Report** (passed to the next stage)",
                         "## 2. security (failed)", "**Error**", "_No steps were recorded._", "progress",
                         "## Orchestrator"):
            self.assertIn(expected, text)

    def test_markdown_does_not_render_text_from_agents(self):
        run = self.recorded(request="```\n# heading <script>alert(1)</script>\n````")
        run.stages[0].report["summary"] = "x | y <img src=x> `code`"
        text = report.render_markdown(run)
        self.assertIn("`````\n```\n# heading", text)  # a fence longer than any run of backticks inside
        self.assertNotIn("| x | y", text)
        self.assertNotIn("\n# heading", text.split("`````", 1)[0])

    def test_a_stage_that_did_not_run(self):
        run = saved_run([record("code_review", "failed", started=True), record("security", "not_run", started=False)])
        text = report.render_markdown(run)
        self.assertIn("## 2. security (not_run)\n\nNot run, because an earlier stage did not complete.", text)


# ---------- load / lock ----------

class LoadAndLock(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        env = mock.patch.dict(os.environ, {"PATCHPILOT_RUNS_DIR": folder.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_unknown_and_invalid_run_ids_are_refused(self):
        for run_id, message in (("deadbeef", "no saved run deadbeef"), ("../etc", "the run id is not valid"),
                                ("*", "the run id is not valid"), ("", "the run id is not valid")):
            with self.subTest(run_id=run_id), self.assertRaises(ValueError) as caught:
                resume.load(run_id)
            self.assertIn(message, str(caught.exception))

    def test_an_unreadable_report_is_refused(self):
        (self.root / f"20261201-100000-{RUN_ID}").mkdir()
        (self.root / f"20261201-100000-{RUN_ID}" / "report.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            resume.load(RUN_ID)
        self.assertIn("could not be read", str(caught.exception))

    def test_two_runs_with_the_same_id_are_refused(self):
        run = saved_run([record("code_review")])
        report.save(run)
        report.save(run.model_copy(update={"started_at": NOW.replace(hour=11)}))
        with self.assertRaises(ValueError) as caught:
            resume.load(RUN_ID)
        self.assertIn("more than one", str(caught.exception))

    def test_the_lock_allows_one_resume_at_a_time(self):
        with resume.lock(self.root):
            self.assertTrue((self.root / "resume.lock").exists())
            with self.assertRaises(ValueError) as caught:
                with resume.lock(self.root):
                    pass
            self.assertIn("already being resumed", str(caught.exception))
        self.assertFalse((self.root / "resume.lock").exists())

    def test_the_lock_is_released_when_the_resume_fails(self):
        with self.assertRaises(KeyError):
            with resume.lock(self.root):
                raise KeyError("x")
        with resume.lock(self.root):
            pass


# ---------- plan ----------

class Plan(unittest.TestCase):
    def test_a_failed_run_restarts_at_the_failed_stage(self):
        review = dumped(tw.review())
        run = saved_run([
            record("analysis_planning"),
            record("development_testing", report_=dumped(tw.dev("c1"))),
            record("code_review", report_=review),
            record("security", "failed"),
            record("integration_release", "not_run", started=False),
        ])
        state, where = resume.plan(run, FULL, RULE, 2)
        self.assertEqual(where, "security")
        self.assertEqual((state.position, state.round_number, state.rounds_allowed), (3, 0, 2))
        self.assertEqual((state.previous_stage, state.previous), ("code_review", review))
        self.assertEqual((state.last_head, state.changed), ("c1", ["app.py"]))
        self.assertIsNone(state.rework)
        self.assertEqual(sorted(state.reports), ["analysis_planning", "code_review", "development_testing"])

    def test_a_commit_written_by_a_stage_that_then_failed_is_expected_next(self):
        run = saved_run([
            record("analysis_planning"),
            record("development_testing", "failed", steps=[{"kind": "branch_write", "commit": "c9"}]),
        ])
        state, where = resume.plan(run, FULL, RULE, 2)
        self.assertEqual((where, state.position, state.last_head), ("development_testing", 1, "c9"))
        self.assertEqual(state.previous_stage, "analysis_planning")

    def test_a_run_stopped_part_way_restarts_at_the_stage_that_did_not_finish(self):
        run = saved_run([record("code_review"), record("security", "not_run", started=True)],
                        status="error", scope="review_and_security")
        state, where = resume.plan(run, STAGES[Scope.REVIEW_AND_SECURITY], None, 2)
        self.assertEqual((where, state.position), ("security", 1))

    def test_a_run_whose_agents_were_down_restarts_at_the_first_stage(self):
        run = saved_run([record("code_review", "not_run", started=False), record("security", "not_run", started=False)],
                        status="error", scope="review_and_security")
        state, where = resume.plan(run, STAGES[Scope.REVIEW_AND_SECURITY], None, 2)
        self.assertEqual((where, state.position, state.previous_stage), ("code_review", 0, None))

    def test_a_failure_in_a_rework_round_restarts_in_that_round(self):
        first_plan = dumped(tw.plan())
        run = saved_run([
            record("analysis_planning", report_=first_plan),
            record("development_testing", report_=dumped(tw.dev("c1"))),
            record("code_review", report_=dumped(tw.review(tw.finding("F1", "high")))),
            record("security"),
            record("development_testing", "failed", round_=1),
            record("integration_release", "not_run", started=False),
        ], findings={"code_review": [F1]}, rework_rounds=1)
        state, where = resume.plan(run, FULL, RULE, 2)
        self.assertEqual(where, "development_testing (rework round 1)")
        self.assertEqual((state.position, state.round_number, state.rounds_allowed), (1, 1, 2))
        self.assertEqual((state.rework.round, state.rework.max_rounds), (1, 2))
        self.assertEqual([f.id for f in state.rework.findings], [F1.id])
        self.assertEqual((state.rework.plan, state.rework.changed_files), (first_plan, ["app.py"]))
        self.assertEqual(state.last_head, "c1")

    def test_more_rounds_used_than_configured_are_kept(self):
        run = saved_run([record("analysis_planning"), record("development_testing", "failed", round_=3)],
                        rework_rounds=3)
        state, _ = resume.plan(run, FULL, RULE, 1)
        self.assertEqual(state.rounds_allowed, 3)

    def test_a_stage_run_again_by_a_later_attempt_does_not_count(self):
        second = dumped(tw.security(tw.finding("S1", "low")))
        run = saved_run([
            record("analysis_planning"), record("development_testing"), record("code_review"),
            record("security", "failed", attempt=1),
            record("security", report_=second, attempt=2),
            record("integration_release", "failed", attempt=2),
        ])
        state, where = resume.plan(run, FULL, RULE, 2)
        self.assertEqual((where, state.position), ("integration_release", 4))
        self.assertEqual((state.previous_stage, state.previous), ("security", second))

    def test_a_run_blocked_by_the_gates_gets_one_more_rework_round(self):
        gates = GateSummary(passed=False, blocking=[F1])
        run = saved_run([
            record("analysis_planning"), record("development_testing"),
            record("code_review", report_=dumped(tw.review(tw.finding("F1", "high")))), record("security"),
            record("integration_release", "blocked", report_=dumped(tw.release("BLOCKED", "BLOCKED"))),
        ], status="completed", outcome="blocked", blocked_stage="integration_release", gates=gates,
            findings={"code_review": [F1]}, rework_rounds=2)
        state, where = resume.plan(run, FULL, RULE, 2)
        self.assertEqual(where, "one more rework round (round 3)")
        self.assertEqual((state.position, state.round_number, state.rounds_allowed), (1, 3, 3))
        self.assertEqual((state.rework.round, state.rework.max_rounds), (3, 3))
        self.assertEqual([f.id for f in state.rework.findings], [F1.id])
        self.assertEqual(state.previous_stage, "security")

    def test_an_older_report_without_the_findings_record_is_rebuilt_from_the_gates(self):
        gates = GateSummary(passed=False, blocking=[F1])
        run = saved_run([record("code_review"), record("security"),
                         record("integration_release", "blocked", report_=dumped(tw.release("BLOCKED", "BLOCKED")))],
                        status="completed", outcome="blocked", blocked_stage="integration_release", gates=gates)
        state, _ = resume.plan(run, FULL, RULE, 2)
        self.assertEqual({stage: [f.id for f in items] for stage, items in state.findings.items()},
                         {"code_review": [F1.id]})

    def test_a_run_blocked_by_an_agent_restarts_at_that_agent(self):
        run = saved_run([record("analysis_planning", "blocked", report_=dumped(tw.plan("BLOCKED")))],
                        status="completed", outcome="blocked", blocked_stage="analysis_planning", scope="plan")
        state, where = resume.plan(run, STAGES[Scope.PLAN], None, 2)
        self.assertEqual((where, state.position), ("analysis_planning", 0))

    def test_runs_that_cannot_be_resumed(self):
        cases = [
            (saved_run([record("analysis_planning")], status="completed", outcome="ready"), "has finished"),
            (saved_run([record("analysis_planning")], status="completed", outcome="needs_attention"), "has finished"),
            (saved_run([record("analysis_planning")], status="completed", outcome="no_changes"), "has finished"),
            (saved_run([], status="error", error="Request is empty or too long"), "stopped before its stages"),
            (saved_run([record("analysis_planning")], status="failed"), "every stage"),
            (saved_run([record("security", "failed")], scope="plan"), "is not part of its scope"),
        ]
        for run, message in cases:
            with self.subTest(message=message), self.assertRaises(ValueError) as caught:
                resume.plan(run, STAGES[Scope.PLAN] if run.scope == "plan" else FULL, RULE, 2)
            self.assertIn(message, str(caught.exception))


# ---------- resume_pipeline, end to end ----------

class ResumePipeline(tw.PipelineTest):
    def resume_run(self, run_id: str, **kwargs):
        return asyncio.run(workflows.resume_pipeline(run_id, **kwargs))

    def folder(self) -> Path:
        (path,) = self.runs.glob("*/report.json")
        return path.parent

    def test_a_failed_run_continues_at_the_failed_stage(self):
        first_review = tw.review(tw.finding("F1", "low"))
        self.agents(code_review=[first_review], security=[AgentError("agent timed out")])
        failed = self.start(Scope.REVIEW_AND_SECURITY)
        self.assertEqual(failed.status, "failed")

        fake = self.agents(security=[tw.security()])
        result = self.resume_run(failed.run_id)
        self.assertEqual(fake.stages(), ["security"])
        self.assertEqual(self.discover.await_args.args[1], ["security"])
        given = fake.inputs("security")[0]
        self.assertEqual((given.previous_stage, given.previous_result), ("code_review", dumped(first_review)))
        self.assertEqual((given.request, given.repo), ("Fix the login check", "demo/app"))
        self.assertEqual((result.status, result.run_id, result.attempt), ("completed", failed.run_id, 2))
        self.assertEqual(result.outcome, "needs_attention")
        self.assertEqual(result.results["security"]["status"], "COMPLETED")

        saved = self.saved()  # the same folder and report, one more attempt
        self.assertEqual([(a.number, a.status, a.restarted_at) for a in saved.attempts],
                         [(1, "failed", None), (2, "completed", "security")])
        self.assertEqual([(s.stage, s.status, s.attempt) for s in saved.stages],
                         [("code_review", "completed", 1), ("security", "failed", 1), ("security", "completed", 2)])
        self.assertIsNone(saved.failed_stage)
        self.assertIn("## Attempts", (self.folder() / "report.md").read_text(encoding="utf-8"))
        self.assertFalse((self.folder() / "resume.lock").exists())

    def test_a_run_blocked_by_the_gates_gets_one_more_rework_round(self):
        f1 = "R0-code_review-F1"
        self.agents(analysis_planning=[tw.plan()], development_testing=[tw.dev("c1")],
                    code_review=[tw.review(tw.finding("F1", "high"))], security=[tw.security()],
                    integration_release=[tw.release("BLOCKED", "BLOCKED")])
        blocked = self.start(Scope.FULL, allow_write=True, max_rework=0)
        self.assertEqual((blocked.outcome, blocked.rework_rounds), ("blocked", 0))

        fake = self.agents(development_testing=[tw.dev("c2")],
                           code_review=[tw.review(earlier=((f1, "resolved"),))],
                           security=[tw.security()], integration_release=[tw.release()])
        result = self.resume_run(blocked.run_id, allow_write=True)
        self.assertEqual(fake.stages(), ["development_testing", "code_review", "security", "integration_release"])
        rework = fake.inputs("development_testing")[0].rework
        self.assertEqual((rework.round, rework.max_rounds, [f.id for f in rework.findings]), (1, 1, [f1]))
        self.assertEqual(fake.inputs("development_testing")[0].expected_head, "c1")
        self.assertEqual([f.id for f in fake.inputs("code_review")[0].earlier_findings], [f1])
        self.assertTrue(fake.inputs("integration_release")[0].gates.passed)
        self.assertEqual((result.status, result.outcome, result.rework_rounds, result.blocked_stage),
                         ("completed", "ready", 1, None))

    def test_a_resume_of_a_gate_blocked_run_that_could_not_start_still_gets_its_rework_round(self):
        # Fixed (was a bug): RunRecorder.resumed (orchestrator/report.py:74-75) clears outcome and blocked_stage, and
        # resume_pipeline (orchestrator/workflows.py:281-282) has already counted the extra round when
        # the agents turn out to be down. The saved run is then "error" with rework_rounds 1, so the
        # next resume no longer sees a gate block (orchestrator/resume.py:118-121): it re-runs only the
        # release stage with the same failing gates instead of giving the promised rework round.
        self.agents(analysis_planning=[tw.plan()], development_testing=[tw.dev("c1")],
                    code_review=[tw.review(tw.finding("F1", "high"))], security=[tw.security()],
                    integration_release=[tw.release("BLOCKED", "BLOCKED")])
        blocked = self.start(Scope.FULL, allow_write=True, max_rework=0)

        self.agents()
        self.discover.side_effect = RuntimeError("Agents not available: development_testing")
        with self.assertRaises(RuntimeError):
            self.resume_run(blocked.run_id, allow_write=True)

        self.discover.side_effect = tw.cards
        fake = self.agents(development_testing=[tw.dev("c2")],
                           code_review=[tw.review(earlier=(("R0-code_review-F1", "resolved"),))],
                           security=[tw.security()], integration_release=[tw.release()])
        self.resume_run(blocked.run_id, allow_write=True)
        self.assertEqual(fake.stages()[0], "development_testing")

    def test_a_writing_run_needs_allow_write_again(self):
        self.agents(analysis_planning=[tw.plan()], development_testing=[AgentError("agent timed out")])
        failed = self.start(Scope.PLAN_DEVELOP, allow_write=True)
        before = (self.folder() / "report.json").read_bytes()
        fake = self.agents()
        with self.assertRaises(ValueError) as caught:
            self.resume_run(failed.run_id)
        self.assertIn("allow it with --allow-write", str(caught.exception))
        self.assertEqual(fake.calls, [])
        self.assertEqual((self.folder() / "report.json").read_bytes(), before)  # a refusal changes nothing
        self.assertFalse((self.folder() / "resume.lock").exists())

    def test_a_writing_run_on_a_branch_it_did_not_create_is_refused(self):
        self.agents(analysis_planning=[tw.plan()], development_testing=[AgentError("agent timed out")])
        failed = self.start(Scope.PLAN_DEVELOP, allow_write=True)
        path = self.folder() / "report.json"
        saved = RunReport.model_validate_json(path.read_text(encoding="utf-8"))
        path.write_text(saved.model_copy(update={"branch": "main"}).model_dump_json(), encoding="utf-8")
        self.agents()
        with self.assertRaises(ValueError) as caught:
            self.resume_run(failed.run_id, allow_write=True)
        self.assertIn("a branch it did not create", str(caught.exception))

    def test_a_second_resume_of_the_same_run_is_refused(self):
        self.agents(code_review=[AgentError("agent timed out")])
        failed = self.start(Scope.CODE_REVIEW)
        (self.folder() / "resume.lock").write_text("held", encoding="utf-8")
        fake = self.agents(code_review=[tw.review()])
        with self.assertRaises(ValueError) as caught:
            self.resume_run(failed.run_id)
        self.assertIn("already being resumed", str(caught.exception))
        self.assertEqual(fake.calls, [])

    def test_a_finished_run_is_refused_and_left_as_it_was(self):
        self.agents(code_review=[tw.review()])
        done = self.start(Scope.CODE_REVIEW)
        self.assertEqual(done.outcome, "ready")
        before = (self.folder() / "report.json").read_bytes()
        self.agents()
        with self.assertRaises(ValueError) as caught:
            self.resume_run(done.run_id)
        self.assertIn("has finished", str(caught.exception))
        self.assertEqual((self.folder() / "report.json").read_bytes(), before)

    def test_an_unknown_run_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            self.resume_run("deadbeef")
        self.assertIn("no saved run deadbeef", str(caught.exception))

    def test_a_resume_that_cannot_start_is_recorded_as_another_attempt(self):
        self.agents(code_review=[AgentError("agent timed out")])
        failed = self.start(Scope.CODE_REVIEW)
        self.agents()
        self.discover.side_effect = RuntimeError("Agents not available: code_review")
        with self.assertRaises(RuntimeError):
            self.resume_run(failed.run_id)
        saved = self.saved()
        # The run keeps its state (so the next resume restarts at the same point); the attempt that
        # could not start is listed with its error.
        self.assertEqual((saved.status, saved.attempt, saved.error), ("failed", 2, "agent timed out"))
        self.assertEqual((saved.attempts[-1].status, saved.attempts[-1].error),
                         ("error", "Agents not available: code_review"))


class CommandLine(unittest.TestCase):
    def test_a_refused_resume_exits_with_one(self):
        with tempfile.TemporaryDirectory() as runs:
            env = {**base_env(), "PATCHPILOT_RUNS_DIR": runs}
            for args in (["--resume", "deadbeef"], ["--resume", "deadbeef", "a request"]):
                with self.subTest(args=args):
                    done = subprocess.run([sys.executable, "-m", "orchestrator", *args], cwd=ROOT, env=env,
                                          capture_output=True, text=True, encoding="utf-8", timeout=60)
                    self.assertEqual(done.returncode, 1, done.stderr)
                    self.assertEqual(done.stdout, "")


if __name__ == "__main__":
    unittest.main()
