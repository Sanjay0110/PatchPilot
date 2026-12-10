"""The five agents' work (agents/*/logic.py), each run(text) with GitHub and the model mocked.

What is checked is what the code decides, not what the model says: which files may be written,
what is refused, which GitHub calls are made and with what, and how part reports are merged.
Nothing here touches the network.
"""

import asyncio
import json
import os
import unittest

from tests.fakes import parse_rendered
from unittest import mock
from unittest.mock import AsyncMock

from agents.analysis_planning_agent import logic as planning
from agents.code_review_agent import logic as code_review
from agents.development_testing_agent import logic as development
from agents.integration_release_agent import logic as release
from agents.security_agent import logic as security
from common import gates, github, llm, stage
from schemas.analysis_planning import ImplementationPlan
from schemas.code_review import CodeReviewReport
from schemas.common import AgentStatus, GateFinding, GateSummary
from schemas.development_testing import DevelopmentDraft, FileChange
from schemas.integration_release import ReleaseDraft, ReleaseReadiness
from schemas.security import SecurityAssessment

REPO = "octo/app"
BRANCH = "patchpilot/run-1"
BIG_LIMIT = 10_000_000
ISSUE = {"number": 7, "title": "Login fails", "body": "The login page fails with a 500."}


class FakeLLM:
    """Stands in for llm.call_llm. Answers by output type: one object for every call, a list
    used in order, or a function of the call number (1, 2, ...) for that type."""

    def __init__(self, **answers) -> None:
        self.answers = {name: list(value) if isinstance(value, list) else value for name, value in answers.items()}
        self.calls: list[tuple[str, dict, type]] = []

    async def __call__(self, system: str, text: str, output: type):
        self.calls.append((system, parse_rendered(text), output))
        answer = self.answers[output.__name__]
        if isinstance(answer, list):
            return answer.pop(0)
        if callable(answer) and not isinstance(answer, type):
            return answer(sum(1 for _, _, kind in self.calls if kind is output))
        return answer

    def of(self, output: type) -> list[tuple[str, dict]]:
        return [(system, message) for system, message, kind in self.calls if kind is output]


def plan(relevant=(), steps=()) -> dict:
    return {
        "status": "COMPLETED", "task_summary": "fix login", "repository_summary": "a web app",
        "selected_approach": "small fix", "relevant_files": [{"path": p} for p in relevant],
        "implementation_plan": [{"step": 1, "description": "change it", "files": list(steps)}],
        "risks": ["left out for development"],
    }


def draft(*changes: tuple[str, str], **extra) -> DevelopmentDraft:
    return DevelopmentDraft(implementation_summary="done",
                            files=[FileChange(path=p, content=c, summary=f"change {p}") for p, c in changes], **extra)


def task(**fields) -> str:
    return json.dumps({"request": "Fix the login", "repo": REPO, **fields})


def code_review_report(**overrides) -> CodeReviewReport:
    fields = {"status": "COMPLETED", "review_scope": "the diff", "summary": "s", "decision": "APPROVED"}
    return CodeReviewReport.model_validate({**fields, **overrides})


def assessment(**overrides) -> SecurityAssessment:
    fields = {"status": "COMPLETED", "assessment_scope": "the diff", "summary": "s", "overall_risk": "low"}
    return SecurityAssessment.model_validate({**fields, **overrides})


def a_finding(id_: str, severity: str = "low", **extra) -> dict:
    return {"id": id_, "severity": severity, "category": "c", "title": f"title {id_}", "description": "why",
            "recommendation": "how", "file": "src/app.py", "start_line": 3, **extra}


def room_for(system_prompt: str, output: type, chars: int) -> int:
    """A prompt limit that leaves about `chars` beyond the agent's instructions."""
    rules = "\n\n".join((system_prompt, stage.DATA_RULE, stage.ISSUE_RULE, stage.RECHECK_RULE))
    return llm.prompt_chars(rules, "", output) + chars


def big_diff(files: int = 3, lines: int = 200) -> str:
    out = []
    for f in range(files):
        out.append(f"diff --git a/f{f}.py b/f{f}.py\n--- a/f{f}.py\n+++ b/f{f}.py\n@@ -1,1 +1,{lines} @@\n")
        out.extend(f"+value_{f}_{i} = {i}  # " + "z" * 40 + "\n" for i in range(lines))
    return "".join(out)


class AgentTest(unittest.TestCase):
    """GitHub mocked, a test token and the default branch prefix set, and a large prompt limit."""

    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {
            "GITHUB_TOKEN": "test-token-not-real", "GITHUB_BRANCH_PREFIX": "patchpilot/", "EXTRA_PROTECTED_PATHS": "",
        }))
        self.gh = {}
        for name, value in {
            "get_default_branch": "main",
            "list_files": [],
            "read_file": "",
            "get_issue": ISSUE,
            "get_diff": "",
            "require_head": None,
            "create_branch": "base-sha",
            "write_file": "commit-sha",
            "open_pull_request": {"number": 42, "url": "https://github.com/octo/app/pull/42", "created": True},
        }.items():
            self.gh[name] = self.enterContext(mock.patch.object(github, name, new=AsyncMock(return_value=value)))
        self.limit = self.enterContext(mock.patch.object(llm, "prompt_limit_chars", return_value=BIG_LIMIT))

    def use_llm(self, **answers) -> FakeLLM:
        fake = FakeLLM(**answers)
        self.enterContext(mock.patch.object(llm, "call_llm", new=fake))
        return fake

    def repo_files(self, files: dict[str, str]) -> None:
        self.gh["list_files"].return_value = list(files)
        self.gh["read_file"].side_effect = lambda repo, path, ref: files[path]

    def assert_nothing_written(self) -> None:
        self.gh["create_branch"].assert_not_awaited()
        self.gh["write_file"].assert_not_awaited()
        self.gh["open_pull_request"].assert_not_awaited()


# ---------- Analysis and planning ----------

class Planning(AgentTest):
    def test_returns_the_plan_made_from_the_whole_issue_and_the_chosen_files(self):
        long_issue = {**ISSUE, "body": "b" * (stage.ISSUE_EXCERPT_CHARS + 100)}
        self.gh["get_issue"].return_value = long_issue
        self.repo_files({"src/app.py": "def login(): ...\n", "README.md": "# app\n", "package-lock.json": "{}"})
        the_plan = ImplementationPlan.model_validate(plan(["src/app.py"]))
        fake = self.use_llm(FileSelection=stage.FileSelection(paths=["src/app.py", "nope.py"], reason="r"),
                            ImplementationPlan=the_plan)
        result = asyncio.run(planning.run(task(issue=7)))
        self.assertIs(result, the_plan)
        self.gh["get_issue"].assert_awaited_once_with(REPO, 7)
        self.gh["list_files"].assert_awaited_once_with(REPO, "main")

        _, pick = fake.of(stage.FileSelection)[0]
        self.assertIn("Issue #7: Login fails", pick["task"])
        self.assertNotIn("package-lock.json", pick["file_list"])
        system, material = fake.of(ImplementationPlan)[0]
        self.assertEqual(material["issue"]["body"], long_issue["body"])  # planning reads all of it
        self.assertEqual(material["files"], {"src/app.py": "def login(): ...\n"})
        self.assertNotIn("all_file_paths", material)  # the whole list was only used to choose files
        self.assertEqual(material["nearby_files"], "src/: app.py")  # what sits next to the chosen file
        self.assertEqual((material["repository"], material["branch"]), (REPO, "main"))
        self.assertIn(stage.DATA_RULE, system)
        self.assertIn(".github/", system)  # the protected patterns are in the rules

    def test_without_an_issue_the_request_alone_is_planned(self):
        self.repo_files({"a.py": "x"})
        fake = self.use_llm(FileSelection=stage.FileSelection(paths=["a.py"], reason="r"),
                            ImplementationPlan=ImplementationPlan.model_validate(plan(["a.py"])))
        asyncio.run(planning.run(task()))
        self.gh["get_issue"].assert_not_awaited()
        self.assertEqual(fake.of(stage.FileSelection)[0][1]["task"], "Fix the login")
        self.assertIsNone(fake.of(ImplementationPlan)[0][1].get("issue"))  # empty values are not sent

    def test_a_refused_issue_stops_before_any_model_call(self):
        self.gh["get_issue"].side_effect = github.GitHubError("#7 is a pull request, not an issue")
        fake = self.use_llm()
        with self.assertRaises(github.GitHubError):
            asyncio.run(planning.run(task(issue=7)))
        self.assertEqual(fake.calls, [])

    def test_extra_protected_patterns_are_in_the_rules(self):
        with mock.patch.dict(os.environ, {"EXTRA_PROTECTED_PATHS": "deploy/*.yml"}):
            self.assertIn("deploy/*.yml", planning.scope_rule())


# ---------- Development and testing ----------

class Development(AgentTest):
    def setUp(self) -> None:
        super().setUp()
        self.files = {"src/app.py": "old app\n", "README.md": "# app\n", "package.json": "{}"}
        self.repo_files(self.files)
        self.gh["write_file"].side_effect = lambda repo, branch, path, content, message: f"sha-{path}"

    def run_dev(self, **fields):
        fields.setdefault("previous_stage", "analysis_planning")
        fields.setdefault("previous_result", plan(["src/app.py"], ["src/new.py"]))
        return asyncio.run(development.run(task(branch=BRANCH, **fields)))

    def test_writes_the_plans_files_on_a_new_branch(self):
        fake = self.use_llm(DevelopmentDraft=draft(("src/app.py", "new app\n"), ("src/new.py", "new file\n"),
                                                   known_issues=["k"], unresolved_items=["u"]))
        result = self.run_dev(issue=7)
        self.assertEqual(result.status, AgentStatus.COMPLETED)
        self.gh["require_head"].assert_not_awaited()
        self.gh["create_branch"].assert_awaited_once_with(REPO, BRANCH, "main")
        self.assertEqual([c.args for c in self.gh["write_file"].await_args_list], [
            (REPO, BRANCH, "src/app.py", "new app\n", "change src/app.py"),
            (REPO, BRANCH, "src/new.py", "new file\n", "change src/new.py"),
        ])
        self.assertEqual(result.files_modified, ["src/app.py"])
        self.assertEqual(result.files_created, ["src/new.py"])
        self.assertEqual([(c.path, c.change_type) for c in result.changes],
                         [("src/app.py", "modified"), ("src/new.py", "created")])
        self.assertEqual((result.branch, result.head_commit), (BRANCH, "sha-src/new.py"))
        self.assertEqual((result.known_issues, result.unresolved_items), (["k"], ["u"]))
        self.assertTrue(result.environment_limitations)

        system, material = fake.of(DevelopmentDraft)[0]
        self.assertEqual(material["files_you_may_change"], ["src/app.py", "src/new.py"])
        self.assertEqual(material["files"], {"src/app.py": "old app\n"})  # only existing files are read
        self.assertEqual(material["issue"]["number"], 7)
        self.assertNotIn("risks", material["plan"])  # only what development needs
        self.assertIn(development.WRITE_RULE, system)

    def test_protected_files_named_in_the_plan_may_not_be_changed(self):
        fake = self.use_llm(DevelopmentDraft=draft(("src/app.py", "new\n")))
        self.run_dev(previous_result=plan(["src/app.py", "package.json"], [".github/workflows/ci.yml", "Dockerfile"]))
        self.assertEqual(fake.of(DevelopmentDraft)[0][1]["files_you_may_change"], ["src/app.py"])

    def test_a_plan_naming_only_protected_files_fails_before_any_model_call(self):
        fake = self.use_llm()
        result = self.run_dev(previous_result=plan(["package.json"], [".github/workflows/ci.yml"]))
        self.assertEqual(result.status, AgentStatus.FAILED)
        self.assertEqual(fake.calls, [])
        self.assert_nothing_written()
        self.assertEqual(len(result.unresolved_items), 2)
        self.assertTrue(all("protected pattern" in item for item in result.unresolved_items))

    def test_a_path_the_plan_does_not_name_is_refused_and_asked_again(self):
        fake = self.use_llm(DevelopmentDraft=[
            draft(("src/app.py", "new\n"), ("src/other.py", "x\n")),
            draft(("src/app.py", "new\n")),
        ])
        result = self.run_dev()
        self.assertEqual(result.status, AgentStatus.COMPLETED)
        (first_system, _), (retry_system, again) = fake.of(DevelopmentDraft)
        self.assertIn(development.RETRY_RULE, retry_system)
        self.assertNotIn(development.RETRY_RULE, first_system)
        self.assertEqual(list(again["problems_in_your_last_answer"]), ["src/other.py"])
        self.assertIn("plan does not name it", again["problems_in_your_last_answer"]["src/other.py"])
        self.assertEqual([c.args[2] for c in self.gh["write_file"].await_args_list], ["src/app.py"])

    def test_a_model_that_keeps_changing_other_files_gets_nothing_written(self):
        fake = self.use_llm(DevelopmentDraft=draft(("src/app.py", "new\n"), ("Dockerfile", "FROM evil\n"),
                                                   unresolved_items=["from the model"]))
        result = self.run_dev()
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(result.status, AgentStatus.FAILED)
        self.assert_nothing_written()
        self.assertTrue(result.unresolved_items[0].startswith("Dockerfile: "))
        self.assertIn("protected pattern", result.unresolved_items[0])
        self.assertEqual(result.unresolved_items[-1], "from the model")

    def test_refused_paths_are_not_asked_again_when_the_retry_does_not_fit(self):
        fake = self.use_llm(DevelopmentDraft=draft(("src/other.py", "x\n")))
        self.limit.return_value = llm.prompt_chars("", "", DevelopmentDraft) + 50_000
        real_chars = llm.prompt_chars
        with mock.patch.object(llm, "prompt_chars",
                               side_effect=lambda s, t, o: BIG_LIMIT if "problems_in_your_last_answer" in t else real_chars(s, t, o)):
            result = self.run_dev()
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(result.status, AgentStatus.FAILED)
        self.assert_nothing_written()

    def test_a_path_that_escapes_the_repository_is_refused(self):
        self.use_llm(DevelopmentDraft=draft(("src/../../etc/passwd", "x"), ("/abs.py", "x")))
        result = self.run_dev()
        self.assertEqual(result.status, AgentStatus.FAILED)
        self.assert_nothing_written()

    def test_the_branch_head_is_checked_and_an_existing_branch_is_carried_on(self):
        self.use_llm(DevelopmentDraft=draft(("src/app.py", "new\n")))
        result = self.run_dev(expected_head="abc123")
        self.gh["require_head"].assert_awaited_once_with(REPO, BRANCH, "abc123")
        self.gh["create_branch"].assert_not_awaited()
        self.gh["write_file"].assert_awaited_once()
        self.assertEqual(result.status, AgentStatus.COMPLETED)

    def test_a_branch_that_moved_stops_before_any_model_call(self):
        self.gh["require_head"].side_effect = github.GitHubError("branch has changed")
        fake = self.use_llm()
        with self.assertRaises(github.GitHubError):
            self.run_dev(expected_head="abc123")
        self.assertEqual(fake.calls, [])
        self.assert_nothing_written()

    def test_branch_checks(self):
        self.use_llm()
        with self.assertRaises(RuntimeError):
            asyncio.run(development.run(task()))
        for branch in ("main", "patchpilot/", "feature/x"):
            with self.subTest(branch=branch), self.assertRaises(github.GitHubError):
                asyncio.run(development.run(task(branch=branch)))
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": ""}), self.assertRaises(github.GitHubError):
            self.run_dev()
        self.assert_nothing_written()

    def test_no_changes_or_too_many_fail_without_writing(self):
        many = [(f"src/f{i}.py", "x") for i in range(development.MAX_CHANGED_FILES + 1)]
        for answer, named in ((draft(), ["src/app.py"]), (draft(*many), [p for p, _ in many])):
            with self.subTest(files=len(answer.files)):
                self.use_llm(DevelopmentDraft=answer, FileSelection=stage.FileSelection(paths=[], reason="r"))
                result = self.run_dev(previous_result=plan(named))
                self.assertEqual(result.status, AgentStatus.FAILED)
                self.assert_nothing_written()

    def test_a_file_too_large_to_write_stops_before_the_branch_is_created(self):
        self.use_llm(DevelopmentDraft=draft(("src/app.py", "x" * (github.MAX_FILE_CHARS + 1))))
        with self.assertRaises(github.GitHubError):
            self.run_dev()
        self.assert_nothing_written()

    def test_the_same_path_twice_is_written_once_with_the_last_content(self):
        self.use_llm(DevelopmentDraft=draft(("src/app.py", "first\n"), ("src/app.py", "second\n")))
        self.run_dev()
        self.gh["write_file"].assert_awaited_once()
        self.assertEqual(self.gh["write_file"].await_args.args[3], "second\n")

    def test_without_a_usable_plan_the_model_chooses_the_files(self):
        fake = self.use_llm(FileSelection=stage.FileSelection(paths=["src/app.py"], reason="r"),
                            DevelopmentDraft=draft(("src/app.py", "new\n"), ("README.md", "x")))
        result = self.run_dev(previous_result={"not": "a plan"})
        _, material = fake.of(DevelopmentDraft)[0]
        self.assertEqual(material["plan"], {"not": "a plan"})
        self.assertEqual(material["files_you_may_change"], ["src/app.py"])
        self.assertEqual(result.status, AgentStatus.FAILED)  # README.md was not chosen, so it is refused
        self.assert_nothing_written()

    # Fixed (was a bug): agents/development_testing_agent/logic.py:290. Commit messages are the model's
    # change summaries, written as they came. GitHub closes an issue when a commit whose message
    # says "Fixes #7" reaches the default branch, so a merged PatchPilot change can close the
    # issue, although the release stage removes closing keywords from the pull request for
    # exactly that reason (integration_release_agent/logic.py no_closing_keywords).
    def test_commit_messages_close_no_issue(self):
        answer = DevelopmentDraft(implementation_summary="done",
                                  files=[FileChange(path="src/app.py", content="new\n", summary="Fixes #7: login")])
        self.use_llm(DevelopmentDraft=answer)
        self.run_dev(issue=7)
        message = self.gh["write_file"].await_args.args[4]
        self.assertEqual(release.no_closing_keywords(message), message)


class DevelopmentRework(AgentTest):
    def setUp(self) -> None:
        super().setUp()
        on_branch = {"src/app.py": "app v2\n", "src/new.py": "new v1\n", "README.md": "# app\n"}
        self.gh["list_files"].side_effect = lambda repo, ref: list(on_branch) if ref == BRANCH else ["src/app.py", "README.md"]
        self.gh["read_file"].side_effect = lambda repo, path, ref: on_branch[path]
        self.gh["write_file"].side_effect = lambda repo, branch, path, content, message: f"sha-{path}"

    def rework(self, **overrides) -> dict:
        findings = [
            GateFinding(id="R0-security-F1", stage="security", severity="high", title="SQL injection",
                        file="src/app.py", line=3, description="BLOCKING-DESC", recommendation="params", blocking=True),
            GateFinding(id="R0-code_review-F2", stage="code_review", severity="low", title="NONBLOCKING-TITLE",
                        file="README.md", description="NONBLOCKING-DESC", recommendation="r"),
        ]
        return {"round": 1, "max_rounds": 2, "findings": [f.model_dump(mode="json") for f in findings],
                "plan": plan(["src/app.py"]), "changed_files": ["src/app.py", "src/new.py"], **overrides}

    def run_rework(self, **rework):
        return asyncio.run(development.run(task(branch=BRANCH, issue=7, expected_head="head-1",
                                                rework=self.rework(**rework))))

    def test_fixes_are_written_to_the_same_branch(self):
        fake = self.use_llm(DevelopmentDraft=draft(("src/app.py", "app v3\n")))
        result = self.run_rework()
        self.gh["require_head"].assert_awaited_once_with(REPO, BRANCH, "head-1")
        self.gh["create_branch"].assert_not_awaited()
        self.assertEqual(self.gh["read_file"].await_args_list[0].args, (REPO, "src/app.py", BRANCH))
        self.gh["write_file"].assert_awaited_once()
        self.assertEqual(self.gh["write_file"].await_args.args[:4], (REPO, BRANCH, "src/app.py", "app v3\n"))
        self.assertEqual(result.files_modified, ["src/app.py"])  # relative to the default branch
        self.assertEqual(result.status, AgentStatus.COMPLETED)

        system, material = fake.of(DevelopmentDraft)[0]
        self.assertIn(development.REWORK_RULE, system)
        self.assertEqual(material["round"], "1 of 2")
        self.assertEqual(material["files_you_may_change"], ["src/app.py", "src/new.py"])
        self.assertEqual(set(material["files"]), {"src/app.py", "src/new.py", "README.md"})
        self.assertEqual([f["id"] for f in material["findings_to_fix"]], ["R0-security-F1", "R0-code_review-F2"])
        self.assertEqual(material["findings_to_fix"][1]["description"], "NONBLOCKING-DESC")

    def test_a_file_written_in_an_earlier_round_is_reported_as_created(self):
        self.use_llm(DevelopmentDraft=draft(("src/new.py", "new v2\n")))
        result = self.run_rework()
        self.assertEqual(result.files_created, ["src/new.py"])

    def test_when_findings_do_not_fit_the_explanations_of_non_blocking_ones_go_first(self):
        fake = self.use_llm(DevelopmentDraft=draft(("src/app.py", "app v3\n")))
        for marker, expected in (("NONBLOCKING-DESC", "blocking"), ("NONBLOCKING-TITLE", "blocking_only")):
            with self.subTest(detail=expected), mock.patch.object(
                    llm, "prompt_chars", side_effect=lambda s, t, o, m=marker: BIG_LIMIT + 1 if m in t else 0):
                fake.calls.clear()
                self.run_rework()
                findings = fake.of(DevelopmentDraft)[0][1]["findings_to_fix"]
                self.assertEqual(findings[0]["description"], "BLOCKING-DESC")  # blocking ones keep it
                if expected == "blocking":
                    self.assertEqual(len(findings), 2)
                    self.assertNotIn("description", findings[1])
                else:
                    self.assertEqual([f["id"] for f in findings], ["R0-security-F1"])

    def test_a_refused_change_writes_nothing_and_is_listed_for_a_person(self):
        self.use_llm(DevelopmentDraft=draft(("README.md", "x"), unresolved_items=["F2 needs a file outside the plan"]))
        result = self.run_rework()
        self.assertEqual(result.status, AgentStatus.COMPLETED)  # the gates decide, not this stage
        self.assert_nothing_written()
        self.assertEqual(result.branch, BRANCH)
        self.assertEqual(result.unresolved_items[0], "F2 needs a file outside the plan")
        self.assertTrue(any("nothing was written" in item for item in result.unresolved_items))
        self.assertTrue(any(item.startswith("README.md: ") for item in result.unresolved_items))

    def test_no_changes_in_a_rework_round_is_not_a_failure(self):
        self.use_llm(DevelopmentDraft=draft())
        result = self.run_rework()
        self.assertEqual(result.status, AgentStatus.COMPLETED)
        self.assert_nothing_written()
        self.assertIn("no file changes", result.unresolved_items[-1])


# ---------- Code review ----------

class CodeReview(AgentTest):
    def setUp(self) -> None:
        super().setUp()
        self.gh["get_diff"].return_value = "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n+x = 1\n"

    def run_review(self, **fields):
        return asyncio.run(code_review.run(task(branch=BRANCH, issue=7, **fields)))

    def test_a_diff_that_fits_is_reviewed_in_one_call(self):
        fake = self.use_llm(CodeReviewReport=code_review_report())
        result = self.run_review(previous_stage="development_testing", previous_result={"branch": BRANCH})
        self.assertEqual(result, code_review_report())
        [(system, message)] = fake.of(CodeReviewReport)
        self.assertIn(stage.ISSUE_RULE, system)
        self.assertNotIn(stage.RECHECK_RULE, system)
        self.assertEqual(message["previous_report"], {"branch": BRANCH})
        self.assertEqual(message["issue"]["number"], 7)
        self.assertIn("x = 1", message["diff"])
        self.assertNotIn("earlier_findings", message)

    def test_a_recheck_gives_the_earlier_findings_and_the_rule(self):
        earlier = GateFinding(id="R0-code_review-F1", stage="code_review", severity="high", title="bug", blocking=True)
        fake = self.use_llm(CodeReviewReport=code_review_report())
        self.run_review(earlier_findings=[earlier.model_dump(mode="json")])
        [(system, message)] = fake.of(CodeReviewReport)
        self.assertTrue(system.endswith(stage.RECHECK_RULE))
        self.assertEqual([f["id"] for f in message["earlier_findings"]], ["R0-code_review-F1"])
        self.assertNotIn("blocking", message["earlier_findings"][0])

    def test_material_too_large_is_reviewed_in_parts_and_merged(self):
        self.gh["get_diff"].return_value = big_diff()
        self.limit.return_value = room_for(code_review.SYSTEM_PROMPT, CodeReviewReport, 6_000)

        def part(n: int) -> CodeReviewReport:
            return code_review_report(
                status="PARTIAL" if n == 2 else "COMPLETED",
                summary=f"part {n}",
                decision="CHANGES_REQUESTED" if n == 2 else "APPROVED",
                findings=[a_finding("F1")],
                earlier_findings_status=[{"id": "A", "status": "still_open" if n == 1 else "resolved"}],
                limitations=["same limitation"],
            )

        fake = self.use_llm(CodeReviewReport=part)
        result = self.run_review()
        parts = len(fake.of(CodeReviewReport))
        self.assertGreater(parts, 2)
        self.assertEqual(result.status, AgentStatus.PARTIAL)
        self.assertEqual(result.decision, "CHANGES_REQUESTED")
        self.assertEqual(result.review_scope, f"the diff (reviewed in {parts} parts)")
        self.assertEqual([f.id for f in result.findings], [f"P{n}-F1" for n in range(1, parts + 1)])
        self.assertEqual([(v.id, v.status) for v in result.earlier_findings_status], [("A", "still_open")])
        self.assertEqual(result.limitations, ["same limitation", stage.parts_limitation(parts)])
        self.assertTrue(result.summary.startswith("Part 1: part 1\nPart 2: part 2"))

    def test_the_strictest_decision_wins(self):
        decisions = ["APPROVED_WITH_COMMENTS", "BLOCKED", "CHANGES_REQUESTED", "APPROVED"]
        merged = code_review.merge([code_review_report(decision=d) for d in decisions])
        self.assertEqual(merged.decision, "BLOCKED")


# ---------- Security ----------

class Security(AgentTest):
    def setUp(self) -> None:
        super().setUp()
        self.gh["get_diff"].return_value = "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n+q = f'SELECT {x}'\n"

    def run_security(self, **fields):
        return asyncio.run(security.run(task(branch=BRANCH, **fields)))

    def test_the_code_review_report_is_passed_on_in_short_form(self):
        review_report = code_review_report(decision="CHANGES_REQUESTED", observations=["long text"],
                                           findings=[a_finding("F1", "medium", evidence="EVIDENCE")])
        fake = self.use_llm(SecurityAssessment=assessment())
        self.run_security(previous_stage="code_review", previous_result=review_report.model_dump(mode="json"))
        [(system, message)] = fake.of(SecurityAssessment)
        self.assertEqual(message["previous_report"], {
            "decision": "CHANGES_REQUESTED", "summary": "s",
            "findings": [{"id": "F1", "severity": "medium", "category": "c", "title": "title F1",
                          "file": "src/app.py", "start_line": 3, "end_line": None}],
        })
        self.assertNotIn(stage.RECHECK_RULE, system)

    def test_other_earlier_reports_are_passed_on_as_they_came(self):
        self.assertEqual(security.earlier_report("development_testing", {"a": 1}), {"a": 1})
        self.assertEqual(security.earlier_report("code_review", {"not": "a review"}), {"not": "a review"})
        self.assertIsNone(security.earlier_report(None, None))

    def test_a_recheck_gives_the_earlier_findings_and_the_rule(self):
        earlier = GateFinding(id="R0-security-F1", stage="security", severity="critical", title="RCE", blocking=True)
        fake = self.use_llm(SecurityAssessment=assessment())
        self.run_security(earlier_findings=[earlier.model_dump(mode="json")])
        [(system, message)] = fake.of(SecurityAssessment)
        self.assertTrue(system.endswith(stage.RECHECK_RULE))
        self.assertEqual(message["earlier_findings"][0]["id"], "R0-security-F1")

    def test_material_too_large_is_assessed_in_parts_and_merged(self):
        self.gh["get_diff"].return_value = big_diff()
        self.limit.return_value = room_for(security.SYSTEM_PROMPT, SecurityAssessment, 6_000)
        risks = {1: "low", 2: "High: injection", 3: "medium"}

        def part(n: int) -> SecurityAssessment:
            return assessment(status="FAILED" if n == 3 else "COMPLETED", overall_risk=risks.get(n, "none"),
                              findings=[a_finding("S1", "high")], secret_assessment=["no secrets"],
                              earlier_findings_status=[{"id": "B", "status": "resolved"}])

        fake = self.use_llm(SecurityAssessment=part)
        result = self.run_security()
        parts = len(fake.of(SecurityAssessment))
        self.assertGreater(parts, 2)
        self.assertEqual(result.status, AgentStatus.FAILED)
        self.assertEqual(result.overall_risk, "High: injection")
        self.assertEqual(result.assessment_scope, f"the diff (assessed in {parts} parts)")
        self.assertEqual([f.id for f in result.findings], [f"P{n}-S1" for n in range(1, parts + 1)])
        self.assertEqual(result.secret_assessment, ["no secrets"])
        self.assertEqual([(v.id, v.status) for v in result.earlier_findings_status], [("B", "resolved")])
        self.assertEqual(result.limitations, [stage.parts_limitation(parts)])

    def test_the_highest_risk_named_wins(self):
        merged = security.merge([assessment(overall_risk=r) for r in ("Low", "CRITICAL issue", "moderate")])
        self.assertEqual(merged.overall_risk, "CRITICAL issue")


# ---------- Integration and release ----------

def release_draft(**overrides) -> ReleaseDraft:
    fields = {"pr_title": "Fix the login", "pr_description": "Changes the login.", "integration_summary": "ok"}
    return ReleaseDraft(**{**fields, **overrides})


def passed_gates_with_open_finding() -> GateSummary:
    review_report = code_review_report(decision="APPROVED_WITH_COMMENTS",
                                       findings=[a_finding("F1", "low", title="naming `x`\nhere")])
    return gates.evaluate(review=review_report.model_dump(mode="json"),
                          security=assessment().model_dump(mode="json"))


class Release(AgentTest):
    def setUp(self) -> None:
        super().setUp()
        self.diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n-x = 0\n+x = 1\n+y = 2\n"
        self.gh["get_diff"].return_value = self.diff

    def run_release(self, summary: GateSummary | None = None, **fields):
        if summary is not None:
            fields["gates"] = summary.model_dump(mode="json")
        return asyncio.run(release.run(task(branch=BRANCH, **fields)))

    def test_opens_the_pull_request_with_the_models_words_and_the_codes_notes(self):
        fake = self.use_llm(ReleaseDraft=release_draft(
            pr_title="Fixes #7: login", pr_description="This fixes #7 and Closes: octo/app#8."))
        result = self.run_release(passed_gates_with_open_finding(), issue=7)

        self.gh["open_pull_request"].assert_awaited_once()
        repo, head, base, title, description = self.gh["open_pull_request"].await_args.args
        self.assertEqual((repo, head, base, title), (REPO, BRANCH, "main", "Refs #7: login"))
        self.assertTrue(description.startswith("Refs #7\n\nThis Refs #7 and Refs octo/app#8."))
        self.assertIn("### Open findings (not blocking)", description)
        self.assertIn("- `[code_review] low: naming 'x' here (src/app.py:3)`", description)
        self.assertLessEqual(len(description), github.MAX_TEXT_CHARS)

        self.assertEqual(result.status, AgentStatus.COMPLETED)
        self.assertEqual(result.readiness, ReleaseReadiness.READY_WITH_WARNINGS)
        self.assertEqual((result.pull_request.number, result.pull_request.created, result.pull_request.title),
                         (42, True, "Refs #7: login"))
        self.assertEqual(result.git_operations, [f"opened pull request #42 from {BRANCH} into main"])
        self.assertEqual((result.source_branch, result.target_branch, result.changeset_valid), (BRANCH, "main", True))
        self.assertTrue(any("open finding" in reason for reason in result.readiness_reasons))

        [(system, material)] = fake.of(ReleaseDraft)
        self.assertEqual(material["diff"], self.diff)
        self.assertEqual(material["issue"], {"number": 7, "title": "Login fails"})
        self.assertIn(release.PR_RULE, system)

    def test_a_failed_gate_opens_no_pull_request(self):
        blocking = assessment(findings=[a_finding("S1", "critical")])
        fake = self.use_llm()
        result = self.run_release(gates.evaluate(security=blocking.model_dump(mode="json")), issue=7)
        self.assertEqual(result.status, AgentStatus.BLOCKED)
        self.assertEqual(result.readiness, ReleaseReadiness.BLOCKED)
        self.assertEqual(fake.calls, [])
        self.gh["get_issue"].assert_not_awaited()
        self.assert_nothing_written()
        self.assertEqual(result.security_gate.status, "failed")
        self.assertEqual(result.pending_actions, ["Fix [security] critical: title S1 (src/app.py:3)"])

    def test_a_blocked_review_opens_no_pull_request(self):
        self.use_llm()
        summary = gates.evaluate(review=code_review_report(decision="BLOCKED").model_dump(mode="json"))
        result = self.run_release(summary)
        self.assertEqual(result.readiness, ReleaseReadiness.BLOCKED)
        self.assertEqual(result.pending_actions, ["Fix what the failed gate reports, then run again."])
        self.assert_nothing_written()

    def test_without_gates_the_security_report_received_is_gated(self):
        self.use_llm()
        high = assessment(findings=[a_finding("S1", "high")]).model_dump(mode="json")
        result = self.run_release(previous_stage="security", previous_result=high)
        self.assertEqual(result.readiness, ReleaseReadiness.BLOCKED)
        self.assert_nothing_written()

    def test_a_branch_without_changes_opens_no_pull_request(self):
        self.gh["get_diff"].return_value = "\n"
        fake = self.use_llm()
        result = self.run_release(passed_gates_with_open_finding())
        self.assertEqual(result.readiness, ReleaseReadiness.NOT_READY)
        self.assertFalse(result.changeset_valid)
        self.assertEqual(fake.calls, [])
        self.assert_nothing_written()

    def test_the_branch_head_is_checked_first(self):
        self.use_llm(ReleaseDraft=release_draft())
        self.run_release(passed_gates_with_open_finding(), expected_head="abc")
        self.gh["require_head"].assert_awaited_once_with(REPO, BRANCH, "abc")
        self.gh["require_head"].side_effect = github.GitHubError("branch has changed")
        self.gh["open_pull_request"].reset_mock()
        with self.assertRaises(github.GitHubError):
            self.run_release(passed_gates_with_open_finding(), expected_head="abc")
        self.gh["open_pull_request"].assert_not_awaited()

    def test_branch_checks(self):
        self.use_llm()
        with self.assertRaises(RuntimeError):
            asyncio.run(release.run(task()))
        with self.assertRaises(github.GitHubError):
            asyncio.run(release.run(task(branch="main")))
        self.assert_nothing_written()

    def test_an_empty_title_gets_a_plain_one(self):
        self.use_llm(ReleaseDraft=release_draft(pr_title="  "))
        result = self.run_release(passed_gates_with_open_finding())
        self.assertEqual(self.gh["open_pull_request"].await_args.args[3], f"PatchPilot: {BRANCH}")
        self.assertEqual(result.pull_request.title, f"PatchPilot: {BRANCH}")
        self.assertFalse(self.gh["open_pull_request"].await_args.args[4].startswith("Refs #"))  # no issue

    def test_a_diff_too_large_is_described_from_line_counts(self):
        fake = self.use_llm(ReleaseDraft=release_draft())
        self.limit.return_value = 0
        self.run_release(passed_gates_with_open_finding())
        [(_, material)] = fake.of(ReleaseDraft)
        self.assertNotIn("diff", material)
        self.assertEqual(material["changed_files"], [{"file": "a.py", "added": 2, "removed": 1}])

    def test_closing_keywords_become_references(self):
        for text, expected in (("Fixes #12", "Refs #12"), ("closed: o/r#3", "Refs o/r#3"),
                               ("RESOLVES #1 and fix #2", "Refs #1 and Refs #2"), ("prefix #4", "prefix #4")):
            with self.subTest(text=text):
                self.assertEqual(release.no_closing_keywords(text), expected)

    # Fixed (was a bug): agents/integration_release_agent/logic.py:126-127. The findings section is not capped,
    # and when it is longer than MAX_TEXT_CHARS `room` is negative, so `[:room]` keeps most of the
    # model's text instead of none of it. The description is then over GitHub's limit, and
    # open_pull_request refuses it after the gates passed.
    def test_the_description_stays_within_the_limit_with_many_open_findings(self):
        many = [GateFinding(id=f"R0-code_review-F{i}", stage="code_review", severity="low", title="t" * 400)
                for i in range(100)]
        summary = GateSummary(passed=True, open=many)
        self.use_llm(ReleaseDraft=release_draft(pr_description="d" * 5_000))
        self.run_release(summary)
        self.assertLessEqual(len(self.gh["open_pull_request"].await_args.args[4]), github.MAX_TEXT_CHARS)


if __name__ == "__main__":
    unittest.main()
