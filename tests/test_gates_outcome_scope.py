"""The gates (common/gates.py), what a finished run means (orchestrator/outcome.py) and the
choice of stages for a request (orchestrator/scope.py)."""

import asyncio
import json
import os
import unittest

from tests.fakes import parse_rendered
from datetime import datetime, timezone
from unittest import mock

from common import gates, trace
from orchestrator import outcome, scope
from orchestrator.scope import (
    GATE_STAGES,
    REWORK,
    STAGES,
    WRITE_STAGES,
    Scope,
    ScopeDecision,
    choose_scope,
    max_rework_rounds,
)
from orchestrator.workflows import AGENTS
from schemas.code_review import CodeReviewReport
from schemas.common import MAX_AGENT_INPUT_CHARS, GateFinding, GateSummary, Severity
from schemas.run_report import RunReport, StageRecord
from schemas.security import SecurityAssessment


# ---------- report builders ----------

def finding(fid="F1", severity="high", **extra) -> dict:
    """One finding as an agent reports it."""
    return {
        "id": fid, "severity": severity, "category": "bug", "title": f"Problem {fid}",
        "description": f"What is wrong with {fid}.", "file": "app.py", "start_line": 12,
        "recommendation": f"Fix {fid}.", **extra,
    }


def review(findings=(), decision="APPROVED", statuses=()) -> dict:
    """A code review report (schemas/code_review.py)."""
    return {
        "status": "COMPLETED", "review_scope": "the change", "summary": "reviewed", "decision": decision,
        "findings": list(findings), "earlier_findings_status": list(statuses),
    }


def security(findings=(), statuses=()) -> dict:
    """A security assessment (schemas/security.py)."""
    return {
        "status": "COMPLETED", "assessment_scope": "the change", "summary": "assessed", "overall_risk": "low",
        "findings": list(findings), "earlier_findings_status": list(statuses),
    }


def verdict(fid, status) -> dict:
    return {"id": fid, "status": status}


def gate_finding(fid, severity="high", blocking=False, status="open", stage="code_review", **extra) -> GateFinding:
    return GateFinding(id=fid, stage=stage, severity=Severity(severity), title=f"Problem {fid}",
                       blocking=blocking, status=status, **extra)


def ids(findings) -> list[str]:
    return [f.id for f in findings]


# ---------- common/gates.py ----------

class WhichFindingsBlock(unittest.TestCase):
    def test_in_the_first_round_critical_and_high_findings_block_and_the_rest_stay_open(self):
        report = review([finding("F1", "critical"), finding("F2", "high"), finding("F3", "medium"),
                         finding("F4", "low"), finding("F5", "info")])
        tracked = gates.track("code_review", report, [], 0)
        self.assertEqual({f.id: f.blocking for f in tracked}, {
            "R0-code_review-F1": True, "R0-code_review-F2": True, "R0-code_review-F3": False,
            "R0-code_review-F4": False, "R0-code_review-F5": False,
        })
        self.assertTrue(all(f.status == "open" for f in tracked))

    def test_in_a_rework_round_only_a_new_critical_finding_blocks(self):
        report = security([finding("S1", "critical"), finding("S2", "high"), finding("S3", "medium")])
        tracked = gates.track("security", report, [], 1)
        self.assertEqual({f.id: f.blocking for f in tracked}, {
            "R1-security-S1": True, "R1-security-S2": False, "R1-security-S3": False,
        })

    def test_the_blocking_severities_are_critical_and_high(self):
        self.assertEqual(set(gates.BLOCKING_SEVERITIES), {Severity.CRITICAL, Severity.HIGH})

    def test_a_tracked_finding_keeps_what_the_agent_said_about_it(self):
        (tracked,) = gates.track("security", security([finding("S1", "high")]), [], 0)
        self.assertEqual(tracked.stage, "security")
        self.assertEqual(tracked.severity, Severity.HIGH)
        self.assertEqual(tracked.title, "Problem S1")
        self.assertEqual(tracked.file, "app.py")
        self.assertEqual(tracked.line, 12)
        self.assertEqual(tracked.description, "What is wrong with S1.")
        self.assertEqual(tracked.recommendation, "Fix S1.")


class TrackingAcrossReworkRounds(unittest.TestCase):
    def setUp(self):
        self.first = gates.track("code_review", review([finding("F1", "high"), finding("F2", "medium"),
                                                        finding("F3", "high")]), [], 0)

    def test_earlier_findings_are_resolved_or_stay_open_and_new_ones_come_after_them(self):
        report = review(
            [finding("F1", "critical"), finding("F9", "low")],
            statuses=[verdict("R0-code_review-F1", "resolved"), verdict("R0-code_review-F2", "still_open")],
        )
        second = gates.track("code_review", report, self.first, 1)
        self.assertEqual(ids(second), ["R0-code_review-F1", "R0-code_review-F2", "R0-code_review-F3",
                                       "R1-code_review-F1", "R1-code_review-F9"])
        self.assertEqual([f.status for f in second], ["resolved", "open", "open", "open", "open"])
        # F3 was not mentioned, so it stays open; whether it blocks was fixed in round 0.
        self.assertTrue(second[2].blocking)
        self.assertEqual([f.blocking for f in second[3:]], [True, False])

    def test_tracking_does_not_change_the_earlier_record(self):
        report = review(statuses=[verdict("R0-code_review-F1", "resolved")])
        gates.track("code_review", report, self.first, 1)
        self.assertEqual(self.first[0].status, "open")

    def test_a_verdict_for_an_unknown_id_is_ignored(self):
        report = review(statuses=[verdict("R0-code_review-F404", "resolved"), verdict("F1", "resolved")])
        second = gates.track("code_review", report, self.first, 1)
        self.assertEqual([f.status for f in second], ["open", "open", "open"])

    def test_a_resolved_finding_stays_resolved_when_a_later_round_calls_it_still_open(self):
        second = gates.track("code_review", review(statuses=[verdict("R0-code_review-F1", "resolved")]),
                             self.first, 1)
        third = gates.track("code_review", review(statuses=[verdict("R0-code_review-F1", "still_open")]),
                            second, 2)
        self.assertEqual(third[0].status, "resolved")

    def test_a_finding_reported_again_with_another_severity_is_a_new_finding(self):
        report = review([finding("F1", "medium"), finding("F3", "critical")],
                        statuses=[verdict("R0-code_review-F1", "still_open")])
        second = gates.track("code_review", report, self.first, 1)
        earlier, again_medium, again_critical = second[0], second[3], second[4]
        self.assertEqual((earlier.severity, earlier.blocking), (Severity.HIGH, True))  # unchanged
        self.assertEqual((again_medium.id, again_medium.blocking), ("R1-code_review-F1", False))
        self.assertEqual((again_critical.id, again_critical.blocking), ("R1-code_review-F3", True))

    def test_a_repeated_id_in_one_report_gets_a_mark_per_repeat(self):
        report = review([finding("F1", "low"), finding("F1", "low"), finding("F1", "low")])
        self.assertEqual(ids(gates.track("code_review", report, [], 0)),
                         ["R0-code_review-F1", "R0-code_review-F1'", "R0-code_review-F1''"])

    def test_a_new_id_that_clashes_with_an_earlier_one_is_made_unique(self):
        report = review([finding("F1", "low")])
        again = gates.track("code_review", report, self.first, 0)  # same round number twice
        self.assertEqual(ids(again)[-1], "R0-code_review-F1'")
        self.assertEqual(len(set(ids(again))), len(again))

    def test_no_report_keeps_the_earlier_record(self):
        self.assertIs(gates.track("code_review", None, self.first, 1), self.first)

    def test_an_unreadable_report_keeps_the_earlier_record(self):
        broken = [{"status": "COMPLETED"}, {"not": "a report"}, review(decision="MAYBE")]
        for report in broken:
            with self.subTest(report=report):
                self.assertIs(gates.track("code_review", report, self.first, 1), self.first)

    def test_an_unknown_verdict_status_makes_the_whole_report_unreadable(self):
        # The new critical finding is dropped with it: the record stays as it was.
        report = review([finding("F7", "critical")], statuses=[verdict("R0-code_review-F1", "fixed")])
        self.assertIs(gates.track("code_review", report, self.first, 1), self.first)

    def test_an_empty_report_adds_nothing(self):
        self.assertEqual(gates.track("security", security(), [], 0), [])
        self.assertEqual(gates.track("security", security(), self.first, 1), self.first)


class Prioritized(unittest.TestCase):
    def test_blocking_findings_come_first_then_by_severity(self):
        findings = [
            gate_finding("info", "info"), gate_finding("low-b", "low", blocking=True),
            gate_finding("crit", "critical"), gate_finding("med", "medium"),
            gate_finding("high-b", "high", blocking=True), gate_finding("crit-b", "critical", blocking=True),
            gate_finding("high", "high"), gate_finding("low", "low"),
        ]
        self.assertEqual(ids(gates.prioritized(findings)),
                         ["crit-b", "high-b", "low-b", "crit", "high", "med", "low", "info"])

    def test_findings_of_the_same_rank_keep_their_order(self):
        findings = [gate_finding("a", "medium"), gate_finding("b", "medium"), gate_finding("c", "medium")]
        self.assertEqual(ids(gates.prioritized(findings)), ["a", "b", "c"])

    def test_an_empty_list_stays_empty(self):
        self.assertEqual(gates.prioritized([]), [])


class GateRules(unittest.TestCase):
    def test_without_reports_both_checks_are_not_available_and_nothing_fails(self):
        summary = gates.evaluate()
        self.assertTrue(summary.passed)
        self.assertEqual([(c.name, c.status, c.details) for c in summary.checks], [
            ("code review", "not_available", "No report."), ("security", "not_available", "No report."),
        ])

    def test_empty_reports_pass_both_gates(self):
        summary = gates.evaluate(review=review(), security=security())
        self.assertTrue(summary.passed)
        self.assertEqual([(c.status, c.details) for c in summary.checks],
                         [("passed", "0 open finding(s), none blocking")] * 2)
        self.assertEqual((summary.blocking, summary.open, summary.resolved), ([], [], []))

    def test_a_high_review_finding_fails_the_review_gate(self):
        summary = gates.evaluate(review=review([finding("F1", "high")], decision="CHANGES_REQUESTED"))
        self.assertFalse(summary.passed)
        self.assertEqual(gates.check(summary, "code review").status, "failed")
        self.assertEqual(gates.check(summary, "code review").details, "1 blocking finding(s) open")
        self.assertEqual(ids(summary.blocking), ["R0-code_review-F1"])

    def test_a_blocked_review_decision_fails_the_gate_even_without_findings(self):
        summary = gates.evaluate(review=review(decision="BLOCKED"))
        self.assertFalse(summary.passed)
        self.assertEqual(gates.check(summary, "code review").details, "decision BLOCKED")
        self.assertEqual(summary.blocking, [])

    def test_blocking_findings_and_a_blocked_decision_are_both_named(self):
        summary = gates.evaluate(review=review([finding("F1", "critical"), finding("F2", "high")],
                                               decision="BLOCKED"))
        self.assertEqual(gates.check(summary, "code review").details,
                         "2 blocking finding(s) open; decision BLOCKED")

    def test_changes_requested_without_blocking_findings_is_a_warning_and_passes(self):
        summary = gates.evaluate(review=review([finding("F1", "medium")], decision="CHANGES_REQUESTED"))
        self.assertTrue(summary.passed)
        check = gates.check(summary, "code review")
        self.assertEqual((check.status, check.details),
                         ("warning", "Changes requested; 1 open finding(s), none blocking."))
        self.assertEqual(ids(summary.open), ["R0-code_review-F1"])

    def test_approved_with_comments_passes(self):
        summary = gates.evaluate(review=review([finding("F1", "low")], decision="APPROVED_WITH_COMMENTS"))
        self.assertEqual(gates.check(summary, "code review").status, "passed")

    def test_a_high_security_finding_fails_the_security_gate_only(self):
        summary = gates.evaluate(review=review(), security=security([finding("S1", "high")]))
        self.assertFalse(summary.passed)
        self.assertEqual(gates.check(summary, "code review").status, "passed")
        self.assertEqual(gates.check(summary, "security").status, "failed")

    def test_a_medium_security_finding_stays_open_and_passes(self):
        summary = gates.evaluate(security=security([finding("S1", "medium")]))
        self.assertTrue(summary.passed)
        self.assertEqual(gates.check(summary, "security").details, "1 open finding(s), none blocking")
        self.assertEqual(gates.check(summary, "code review").status, "not_available")

    def test_blocking_findings_from_both_stages_are_listed_most_severe_first(self):
        summary = gates.evaluate(review=review([finding("F1", "high")]),
                                 security=security([finding("S1", "critical"), finding("S2", "low")]))
        self.assertEqual(ids(summary.blocking), ["R0-security-S1", "R0-code_review-F1"])
        self.assertEqual(ids(summary.open), ["R0-security-S2"])

    def test_with_the_rework_record_resolved_findings_no_longer_block(self):
        record = {"security": [gate_finding("R0-security-S1", "critical", blocking=True, status="resolved",
                                            stage="security"),
                               gate_finding("R1-security-S2", "medium", stage="security")]}
        summary = gates.evaluate(review=review(), security=security(), findings=record)
        self.assertTrue(summary.passed)
        self.assertEqual(gates.check(summary, "security").details,
                         "1 open finding(s), none blocking; 1 resolved")
        self.assertEqual(ids(summary.resolved), ["R0-security-S1"])
        self.assertEqual(ids(summary.open), ["R1-security-S2"])

    def test_with_the_rework_record_an_open_blocking_finding_fails_even_without_a_report(self):
        record = {"code_review": [gate_finding("R0-code_review-F1", "high", blocking=True)]}
        summary = gates.evaluate(findings=record)
        self.assertFalse(summary.passed)
        self.assertEqual(gates.check(summary, "code review").status, "failed")
        self.assertEqual(gates.check(summary, "security").status, "not_available")

    def test_when_a_record_is_given_it_is_trusted_over_the_reports_findings(self):
        # The record is the source of findings; the report is still read for the review decision.
        summary = gates.evaluate(review=review([finding("F1", "critical")]), findings={})
        self.assertTrue(summary.passed)
        summary = gates.evaluate(review=review([finding("F1", "critical")], decision="BLOCKED"), findings={})
        self.assertFalse(summary.passed)

    def test_an_unreadable_report_is_not_available_and_does_not_fail_the_gate(self):
        # Fails open: a broken report is shown as not_available, and the gates still pass.
        summary = gates.evaluate(review={"decision": "APPROVED"}, security={"garbage": True})
        self.assertTrue(summary.passed)
        self.assertEqual([(c.status, c.details) for c in summary.checks],
                         [("not_available", "The report could not be read.")] * 2)

    def test_check_returns_the_named_check_or_not_available(self):
        summary = gates.evaluate(review=review())
        self.assertEqual(gates.check(summary, "code review").status, "passed")
        missing = gates.check(summary, "license")
        self.assertEqual((missing.name, missing.status, missing.details), ("license", "not_available", "Not checked."))


class ReportTypesAndDescriptions(unittest.TestCase):
    def test_report_types_cover_review_and_security_with_their_schemas(self):
        self.assertEqual(gates.REPORT_TYPES, {"code_review": CodeReviewReport, "security": SecurityAssessment})
        self.assertEqual(set(gates.CHECK_NAMES), set(gates.REPORT_TYPES))

    def test_report_types_match_the_schemas_the_orchestrator_validates_with(self):
        for stage, schema in gates.REPORT_TYPES.items():
            with self.subTest(stage=stage):
                self.assertIs(AGENTS[stage].schema, schema)

    def test_the_severity_order_names_every_severity_once(self):
        self.assertEqual(sorted(gates.SEVERITY_ORDER), sorted(Severity))
        self.assertEqual(len(gates.SEVERITY_ORDER), len(set(gates.SEVERITY_ORDER)))

    def test_describe_gives_one_line_with_where_when_known(self):
        self.assertEqual(gates.describe(gate_finding("a", "high", stage="security", file="app.py", line=12)),
                         "[security] high: Problem a (app.py:12)")
        self.assertEqual(gates.describe(gate_finding("b", "low", file="app.py")),
                         "[code_review] low: Problem b (app.py)")
        self.assertEqual(gates.describe(gate_finding("c", "info")), "[code_review] info: Problem c")


# ---------- orchestrator/outcome.py ----------

NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


def stage(name, report=None, status="completed", round_number=0) -> StageRecord:
    return StageRecord(stage=name, report=report, status=status, round=round_number)


def run_report(stages, status="completed", **extra) -> RunReport:
    return RunReport(run_id="r1", status=status, started_at=NOW, request="do it",
                     repo_link="https://github.com/o/r", stages=stages, **extra)


def release(readiness="READY", changeset_valid=True, pending_actions=()) -> dict:
    return {"readiness": readiness, "changeset_valid": changeset_valid, "pending_actions": list(pending_actions)}


class GateSummaryAndLatestReports(unittest.TestCase):
    def test_no_gates_without_a_review_or_security_report(self):
        self.assertIsNone(outcome.gate_summary({}))
        self.assertIsNone(outcome.gate_summary({"analysis_planning": {}, "development_testing": {}}))

    def test_gates_over_the_review_and_security_reports(self):
        summary = outcome.gate_summary({"security": security([finding("S1", "high")])})
        self.assertIsInstance(summary, GateSummary)
        self.assertFalse(summary.passed)

    def test_gates_use_the_rework_record_when_given(self):
        record = {"security": [gate_finding("R0-security-S1", "high", blocking=True, status="resolved",
                                            stage="security")]}
        summary = outcome.gate_summary({"security": security([finding("S1", "high")])}, record)
        self.assertTrue(summary.passed)

    def test_the_latest_round_of_a_stage_wins(self):
        run = run_report([
            stage("code_review", review(decision="CHANGES_REQUESTED")),
            stage("development_testing", {"round": 1}, round_number=1),
            stage("code_review", review(decision="APPROVED"), round_number=1),
        ])
        latest = outcome.latest_reports(run)
        self.assertEqual(latest["code_review"]["decision"], "APPROVED")
        self.assertEqual(list(latest), ["code_review", "development_testing"])

    def test_a_later_stage_without_a_report_keeps_the_earlier_report(self):
        run = run_report([stage("security", security()),
                          stage("security", None, status="failed", round_number=1)])
        self.assertEqual(outcome.latest_reports(run), {"security": security()})


class Assess(unittest.TestCase):
    def test_a_run_that_did_not_complete_has_no_outcome_and_nothing_pending(self):
        for status in ("failed", "error", "running"):
            with self.subTest(status=status):
                run = run_report([stage("code_review", review([finding("F1", "high")]))], status=status)
                result, pending, summary = outcome.assess(run)
                self.assertIsNone(result)
                self.assertEqual(pending, [])
                self.assertFalse(summary.passed)  # the gates are still worked out

    def test_ready_when_every_gate_passed_and_nothing_is_left(self):
        run = run_report([stage("development_testing", {"unresolved_items": []}),
                          stage("code_review", review()), stage("security", security()),
                          stage("integration_release", release())])
        result, pending, summary = outcome.assess(run)
        self.assertEqual((result, pending), ("ready", []))
        self.assertTrue(summary.passed)

    def test_ready_without_any_gates(self):
        result, pending, summary = outcome.assess(run_report([stage("development_testing", {})]))
        self.assertEqual((result, pending, summary), ("ready", [], None))

    def test_needs_attention_when_findings_stay_open(self):
        run = run_report([stage("code_review", review([finding("F1", "medium")]))])
        result, pending, _ = outcome.assess(run)
        self.assertEqual(result, "needs_attention")
        self.assertEqual(pending, ["[code_review] medium: Problem F1 (app.py:12)"])

    def test_blocked_when_a_stage_stopped_the_run(self):
        run = run_report([stage("code_review", review([finding("F1", "high")])),
                          stage("integration_release", release("BLOCKED"), status="blocked")],
                         blocked_stage="integration_release")
        result, pending, _ = outcome.assess(run)
        self.assertEqual(result, "blocked")
        self.assertEqual(pending, ["[code_review] high: Problem F1 (app.py:12) (blocking)"])

    def test_no_changes_when_the_work_branch_was_empty(self):
        run = run_report([stage("integration_release", release("NOT_READY", changeset_valid=False))])
        self.assertEqual(outcome.assess(run)[0], "no_changes")

    def test_blocked_wins_over_no_changes(self):
        run = run_report([stage("integration_release", release("BLOCKED", changeset_valid=False))],
                         blocked_stage="integration_release")
        self.assertEqual(outcome.assess(run)[0], "blocked")

    def test_the_pending_list_in_order(self):
        run = run_report([
            stage("analysis_planning", {"open_questions": ["Which database?"]}),
            stage("development_testing", {"unresolved_items": ["No tests for the parser"]}),
            stage("code_review", review([finding("F1", "low"), finding("F2", "high")], decision="CHANGES_REQUESTED")),
            stage("security", security([finding("S1", "medium"), finding("S2", "critical")])),
            stage("integration_release", release("NOT_READY", pending_actions=["Ask for a review"])),
        ])
        result, pending, _ = outcome.assess(run)
        self.assertEqual(result, "needs_attention")
        self.assertEqual(pending, [
            "[security] critical: Problem S2 (app.py:12) (blocking)",
            "[code_review] high: Problem F2 (app.py:12) (blocking)",
            "[security] medium: Problem S1 (app.py:12)",
            "[code_review] low: Problem F1 (app.py:12)",
            "[development_testing] No tests for the parser",
            "[integration_release] Ask for a review",
            # The plan's open questions are left out: the plan is not the run's result here.
        ])

    def test_a_review_warning_is_pending(self):
        run = run_report([stage("code_review", review(decision="CHANGES_REQUESTED"))])
        result, pending, _ = outcome.assess(run)
        self.assertEqual(result, "needs_attention")
        self.assertEqual(pending, ["[code review] Changes requested; 0 open finding(s), none blocking."])

    def test_release_pending_actions_count_only_when_not_ready(self):
        for readiness in ("READY", "READY_WITH_WARNINGS"):
            with self.subTest(readiness=readiness):
                run = run_report([stage("integration_release", release(readiness, pending_actions=["Merge it"]))])
                self.assertEqual(outcome.assess(run)[:2], ("ready", []))

    def test_the_plans_open_questions_count_when_the_plan_is_the_result(self):
        run = run_report([stage("analysis_planning", {"open_questions": ["Which database?", "Which port?"]})])
        self.assertEqual(outcome.assess(run)[:2], ("needs_attention", [
            "[analysis_planning] Which database?", "[analysis_planning] Which port?",
        ]))

    def test_the_plans_open_questions_do_not_count_after_development(self):
        run = run_report([stage("analysis_planning", {"open_questions": ["Which database?"]}),
                          stage("development_testing", {})])
        self.assertEqual(outcome.assess(run)[:2], ("ready", []))

    def test_the_last_completed_stage_decides_whether_the_plan_is_the_result(self):
        run = run_report([stage("analysis_planning", {"open_questions": ["Which database?"]}),
                          stage("development_testing", None, status="not_run")])
        self.assertEqual(outcome.assess(run)[1], ["[analysis_planning] Which database?"])

    def test_the_gates_kept_on_the_run_are_used_over_the_reports(self):
        kept = GateSummary(passed=True, checks=[], open=[gate_finding("R1-security-S9", "low", stage="security")])
        run = run_report([stage("security", security([finding("S1", "critical")]))], gates=kept)
        result, pending, summary = outcome.assess(run)
        self.assertIs(summary, kept)
        self.assertEqual((result, pending), ("needs_attention", ["[security] low: Problem R1-security-S9"]))

    # A failed gate is always pending, also when no finding explains it (fixed in outcome.assess).
    def test_a_failed_review_gate_is_never_ready(self):
        run = run_report([stage("code_review", review(decision="BLOCKED"))])
        result, pending, summary = outcome.assess(run)
        self.assertFalse(summary.passed)
        self.assertNotEqual(result, "ready")
        self.assertTrue(pending)


# ---------- orchestrator/scope.py ----------

def choose(request, forced=None, decision=None, error=None):
    """Run choose_scope with call_llm replaced. Returns (scope or exception, the mock)."""
    fake = mock.AsyncMock(return_value=decision, side_effect=error)
    with mock.patch("common.llm.call_llm", fake):
        try:
            return asyncio.run(choose_scope(request, forced)), fake
        except Exception as err:  # returned so the test can look at it
            return err, fake


class ChooseScope(unittest.TestCase):
    def test_a_forced_scope_skips_the_llm(self):
        for forced in STAGES:
            with self.subTest(scope=forced):
                result, fake = choose("anything", forced=forced)
                self.assertEqual(result, forced)
                fake.assert_not_called()

    def test_a_forced_scope_does_not_check_the_request(self):
        result, fake = choose("", forced=Scope.PLAN)
        self.assertEqual(result, Scope.PLAN)
        fake.assert_not_called()

    def test_a_forced_unsupported_scope_is_refused(self):
        result, fake = choose("anything", forced=Scope.UNSUPPORTED)
        self.assertIsInstance(result, ValueError)
        fake.assert_not_called()

    def test_the_llm_picks_the_scope(self):
        result, fake = choose("  check app.py for SQL injection  ",
                              decision=ScopeDecision(scope=Scope.SECURITY, reason="asks for a security check"))
        self.assertEqual(result, Scope.SECURITY)
        fake.assert_awaited_once()
        system, text, output = fake.await_args.args
        self.assertEqual(system, scope.SCOPE_PROMPT)
        self.assertEqual(parse_rendered(text), {"request": "check app.py for SQL injection"})  # stripped, as data
        self.assertIs(output, ScopeDecision)

    def test_an_unsupported_choice_by_the_llm_is_refused(self):
        result, _ = choose("write me a poem", decision=ScopeDecision(scope=Scope.UNSUPPORTED, reason="not code"))
        self.assertIsInstance(result, ValueError)
        self.assertIn("does not match a supported scope", str(result))

    def test_an_empty_or_too_long_request_is_refused_before_the_llm(self):
        for request in ("", "   \n\t ", "x" * (MAX_AGENT_INPUT_CHARS + 1)):
            with self.subTest(length=len(request)):
                result, fake = choose(request, decision=ScopeDecision(scope=Scope.FULL, reason="r"))
                self.assertIsInstance(result, ValueError)
                self.assertIn("empty or too long", str(result))
                fake.assert_not_called()

    def test_a_request_of_exactly_the_limit_is_accepted(self):
        request = "  " + "x" * MAX_AGENT_INPUT_CHARS + "  "  # spaces around it do not count
        result, fake = choose(request, decision=ScopeDecision(scope=Scope.PLAN, reason="r"))
        self.assertEqual(result, Scope.PLAN)
        fake.assert_awaited_once()

    def test_an_llm_failure_is_passed_on(self):
        result, _ = choose("plan it", error=RuntimeError("model down"))
        self.assertIsInstance(result, RuntimeError)

    def test_the_choice_is_recorded_with_a_short_reason(self):
        decision = ScopeDecision(scope=Scope.CODE_REVIEW, reason="r" * 2000)
        with trace.collect("run-1") as steps:
            result, _ = choose("review this", decision=decision)
        self.assertEqual(result, Scope.CODE_REVIEW)
        (step,) = [s for s in steps if s["kind"] == "scope"]
        self.assertEqual((step["scope"], step["forced"], len(step["reason"])), ("code_review", False, 500))

    def test_a_forced_choice_is_recorded_as_forced(self):
        with trace.collect("run-1") as steps:
            choose("anything", forced=Scope.FULL)
        (step,) = [s for s in steps if s["kind"] == "scope"]
        self.assertEqual((step["scope"], step["forced"], step["reason"]), ("full", True, "set by the caller"))

    def test_the_decision_rejects_unknown_scopes_and_extra_fields(self):
        with self.assertRaises(ValueError):
            ScopeDecision.model_validate({"scope": "deploy", "reason": "r"})
        with self.assertRaises(ValueError):
            ScopeDecision.model_validate({"scope": "plan", "reason": "r", "run": "rm -rf /"})


class ScopeTablesAgree(unittest.TestCase):
    PIPELINE = STAGES[Scope.FULL]

    def test_every_scope_but_unsupported_has_stages(self):
        self.assertEqual(set(STAGES), set(Scope) - {Scope.UNSUPPORTED})
        for name, stages in STAGES.items():
            with self.subTest(scope=name):
                self.assertTrue(stages)

    def test_every_stage_is_an_agent(self):
        for name, stages in STAGES.items():
            with self.subTest(scope=name):
                self.assertLessEqual(set(stages), set(AGENTS))
        self.assertEqual(set(self.PIPELINE), set(AGENTS))

    def test_every_scope_runs_its_stages_in_pipeline_order_once(self):
        for name, stages in STAGES.items():
            with self.subTest(scope=name):
                self.assertEqual(len(stages), len(set(stages)))
                self.assertEqual(stages, sorted(stages, key=self.PIPELINE.index))

    def test_rework_rules_point_at_stages_inside_their_scope(self):
        for name, rule in REWORK.items():
            with self.subTest(scope=name):
                stages = STAGES[name]
                self.assertIn(rule.back_to, stages)
                self.assertTrue(rule.checks)
                for check in rule.checks:
                    self.assertIn(check, stages)
                    self.assertLess(stages.index(rule.back_to), stages.index(check))
                self.assertEqual(list(rule.checks), sorted(rule.checks, key=stages.index))
                self.assertLessEqual(set(rule.checks), set(gates.REPORT_TYPES))  # the gates can read them
                self.assertIn(rule.back_to, WRITE_STAGES)  # fixing means writing

    def test_write_stages_appear_only_in_scopes_that_write(self):
        writing = {Scope.FULL, Scope.PLAN_DEVELOP}
        self.assertLessEqual(WRITE_STAGES, set(AGENTS))
        for name, stages in STAGES.items():
            with self.subTest(scope=name):
                self.assertEqual(bool(WRITE_STAGES & set(stages)), name in writing)

    def test_gate_stages_come_after_review_and_security(self):
        self.assertLessEqual(GATE_STAGES, set(AGENTS))
        for name, stages in STAGES.items():
            for gate_stage in GATE_STAGES & set(stages):
                with self.subTest(scope=name, stage=gate_stage):
                    for checked in gates.REPORT_TYPES:
                        self.assertIn(checked, stages)
                        self.assertLess(stages.index(checked), stages.index(gate_stage))


class MaxReworkRounds(unittest.TestCase):
    def rounds(self, env):
        with mock.patch.dict(os.environ, env, clear=True):
            return max_rework_rounds()

    def test_the_default_is_two(self):
        self.assertEqual(scope.DEFAULT_REWORK_ROUNDS, 2)
        self.assertEqual(self.rounds({}), 2)
        self.assertEqual(self.rounds({"REWORK_MAX_ROUNDS": ""}), 2)
        self.assertEqual(self.rounds({"REWORK_MAX_ROUNDS": "   "}), 2)

    def test_zero_turns_the_loop_off(self):
        self.assertEqual(self.rounds({"REWORK_MAX_ROUNDS": "0"}), 0)

    def test_a_whole_number_is_read_with_spaces_around_it(self):
        self.assertEqual(self.rounds({"REWORK_MAX_ROUNDS": " 5 "}), 5)

    def test_anything_but_a_whole_number_is_refused(self):
        for value in ("-1", "+1", "1.5", "two", "1e3", "0x2", "3 rounds", "²"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.rounds({"REWORK_MAX_ROUNDS": value})


if __name__ == "__main__":
    unittest.main()
