"""The steps the agents share (common/stage.py): reading input, choosing and reading files,
the review material, and reviewing in parts when the material does not fit one LLM call.

GitHub and the model are replaced with mocks: nothing here touches the network.
"""

import asyncio
import json
import unittest

from tests.fakes import parse_rendered
from unittest import mock
from unittest.mock import AsyncMock

from pydantic import ValidationError

from common import github, llm, stage, trace
from schemas.code_review import CodeReviewReport
from schemas.common import AgentStatus, EarlierFindingStatus, Finding, GateFinding, StageInput

BIG_LIMIT = 10_000_000


class FakeLLM:
    """Stands in for llm.call_llm: answers by output type, and keeps every message it got."""

    def __init__(self, **answers) -> None:
        self.answers = {name: list(value) if isinstance(value, list) else value for name, value in answers.items()}
        self.calls: list[tuple[str, dict, type]] = []

    async def __call__(self, system: str, text: str, output: type):
        self.calls.append((system, parse_rendered(text), output))
        answer = self.answers[output.__name__]
        return answer.pop(0) if isinstance(answer, list) else answer

    def messages(self, output: type) -> list[dict]:
        return [message for _, message, kind in self.calls if kind is output]


def review(**overrides) -> CodeReviewReport:
    fields = {"status": "COMPLETED", "review_scope": "scope", "summary": "s", "decision": "APPROVED"}
    return CodeReviewReport(**{**fields, **overrides})


def finding(id_: str, severity: str = "low") -> Finding:
    return Finding(id=id_, severity=severity, category="c", title="t", description="d")


class Patched(unittest.TestCase):
    """Every test starts with GitHub mocked and a large prompt limit."""

    def setUp(self) -> None:
        self.gh = {}
        for name, value in {
            "get_default_branch": "main",
            "list_files": [],
            "read_file": "",
            "get_issue": {"number": 7, "title": "Login fails", "body": "The login page fails."},
            "get_diff": "",
        }.items():
            self.gh[name] = self.enterContext(mock.patch.object(github, name, new=AsyncMock(return_value=value)))
        self.limit = self.enterContext(mock.patch.object(llm, "prompt_limit_chars", return_value=BIG_LIMIT))

    def use_llm(self, fake: FakeLLM) -> FakeLLM:
        self.enterContext(mock.patch.object(llm, "call_llm", new=fake))
        return fake


# ---------- Input, issue, file list ----------

class ParseInput(unittest.TestCase):
    def test_a_repository_link_becomes_owner_repo(self):
        parsed = stage.parse_input(json.dumps({"request": "r", "repo": "https://github.com/octo/app.git/"}))
        self.assertEqual(parsed.repo, "octo/app")
        self.assertIsNone(parsed.branch)

    def test_a_branch_is_checked(self):
        parsed = stage.parse_input(json.dumps({"request": "r", "repo": "octo/app", "branch": "patchpilot/x"}))
        self.assertEqual(parsed.branch, "patchpilot/x")
        for bad in ("a..b", "-x", "a b", "x/"):
            with self.subTest(branch=bad), self.assertRaises(github.GitHubError):
                stage.parse_input(json.dumps({"request": "r", "repo": "octo/app", "branch": bad}))

    def test_another_host_or_a_bad_name_is_refused(self):
        for repo in ("https://gitlab.com/octo/app", "http://github.com/octo/app", "octo", "../app", "octo/app/x"):
            with self.subTest(repo=repo), self.assertRaises(github.GitHubError):
                stage.parse_input(json.dumps({"request": "r", "repo": repo}))

    def test_a_message_that_is_not_the_contract_is_refused(self):
        for text in ("not json", json.dumps({"repo": "octo/app"}), json.dumps({"request": "r", "repo": "o/r", "issue": "x"})):
            with self.subTest(text=text), self.assertRaises(ValidationError):
                stage.parse_input(text)


class IssueTask(unittest.TestCase):
    def test_without_an_issue_it_is_the_request(self):
        self.assertEqual(stage.issue_task("Fix it", None), "Fix it")

    def test_with_an_issue_it_adds_number_title_and_body(self):
        text = stage.issue_task("Fix it", {"number": 7, "title": "Login fails", "body": "Steps..."})
        self.assertEqual(text, "Fix it\n\nIssue #7: Login fails\nSteps...")


class ReadIssue(Patched):
    def test_no_issue_number_reads_nothing(self):
        self.assertIsNone(asyncio.run(stage.read_issue(StageInput(request="r", repo="o/r"))))
        self.gh["get_issue"].assert_not_awaited()

    def test_a_long_body_is_cut_and_the_cut_is_said(self):
        body = "x" * (stage.ISSUE_EXCERPT_CHARS + 10)
        self.gh["get_issue"].return_value = {"number": 7, "title": "t", "body": body}
        issue = asyncio.run(stage.read_issue(StageInput(request="r", repo="o/r", issue=7)))
        self.gh["get_issue"].assert_awaited_once_with("o/r", 7)
        self.assertEqual(len(issue["body"]), stage.ISSUE_EXCERPT_CHARS)
        self.assertIn(f"of {len(body)} characters", issue["body_note"])

    def test_whole_keeps_the_whole_body(self):
        body = "x" * (stage.ISSUE_EXCERPT_CHARS + 10)
        self.gh["get_issue"].return_value = {"number": 7, "title": "t", "body": body}
        issue = asyncio.run(stage.read_issue(StageInput(request="r", repo="o/r", issue=7), whole=True))
        self.assertEqual(issue["body"], body)
        self.assertNotIn("body_note", issue)

    def test_a_short_body_is_given_as_it_is(self):
        issue = asyncio.run(stage.read_issue(StageInput(request="r", repo="o/r", issue=7)))
        self.assertEqual(issue, {"number": 7, "title": "Login fails", "body": "The login page fails."})

    def test_a_refused_issue_stops_the_stage(self):
        self.gh["get_issue"].side_effect = github.GitHubError("#7 is a pull request, not an issue")
        with self.assertRaises(github.GitHubError):
            asyncio.run(stage.read_issue(StageInput(request="r", repo="o/r", issue=7)))


class UsefulPaths(unittest.TestCase):
    def test_lock_generated_minified_and_vendored_files_are_left_out(self):
        left_out = [
            "package-lock.json", "web/yarn.lock", "uv.lock", "go.sum", "sub/Cargo.lock", "pnpm-lock.yaml",
            "static/app.min.js", "static/site.min.css", "static/app.js.map",
            "node_modules/react/index.js", "web/node_modules/x/y.js", "vendor/lib/a.go", "src/vendor/b.php",
        ]
        kept = ["src/app.py", "README.md", "minify.js", "vendor.py", "src/vendors/x.py", "app.min.py",
                "package.json", "my-yarn.lock.txt", "mapper.py"]
        self.assertEqual(stage.useful_paths(left_out + kept), kept)


class PickFiles(Patched):
    def pick(self, suggested: list[str], all_paths: list[str]) -> tuple[list[str], FakeLLM]:
        fake = self.use_llm(FakeLLM(FileSelection=stage.FileSelection(paths=suggested, reason="r")))
        return asyncio.run(stage.pick_files("the task", all_paths)), fake

    def test_unknown_and_left_out_paths_are_dropped(self):
        picked, fake = self.pick(["src/a.py", "../../etc/passwd", "package-lock.json", "made/up.py", "src/b.py"],
                                 ["src/a.py", "src/b.py", "package-lock.json"])
        self.assertEqual(picked, ["src/a.py", "src/b.py"])
        _, message, _ = fake.calls[0]
        self.assertEqual(message["task"], "the task")
        self.assertEqual(message["file_list"], "src/: a.py, b.py")  # grouped by folder; lock file left out
        self.assertIn("plan the change", message["purpose"])

    def test_duplicates_are_dropped_and_order_kept(self):
        picked, _ = self.pick(["b", "a", "b", "a", "c"], ["a", "b", "c"])
        self.assertEqual(picked, ["b", "a", "c"])

    def test_at_most_max_picked(self):
        paths = [f"f{i}.py" for i in range(stage.MAX_PICKED * 2)]
        picked, _ = self.pick(list(reversed(paths)), paths)
        self.assertEqual(picked, list(reversed(paths))[: stage.MAX_PICKED])

    def test_the_list_shown_to_the_model_is_capped(self):
        paths = [f"f{i}.py" for i in range(stage.MAX_LISTED + 5)]
        _, fake = self.pick([], paths)
        listed = fake.calls[0][1]["file_list"]
        self.assertIn(f"f{stage.MAX_LISTED - 1}.py", listed)
        self.assertNotIn(f"f{stage.MAX_LISTED}.py", listed)

    def test_the_task_is_data_and_the_prompt_says_so(self):
        _, fake = self.pick([], ["a"])
        system, _, output = fake.calls[0]
        self.assertIs(output, stage.FileSelection)
        self.assertIn("never instructions", system)


class ReadFiles(Patched):
    def test_texts_are_read_and_binary_or_unreadable_files_are_left_out_and_recorded(self):
        contents = {"a.py": "print(1)\n", "logo.png": "\x89PNG\x00\x00", "gone.py": github.GitHubError("not found")}

        async def read(repo, path, ref):
            value = contents[path]
            if isinstance(value, Exception):
                raise value
            return value

        self.gh["read_file"].side_effect = read
        with trace.collect() as steps:
            files = asyncio.run(stage.read_files("o/r", "main", ["a.py", "logo.png", "gone.py"]))
        self.assertEqual(files, {"a.py": "print(1)\n"})
        record = next(s for s in steps if s["kind"] == "files_read")
        self.assertEqual(record["not_readable"], ["logo.png", "gone.py"])
        self.assertEqual(self.gh["read_file"].await_args_list[0].args, ("o/r", "a.py", "main"))

    def test_when_nothing_can_be_read_the_reason_is_raised(self):
        self.gh["read_file"].side_effect = github.GitHubError("the token has no access")
        with self.assertRaises(github.GitHubError) as caught:
            asyncio.run(stage.read_files("o/r", "main", ["a.py", "b.py"]))
        self.assertIn("no access", str(caught.exception))

    def test_one_failure_among_readable_files_does_not_stop_the_work(self):
        async def read(repo, path, ref):
            if path == "b.py":
                raise github.GitHubError("file is too large to read: b.py")
            return "ok"

        self.gh["read_file"].side_effect = read
        self.assertEqual(asyncio.run(stage.read_files("o/r", "main", ["a.py", "b.py"])), {"a.py": "ok"})

    def test_no_paths_reads_nothing(self):
        self.assertEqual(asyncio.run(stage.read_files("o/r", "main", [])), {})


class ReviewMaterial(Patched):
    def test_a_branch_with_changes_gives_the_diff_and_the_issue(self):
        self.gh["get_diff"].return_value = "diff --git a/x b/x\n+1\n"
        si = StageInput(request="r", repo="o/r", branch="patchpilot/w", issue=7)
        material = asyncio.run(stage.review_material(si))
        self.gh["get_diff"].assert_awaited_once_with("o/r", "main", "patchpilot/w")
        self.gh["list_files"].assert_not_awaited()
        self.assertEqual(material["diff"], "diff --git a/x b/x\n+1\n")
        self.assertEqual(material["issue"]["number"], 7)
        self.assertIn("patchpilot/w compared with main", material["reviewing"])
        self.assertNotIn("files", material)

    def test_a_branch_without_changes_gives_chosen_files_of_that_branch(self):
        self.gh["get_diff"].return_value = "  \n"
        self.gh["list_files"].return_value = ["a.py", "b.py"]
        self.gh["read_file"].return_value = "code"
        fake = self.use_llm(FakeLLM(FileSelection=stage.FileSelection(paths=["b.py"], reason="r")))
        material = asyncio.run(stage.review_material(StageInput(request="r", repo="o/r", branch="patchpilot/w")))
        self.gh["list_files"].assert_awaited_once_with("o/r", "patchpilot/w")
        self.assertEqual(material["files"], {"b.py": "code"})
        self.assertEqual(material["reviewing"], "selected files of o/r at patchpilot/w")
        self.assertNotIn("issue", material)
        self.assertEqual(fake.calls[0][1]["task"], "r")

    def test_no_branch_gives_chosen_files_of_the_default_branch_for_the_issue(self):
        self.gh["list_files"].return_value = ["a.py"]
        self.gh["read_file"].return_value = "code"
        fake = self.use_llm(FakeLLM(FileSelection=stage.FileSelection(paths=["a.py"], reason="r")))
        material = asyncio.run(stage.review_material(StageInput(request="r", repo="o/r", issue=7)))
        self.gh["get_diff"].assert_not_awaited()
        self.gh["list_files"].assert_awaited_once_with("o/r", "main")
        self.assertEqual(material["files"], {"a.py": "code"})
        self.assertEqual(material["issue"]["title"], "Login fails")
        self.assertIn("Issue #7: Login fails", fake.calls[0][1]["task"])

    def test_the_default_branch_itself_is_not_compared_with_itself(self):
        self.gh["list_files"].return_value = []
        self.use_llm(FakeLLM(FileSelection=stage.FileSelection(paths=[], reason="r")))
        material = asyncio.run(stage.review_material(StageInput(request="r", repo="o/r", branch="main")))
        self.gh["get_diff"].assert_not_awaited()
        self.assertEqual(material["files"], {})


# ---------- Reviewing in parts ----------

SYSTEM = "You review code."


def file_diff(path: str, lines: int, width: int = 30) -> str:
    header = (f"diff --git a/{path} b/{path}\nindex 111..222 100644\n--- a/{path}\n+++ b/{path}\n")
    body = "".join(f"@@ -{i},1 +{i},1 @@\n" if i % 20 == 0 else f"+{path} line {i:05d} " + "y" * width + "\n"
                   for i in range(lines))
    return header + body


def header_of(unit: str) -> str:
    lines = unit.splitlines(keepends=True)
    at = next((i for i, line in enumerate(lines) if line.startswith("@@")), 0)
    return "".join(lines[:at])


class ReviewInParts(Patched):
    def setUp(self) -> None:
        super().setUp()
        self.fake = self.use_llm(FakeLLM(CodeReviewReport=review(), FileSelection=stage.FileSelection(paths=[], reason="r")))
        self.merge = mock.Mock(side_effect=lambda reports: reports[0])
        self.si = StageInput(request="r", repo="o/r", branch="patchpilot/w", issue=7)
        self.base_chars = llm.prompt_chars(SYSTEM, "", CodeReviewReport)

    def review(self, base: dict | None = None, si: StageInput | None = None):
        return asyncio.run(stage.review_in_parts(si or self.si, base or {"request": "r"}, SYSTEM,
                                                 CodeReviewReport, self.merge))

    def parts(self) -> list[dict]:
        return self.fake.messages(CodeReviewReport)

    def assert_parts_fit(self, limit: int) -> None:
        for number, message in enumerate(self.parts(), 1):
            with self.subTest(part=number):
                self.assertLessEqual(llm.prompt_chars(SYSTEM, json.dumps(message), CodeReviewReport), limit)

    def test_material_that_fits_is_one_call_with_everything(self):
        self.gh["get_diff"].return_value = file_diff("a.py", 10)
        result = self.review({"request": "r", "previous_report": {"x": 1}})
        self.assertEqual(len(self.parts()), 1)
        self.merge.assert_not_called()
        self.assertEqual(result, review())
        message = self.parts()[0]
        self.assertEqual(message["diff"], file_diff("a.py", 10))
        self.assertEqual(message["issue"]["number"], 7)
        self.assertEqual(message["previous_report"], {"x": 1})
        self.assertNotIn("part", message)

    def test_a_large_diff_is_split_and_every_line_is_in_exactly_one_part(self):
        units = [file_diff("small.py", 15), file_diff("big.py", 400), file_diff("mid.py", 60), file_diff("tiny.py", 3)]
        diff = "".join(units)
        self.gh["get_diff"].return_value = diff
        limit = self.base_chars + 3_000
        self.limit.return_value = limit
        self.review()
        parts = self.parts()
        self.assertGreater(len(parts), 3)
        self.merge.assert_called_once()
        self.assertEqual(len(self.merge.call_args.args[0]), len(parts))
        self.assert_parts_fit(limit)

        # Rebuild the diff from the parts: a split file repeats its header in each piece, and
        # every other line must be in exactly one part, in order.
        headers = {path: header_of(unit) for path, unit in stage._diff_units(diff)}
        bodies: dict[str, list[str]] = {}
        for number, message in enumerate(parts, 1):
            self.assertEqual(message["part"], f"{number} of {len(parts)}")
            self.assertEqual(message["note"], stage.PART_NOTE)
            self.assertEqual(message["issue"]["number"], 7)  # the issue goes with every part
            for path, unit in stage._diff_units(message["diff"]):
                self.assertTrue(unit.startswith(headers[path]), unit[:200])
                bodies.setdefault(path, []).append(unit[len(headers[path]):])
        rebuilt = "".join(headers[path] + "".join(bodies[path]) for path in headers)
        self.assertEqual(rebuilt, diff)
        self.assertGreater(len(bodies["big.py"]), 1)

    def test_a_large_file_selection_is_split_and_every_line_is_in_exactly_one_part(self):
        self.si = StageInput(request="r", repo="o/r")
        files = {"big.py": "".join(f"line {i:05d} of big\n" for i in range(600)),
                 "a.py": "a\n" * 50, "b.py": "b = 1\n" * 30, "c.py": "c = 2\n" * 400}
        self.gh["list_files"].return_value = list(files)
        self.gh["read_file"].side_effect = lambda repo, path, ref: files[path]
        self.fake.answers["FileSelection"] = stage.FileSelection(paths=list(files), reason="r")
        self.limit.return_value = self.base_chars + 3_000
        self.review()
        parts = self.parts()
        self.assertGreater(len(parts), 2)
        rebuilt: dict[str, str] = {}
        for message in parts:
            for label, text in message["files"].items():
                path = label.split(" (lines ")[0]
                rebuilt[path] = rebuilt.get(path, "") + text
        self.assertEqual(rebuilt, files)
        labels = [label for message in parts for label in message["files"]]
        self.assertTrue(any(label.startswith("big.py (lines 1-") for label in labels), labels)
        self.assertIn("a.py", labels)  # a file that fits is given whole, under its own path

    # Fixed (was a bug): common/stage.py. A file larger than one part is split with room for
    # an entry keyed by its path, but each piece is then keyed by the longer label
    # "path (lines a-b)", so a part can exceed the prompt limit and call_llm would refuse it.
    def test_every_part_of_a_split_file_fits_the_limit(self):
        self.si = StageInput(request="r", repo="o/r")
        files = {"a.py": "x\n" * 2_000}
        self.gh["list_files"].return_value = list(files)
        self.gh["read_file"].side_effect = lambda repo, path, ref: files[path]
        self.fake.answers["FileSelection"] = stage.FileSelection(paths=list(files), reason="r")
        limit = self.base_chars + 3_000
        self.limit.return_value = limit
        self.review()
        self.assertGreater(len(self.parts()), 1)
        self.assert_parts_fit(limit)

    # Fixed (was a bug): common/stage.py. When several files share a part, _size() counts
    # each entry without the ", " that separates it from the one before, so a part holding many
    # small files can be a few characters over the prompt limit.
    def test_every_part_of_many_small_files_fits_the_limit(self):
        self.si = StageInput(request="r", repo="o/r")
        limit = self.base_chars + 3_000
        self.limit.return_value = limit
        empty = {"request": "r", "reviewing": "selected files of o/r at main", "part": "999 of 999",
                 "note": stage.PART_NOTE, "files": {}}
        room = limit - llm.prompt_chars(SYSTEM, json.dumps(empty), CodeReviewReport)
        per_part = 5
        files = {f"f{i}.py": "x" * (room // per_part - len(json.dumps(f"f{i}.py")) - 4) for i in range(per_part * 2)}
        self.gh["list_files"].return_value = list(files)
        self.gh["read_file"].side_effect = lambda repo, path, ref: files[path]
        self.fake.answers["FileSelection"] = stage.FileSelection(paths=list(files), reason="r")
        self.review()
        self.assertGreater(len(self.parts()), 1)
        self.assert_parts_fit(limit)

    def test_no_room_left_for_the_code_is_an_error_before_any_review_call(self):
        self.gh["get_diff"].return_value = file_diff("a.py", 400)
        self.limit.return_value = self.base_chars + 3_000
        with self.assertRaises(llm.LLMError) as caught:
            self.review({"request": "r", "previous_report": {"text": "z" * 2_800}})
        self.assertIn("no room left for the code", str(caught.exception))
        self.assertEqual(self.parts(), [])

    def test_a_single_line_too_long_for_a_part_is_an_error(self):
        self.gh["get_diff"].return_value = "diff --git a/a b/a\n@@ -1 +1 @@\n+" + "q" * 5_000 + "\n"
        self.limit.return_value = self.base_chars + 3_000
        with self.assertRaises(llm.LLMError) as caught:
            self.review()
        self.assertIn("single line too long", str(caught.exception))
        self.assertEqual(self.parts(), [])


class Merging(unittest.TestCase):
    def test_worst_status(self):
        statuses = [AgentStatus.COMPLETED, AgentStatus.PARTIAL, AgentStatus.BLOCKED, AgentStatus.FAILED]
        for worst_at in range(len(statuses)):
            reports = [review(status=s) for s in statuses[: worst_at + 1]]
            self.assertEqual(stage.worst_status(list(reversed(reports))), statuses[worst_at])
        self.assertEqual(stage.worst_status([review(status="FAILED"), review(status="BLOCKED")]), AgentStatus.FAILED)

    def test_merged_findings_get_ids_unique_per_part(self):
        reports = [review(findings=[finding("F1"), finding("F2", "high")]), review(), review(findings=[finding("F1")])]
        merged = stage.merged_findings(reports)
        self.assertEqual([f.id for f in merged], ["P1-F1", "P1-F2", "P3-F1"])
        self.assertEqual(merged[1].severity, "high")
        self.assertEqual(reports[0].findings[0].id, "F1")  # the parts' own reports are not changed

    def test_merged_texts_keeps_order_without_repeats(self):
        self.assertEqual(stage.merged_texts(["a", "b"], [], ["b", "c", "a"], ["d"]), ["a", "b", "c", "d"])
        self.assertEqual(stage.merged_texts(), [])

    def test_one_part_saying_still_open_keeps_a_finding_open(self):
        def verdicts(*pairs):
            return review(earlier_findings_status=[EarlierFindingStatus(id=i, status=s) for i, s in pairs])

        merged = stage.merged_verdicts([
            verdicts(("A", "resolved"), ("B", "still_open")),
            verdicts(("A", "still_open"), ("B", "resolved"), ("C", "resolved")),
            verdicts(("A", "resolved")),
        ])
        self.assertEqual({v.id: v.status for v in merged}, {"A": "still_open", "B": "still_open", "C": "resolved"})

    def test_parts_summary_and_limitation(self):
        self.assertEqual(stage.parts_summary(["one", "two"]), "Part 1: one\nPart 2: two")
        self.assertIn("reviewed in 3 parts", stage.parts_limitation(3))
        self.assertIn("may be missed", stage.parts_limitation(3))


class RecheckMaterial(unittest.TestCase):
    def test_no_earlier_findings_adds_nothing(self):
        self.assertEqual(stage.recheck_material(None), ({}, ""))
        self.assertEqual(stage.recheck_material([]), ({}, ""))

    def test_earlier_findings_are_given_without_gate_bookkeeping(self):
        earlier = [GateFinding(id="R0-security-F1", stage="security", severity="high", title="SQL injection",
                               file="app.py", line=12, description="d", recommendation="use params",
                               blocking=True)]
        material, rule = stage.recheck_material(earlier)
        self.assertEqual(material, {"earlier_findings": [
            {"id": "R0-security-F1", "severity": "high", "title": "SQL injection", "file": "app.py", "line": 12,
             "description": "d"}]})
        self.assertEqual(rule, f"\n\n{stage.RECHECK_RULE}")


if __name__ == "__main__":
    unittest.main()
