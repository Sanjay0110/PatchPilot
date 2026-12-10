"""The GitHub calls (common/github.py): the checks on what agents may touch, the short list of
writes that may ever be sent, and how each request and answer is handled.

No test talks to GitHub: every request goes to a fake GitHub (httpx.MockTransport) that
answers from a list. The token used here is a made-up value, not a real credential.
"""

import asyncio
import base64
import json
import logging
import os
import traceback
import unittest
from unittest import mock

import httpx

from common import github, trace
from common.github import GitHubError
from tests.fakes import Sleeps

REPO = "acme/widgets"
TOKEN = "fake-token-for-tests-0001"  # not a real token
WITH_TOKEN = {"GITHUB_TOKEN": TOKEN}
NO_TOKEN: dict = {}
SHA_MAIN = "a" * 40
SHA_NEW = "b" * 40

REAL_CLIENT = httpx.AsyncClient


def ok(data=None, status: int = 200, text: str | None = None) -> httpx.Response:
    """A GitHub answer: JSON by default, plain text when `text` is given."""
    if text is not None:
        return httpx.Response(status, text=text)
    return httpx.Response(status, json=data if data is not None else {})


def ref_answer(sha: str) -> httpx.Response:
    return ok({"ref": "refs/heads/x", "object": {"sha": sha, "type": "commit"}})


class FakeGitHub:
    """Answers each request with the next prepared answer (a response, or an error to raise)
    and keeps what it received. A request nobody prepared an answer for fails the test."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.answers:
            raise AssertionError(f"unexpected request: {request.method} {request.url}")
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def body(self, index: int) -> dict:
        return json.loads(self.requests[index].content)

    def calls(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.requests]


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class GitHubCase(unittest.TestCase):
    """Runs one github.py coroutine against a fake GitHub, with these settings."""

    def call(self, fn, *args, server: FakeGitHub | None = None, env: dict = WITH_TOKEN,
             sleeps: Sleeps | None = None):
        self.server = server or FakeGitHub()
        self.sleeps = sleeps or Sleeps()
        self.clients: list[dict] = []
        lines = _Lines()
        logger = logging.getLogger("common.github")
        old_propagate = logger.propagate

        def client(**kwargs):
            self.clients.append(kwargs)
            return REAL_CLIENT(transport=httpx.MockTransport(self.server), **kwargs)

        logger.addHandler(lines)
        logger.propagate = False
        try:
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(github.httpx, "AsyncClient", client), \
                    mock.patch.object(github.asyncio, "sleep", self.sleeps), \
                    trace.collect() as steps:
                self.steps = steps
                return asyncio.run(fn(*args))
        finally:
            logger.removeHandler(lines)
            logger.propagate = old_propagate
            self.logs = lines.lines

    def refused(self, fn, *args, server: FakeGitHub | None = None, env: dict = WITH_TOKEN,
                sleeps: Sleeps | None = None) -> str:
        """Run the call, expect GitHubError, return its message."""
        with self.assertRaises(GitHubError) as caught:
            self.call(fn, *args, server=server, env=env, sleeps=sleeps)
        return str(caught.exception)

    def assert_no_token_anywhere(self, *extra: str) -> None:
        for text in (json.dumps(self.steps, default=str), "\n".join(self.logs), *extra):
            self.assertNotIn(TOKEN, text)


# ---------- The repository link ----------

class ParseRepoTests(unittest.TestCase):

    def test_links_and_plain_names_become_owner_slash_repo(self):
        for link in ("acme/widgets", "  acme/widgets  ", "https://github.com/acme/widgets",
                     "https://github.com/acme/widgets/", "https://github.com/acme/widgets.git",
                     "https://github.com/acme/widgets.git/", "https://GitHub.com/acme/widgets",
                     "acme/widgets.git", "https://github.com/acme/widgets?tab=readme"):
            with self.subTest(link=link):
                self.assertEqual(github.parse_repo(link), "acme/widgets")

    def test_names_with_dots_dashes_and_underscores_are_kept(self):
        self.assertEqual(github.parse_repo("my-org_1/my.repo-2"), "my-org_1/my.repo-2")

    def test_other_hosts_and_schemes_are_refused_so_the_token_only_goes_to_github(self):
        for link in ("http://github.com/acme/widgets", "https://gitlab.com/acme/widgets",
                     "https://github.com.evil.example/acme/widgets", "https://api.github.com/acme/widgets",
                     "https://user@github.com/acme/widgets", "https://github.com:443/acme/widgets",
                     "ssh://github.com/acme/widgets", "ftp://github.com/acme/widgets",
                     "git@github.com:acme/widgets.git", "github.com/acme/widgets"):
            with self.subTest(link=link):
                with self.assertRaises(GitHubError):
                    github.parse_repo(link)

    def test_bad_names_are_refused(self):
        for link in ("", "acme", "acme/", "/widgets", "acme/widgets/extra",
                     "https://github.com/acme/widgets/tree/main", "../widgets", "acme/..", "./widgets",
                     "acme/.", "acme/.git", "acme/wid gets", "acme/widgets;rm", "acme/wid%2Fgets",
                     "acme\\widgets", "acme/wid\ngets", "ac:me/widgets"):
            with self.subTest(link=link):
                with self.assertRaises(GitHubError) as caught:
                    github.parse_repo(link)
                self.assertTrue(str(caught.exception))


# ---------- Branch names, commit ids and file paths ----------

class RefCheckTests(unittest.TestCase):

    def test_ordinary_branch_names_and_commit_ids_pass(self):
        for ref in ("main", "master", "feature/login-fix", "release_1.2", "patchpilot/issue-7", SHA_MAIN,
                    "x" * 200):
            with self.subTest(ref=ref):
                self.assertEqual(github._check_ref(ref), ref)

    def test_odd_names_are_refused(self):
        for ref in ("", "..", "a..b", "main/../secret", "main/", "/main", "-main", "ma in", "main~1",
                    "main^", "a:b", "ma?n", "ma*n", "ma[n", "a\\b", "main\n", "a@{1}", "x" * 201):
            with self.subTest(ref=ref):
                with self.assertRaises(GitHubError):
                    github._check_ref(ref)

    def test_a_dot_folder_in_a_branch_name_is_refused(self):
        """Fixed: _check_ref used to accept "." segments ("patchpilot/./x", ".",
        "main/."), which httpx removes from the URL, so GitHub is asked about a different branch
        than the one that was checked. _check_path refuses the same segments."""
        accepted = []
        for ref in (".", "patchpilot/./x", "main/."):
            try:
                github._check_ref(ref)
                accepted.append(ref)
            except GitHubError:
                pass
        self.assertEqual(accepted, [])


class PathCheckTests(unittest.TestCase):

    def test_relative_paths_inside_the_repository_pass(self):
        for path in ("README.md", "src/app.py", "docs/a b.md", ".gitignore", "a/.hidden/b.txt", "x" * 400):
            with self.subTest(path=path):
                self.assertEqual(github._check_path(path), path)

    def test_traversal_absolute_and_odd_paths_are_refused(self):
        for path in ("", "/etc/passwd", "../secret", "src/../../etc/passwd", "src/..", "..", ".", "./a",
                     "a/./b", "a//b", "src/", "/", "a\\b", "..\\..\\x", "a\x00b", "x" * 401):
            with self.subTest(path=path):
                with self.assertRaises(GitHubError) as caught:
                    github._check_path(path)
                self.assertEqual(str(caught.exception), "file path is not valid")

    def test_protected_files_may_be_read_but_not_written(self):
        self.assertEqual(github._check_path("Dockerfile"), "Dockerfile")
        with self.assertRaises(GitHubError):
            github._check_path("Dockerfile", writing=True)


class RepoCheckTests(unittest.TestCase):

    def test_owner_and_repo_names(self):
        self.assertEqual(github._check_repo(REPO), REPO)
        for repo in ("acme", "acme/widgets/x", "../x", "acme/..", "./x", "acme/.", "a b/c", "a/b?c", "/x"):
            with self.subTest(repo=repo):
                with self.assertRaises(GitHubError):
                    github._check_repo(repo)

    def test_writing_needs_the_token_even_on_a_good_name(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(GitHubError) as caught:
                github._check_write_repo(REPO)
        self.assertIn("GITHUB_TOKEN", str(caught.exception))
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "   "}, clear=True):
            with self.assertRaises(GitHubError):
                github._check_write_repo(REPO)
        with mock.patch.dict(os.environ, WITH_TOKEN, clear=True):
            self.assertEqual(github._check_write_repo(REPO), REPO)


class CheckBranchTests(unittest.TestCase):

    def test_reading_accepts_any_valid_branch_without_a_token(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(github.check_branch("main"), "main")
            with self.assertRaises(GitHubError):
                github.check_branch("main/../x")

    def test_writing_needs_the_token(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(GitHubError) as caught:
                github.check_branch("patchpilot/fix", writing=True)
        self.assertIn("GITHUB_TOKEN", str(caught.exception))

    def test_writing_is_only_to_branches_under_the_default_prefix(self):
        with mock.patch.dict(os.environ, WITH_TOKEN, clear=True):
            self.assertEqual(github.check_branch("patchpilot/fix-7", writing=True), "patchpilot/fix-7")
            for branch in ("main", "master", "patchpilot/", "patchpilot", "patchpilotx/fix", "PatchPilot/fix",
                           "feature/patchpilot/fix", "patchpilot/../main", "patchpilot/fix/"):
                with self.subTest(branch=branch):
                    with self.assertRaises(GitHubError):
                        github.check_branch(branch, writing=True)

    def test_the_refusal_names_the_prefix(self):
        with mock.patch.dict(os.environ, WITH_TOKEN, clear=True):
            with self.assertRaises(GitHubError) as caught:
                github.check_branch("main", writing=True)
        self.assertIn("'patchpilot/'", str(caught.exception))

    def test_a_custom_prefix_from_the_settings(self):
        env = {**WITH_TOKEN, "GITHUB_BRANCH_PREFIX": "bots/pp-"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(github.check_branch("bots/pp-7", writing=True), "bots/pp-7")
            for branch in ("patchpilot/fix", "bots/pp-", "bots/other"):
                with self.subTest(branch=branch):
                    with self.assertRaises(GitHubError):
                        github.check_branch(branch, writing=True)

    def test_an_empty_prefix_allows_no_writes_at_all(self):
        with mock.patch.dict(os.environ, {**WITH_TOKEN, "GITHUB_BRANCH_PREFIX": ""}, clear=True):
            for branch in ("main", "patchpilot/fix", "anything"):
                with self.subTest(branch=branch):
                    with self.assertRaises(GitHubError):
                        github.check_branch(branch, writing=True)


class CheckFileTests(unittest.TestCase):

    def test_an_ordinary_file_of_allowed_size_passes(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(github.check_file("src/app.py", "print('hi')\n"))
            self.assertIsNone(github.check_file("src/big.py", "x" * github.MAX_FILE_CHARS))

    def test_too_large_is_refused(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(GitHubError) as caught:
                github.check_file("src/big.py", "x" * (github.MAX_FILE_CHARS + 1))
        self.assertIn("too large", str(caught.exception))

    def test_protected_and_invalid_paths_are_refused(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(GitHubError) as caught:
                github.check_file(".github/workflows/ci.yml", "on: push")
            self.assertIn("'.github/'", str(caught.exception))
            self.assertIn("a person must make this change", str(caught.exception))
            with self.assertRaises(GitHubError):
                github.check_file("../outside.py", "x")


# ---------- Protected files ----------

class ProtectedPathTests(unittest.TestCase):

    def rule(self, path: str, extra: str | None = None) -> str | None:
        env = {"EXTRA_PROTECTED_PATHS": extra} if extra is not None else {}
        with mock.patch.dict(os.environ, env, clear=True):
            return github.protected_rule(path)

    def test_built_in_patterns_protect_ci_builds_installs_and_access(self):
        cases = {
            ".github/workflows/ci.yml": ".github/",
            ".circleci/config.yml": ".circleci/",
            ".husky/pre-commit": ".husky/",
            ".gitlab-ci.yml": ".gitlab-ci.yml",
            "Jenkinsfile": "Jenkinsfile",
            "Dockerfile": "Dockerfile",
            "services/api/Dockerfile": "Dockerfile",
            "Dockerfile.prod": "Dockerfile.*",
            "deploy/app.dockerfile": "*.dockerfile",
            "docker-compose.override.yml": "docker-compose*.yml",
            "compose.yaml": "compose.yaml",
            "Makefile": "Makefile",
            "build/rules.mk": "*.mk",
            "package.json": "package.json",
            "web/package.json": "package.json",
            "pyproject.toml": "pyproject.toml",
            "requirements-dev.txt": "requirements*.txt",
            "settings.gradle.kts": "settings.gradle*",
            ".npmrc": ".npmrc",
            ".gitmodules": ".gitmodules",
            "CODEOWNERS": "CODEOWNERS",
            "docs/CODEOWNERS": "CODEOWNERS",
            ".env": ".env*",
            "config/.env.production": ".env*",
        }
        for path, pattern in cases.items():
            with self.subTest(path=path):
                self.assertEqual(self.rule(path), pattern)

    def test_every_lock_file_is_protected_in_any_folder(self):
        for name in github.LOCK_FILES:
            for path in (name, f"sub/dir/{name}"):
                with self.subTest(path=path):
                    self.assertEqual(self.rule(path), name)

    def test_case_is_ignored(self):
        for path in ("dockerfile", "DOCKERFILE", ".GitHub/workflows/x.yml", "PACKAGE.JSON", "makefile",
                     "codeowners", ".ENV.local"):
            with self.subTest(path=path):
                self.assertIsNotNone(self.rule(path))

    def test_ordinary_files_are_not_protected(self):
        for path in ("src/app.py", "README.md", "docs/github.md", "src/.github/notes.md", "my-package.json",
                     "Makefile.md", "environment.py", "src/docker_helper.py", "github/workflows/x.yml",
                     ".githubx/y"):
            with self.subTest(path=path):
                self.assertIsNone(self.rule(path))

    def test_extra_folder_pattern_covers_the_folder_at_the_root_only(self):
        extra = "infra/"
        for path in ("infra/main.tf", "infra/modules/vpc/x.tf", "Infra/x.yml"):
            with self.subTest(path=path):
                self.assertEqual(self.rule(path, extra), "infra/")
        for path in ("infrastructure/x", "src/infra/x", "infra"):
            with self.subTest(path=path):
                self.assertIsNone(self.rule(path, extra))

    def test_extra_pattern_with_a_folder_matches_the_whole_path_and_stars_stay_in_one_folder(self):
        extra = "scripts/*.sh"
        self.assertEqual(self.rule("scripts/deploy.sh", extra), "scripts/*.sh")
        self.assertEqual(self.rule("Scripts/Deploy.SH", extra), "scripts/*.sh")
        for path in ("scripts/sub/deploy.sh", "other/scripts/deploy.sh", "scripts/deploy.py", "deploy.sh"):
            with self.subTest(path=path):
                self.assertIsNone(self.rule(path, extra))

    def test_question_mark_matches_one_character_within_one_folder(self):
        self.assertEqual(self.rule("bin/a.sh", "bin/?.sh"), "bin/?.sh")
        self.assertIsNone(self.rule("bin/ab.sh", "bin/?.sh"))
        self.assertIsNone(self.rule("bin/a/b", "bin?a/b"))

    def test_extra_name_pattern_matches_in_any_folder(self):
        for path in ("main.tf", "infra/aws/main.tf", "X.TF"):
            with self.subTest(path=path):
                self.assertEqual(self.rule(path, "*.tf"), "*.tf")
        self.assertIsNone(self.rule("main.tfvars", "*.tf"))

    def test_extra_patterns_are_trimmed_and_empty_entries_ignored(self):
        with mock.patch.dict(os.environ, {"EXTRA_PROTECTED_PATHS": " infra/ , ,*.tf,, /deploy/ "}, clear=True):
            patterns = github.protected_patterns()
            self.assertEqual(patterns[len(github.PROTECTED_PATHS):], ["infra/", "*.tf", "/deploy/"])
            self.assertEqual(github.protected_rule("deploy/run.yml"), "/deploy/")

    def test_built_in_patterns_cannot_be_removed(self):
        for extra in ("", "-Dockerfile", "!Dockerfile", "Dockerfile", "!.github/"):
            with self.subTest(extra=extra):
                with mock.patch.dict(os.environ, {"EXTRA_PROTECTED_PATHS": extra}, clear=True):
                    patterns = github.protected_patterns()
                    self.assertEqual(tuple(patterns[:len(github.PROTECTED_PATHS)]), github.PROTECTED_PATHS)
                    self.assertIsNotNone(github.protected_rule("Dockerfile"))
                    self.assertIsNotNone(github.protected_rule(".github/workflows/ci.yml"))

    def test_without_extra_patterns_the_list_is_the_built_in_one(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(github.protected_patterns(), list(github.PROTECTED_PATHS))

    def test_write_refusal_says_why_or_returns_none(self):
        with mock.patch.dict(os.environ, {"EXTRA_PROTECTED_PATHS": "*.tf"}, clear=True):
            self.assertIsNone(github.write_refusal("src/app.py"))
            refusal = github.write_refusal("infra/main.tf")
            self.assertIn("infra/main.tf", refusal)
            self.assertIn("'*.tf'", refusal)
            self.assertEqual(github.write_refusal("../x.py"), "file path is not valid")


# ---------- The write allow-list ----------

class WriteAllowListTests(unittest.TestCase):

    def check(self, method: str, path: str, body: dict | None = None, env: dict = WITH_TOKEN) -> None:
        with mock.patch.dict(os.environ, env, clear=True):
            github._check_write_call(method, path, body)

    def assert_refused(self, method: str, path: str, body: dict | None = None, contains: str = "") -> None:
        with self.assertRaises(GitHubError) as caught:
            self.check(method, path, body)
        self.assertIn(contains, str(caught.exception))

    def test_reads_always_pass(self):
        for path in ("", "/pulls", "/git/refs/heads/main", "/contents/.github/workflows/ci.yml"):
            with self.subTest(path=path):
                self.assertIsNone(self.check("GET", path))

    def test_the_three_allowed_writes_pass_on_an_agent_branch(self):
        self.check("POST", "/git/refs", {"ref": "refs/heads/patchpilot/fix", "sha": SHA_MAIN})
        self.check("PUT", "/contents/src/app.py", {"branch": "patchpilot/fix", "message": "m", "content": ""})
        self.check("PUT", "/contents/docs/a%20b.md", {"branch": "patchpilot/fix"})
        self.check("POST", "/pulls", {"head": "patchpilot/fix", "base": "main", "title": "t"})

    def test_every_other_method_and_path_is_refused(self):
        calls = [
            ("DELETE", "/git/refs/heads/patchpilot/fix"),
            ("PATCH", "/git/refs/heads/main"),
            ("PATCH", "/pulls/1"),
            ("PUT", "/pulls/1/merge"),
            ("POST", "/merges"),
            ("POST", "/issues/1/comments"),
            ("PATCH", "/issues/1"),
            ("POST", "/pulls/1/reviews"),
            ("POST", "/git/refs/heads/x"),
            ("POST", "/git/refsx"),
            ("PUT", "/git/refs"),
            ("POST", "/contents/a.py"),
            ("DELETE", "/contents/a.py"),
            ("PUT", "/contents/"),
            ("PUT", "/contents/a.py?ref=main"),
            ("PUT", "/contents/a.py#x"),
            ("POST", "/forks"),
            ("PUT", "/collaborators/someone"),
            ("POST", "/hooks"),
            ("DELETE", ""),
            ("HEAD", "/pulls"),
            ("post", "/pulls"),
            ("POST", "/pulls/"),
        ]
        for method, path in calls:
            with self.subTest(method=method, path=path):
                self.assert_refused(method, path, {"head": "patchpilot/fix", "branch": "patchpilot/fix",
                                                   "ref": "refs/heads/patchpilot/fix"},
                                    contains="never sends")

    def test_a_force_flag_is_refused_whatever_its_value(self):
        for force in (True, False, None):
            with self.subTest(force=force):
                self.assert_refused("PUT", "/contents/a.py", {"branch": "patchpilot/fix", "force": force},
                                    contains="force")
        self.assert_refused("POST", "/git/refs", {"ref": "refs/heads/patchpilot/x", "force": True}, "force")

    def test_only_branches_under_the_prefix_are_created(self):
        for ref in ("refs/tags/v1", "refs/heads/main", "refs/heads/patchpilot/", "heads/patchpilot/x",
                    "patchpilot/x", "refs/heads/patchpilot/../main", "refs/pull/1/head", ""):
            with self.subTest(ref=ref):
                self.assert_refused("POST", "/git/refs", {"ref": ref, "sha": SHA_MAIN})
        self.assert_refused("POST", "/git/refs", None)

    def test_a_pull_request_only_from_an_agent_branch(self):
        for head in ("main", "acme:patchpilot/x", "other/x", "patchpilot/", ""):
            with self.subTest(head=head):
                self.assert_refused("POST", "/pulls", {"head": head, "base": "main"})
        self.assert_refused("POST", "/pulls", {"base": "main"})

    def test_a_file_only_on_an_agent_branch(self):
        for branch in ("main", "", "patchpilot/", "release/1"):
            with self.subTest(branch=branch):
                self.assert_refused("PUT", "/contents/src/a.py", {"branch": branch})
        self.assert_refused("PUT", "/contents/src/a.py", {})

    def test_protected_or_escaping_files_are_refused_even_when_url_encoded(self):
        for path in ("/contents/.github/workflows/ci.yml", "/contents/%2Egithub/workflows/ci.yml",
                     "/contents/.git%68ub/workflows/ci.yml", "/contents/Dockerfile", "/contents/sub/package.json",
                     "/contents/a/%2e%2e/.github/x.yml", "/contents/a/../b.py", "/contents//etc/passwd",
                     "/contents/a%5Cb", "/contents/a%00b"):
            with self.subTest(path=path):
                self.assert_refused("PUT", path, {"branch": "patchpilot/fix"})


# ---------- Where requests go ----------

class ApiUrlTests(unittest.TestCase):

    def url(self, value: str | None) -> str:
        env = {"GITHUB_API_URL": value} if value is not None else {}
        with mock.patch.dict(os.environ, env, clear=True):
            return github._api_url()

    def test_default_is_github(self):
        self.assertEqual(self.url(None), "https://api.github.com")

    def test_https_hosts_pass_and_the_trailing_slash_is_dropped(self):
        self.assertEqual(self.url("https://ghe.example.com/api/v3/"), "https://ghe.example.com/api/v3")

    def test_plain_http_only_on_this_machine(self):
        for url in ("http://localhost:8080", "http://127.0.0.1:9000", "http://[::1]:9000", "http://LOCALHOST"):
            with self.subTest(url=url):
                self.assertEqual(self.url(url), url)

    def test_other_plain_http_and_other_schemes_are_refused(self):
        for url in ("http://api.github.com", "http://localhost.evil.example", "http://127.0.0.1@evil.example",
                    "http://127.0.0.2", "ftp://localhost", "api.github.com", "file:///etc/passwd", ""):
            with self.subTest(url=url):
                with self.assertRaises(RuntimeError):
                    self.url(url)


# ---------- One request ----------

class RequestTests(GitHubCase):

    def test_the_token_is_sent_as_a_bearer_header_only_when_set(self):
        self.call(github.get_default_branch, REPO, server=FakeGitHub(ok({"default_branch": "main"})),
                  env={"GITHUB_TOKEN": f"  {TOKEN}\n"})
        request = self.server.requests[0]
        self.assertEqual(request.headers["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(request.headers["Accept"], "application/vnd.github+json")
        self.assertEqual(request.headers["X-GitHub-Api-Version"], "2022-11-28")
        self.assertEqual(str(request.url), "https://api.github.com/repos/acme/widgets")

        for env in (NO_TOKEN, {"GITHUB_TOKEN": "   "}):
            with self.subTest(env=env):
                self.call(github.get_default_branch, REPO, server=FakeGitHub(ok({"default_branch": "main"})),
                          env=env)
                self.assertNotIn("Authorization", self.server.requests[0].headers)

    def test_redirects_are_not_followed(self):
        server = FakeGitHub(httpx.Response(301, headers={"location": "https://evil.example/x"}))
        message = self.refused(github.get_default_branch, REPO, server=server)
        self.assertEqual(message, "GitHub returned HTTP 301")
        self.assertEqual(len(server.requests), 1)
        self.assertIs(self.clients[0]["follow_redirects"], False)
        self.assertEqual(self.clients[0]["timeout"], github.TIMEOUT_S)

    def test_the_api_url_setting_is_used_and_checked_before_sending(self):
        env = {**WITH_TOKEN, "GITHUB_API_URL": "http://127.0.0.1:9999/"}
        self.call(github.get_default_branch, REPO, server=FakeGitHub(ok({"default_branch": "main"})), env=env)
        self.assertEqual(str(self.server.requests[0].url), "http://127.0.0.1:9999/repos/acme/widgets")

        with self.assertRaises(RuntimeError):
            self.call(github.get_default_branch, REPO, env={**WITH_TOKEN, "GITHUB_API_URL": "http://evil.example"})
        self.assertEqual(self.server.requests, [])

    def test_each_status_becomes_a_clear_message(self):
        cases = [
            (401, WITH_TOKEN, "GitHub refused the token; check GITHUB_TOKEN"),
            (401, NO_TOKEN, "GitHub refused the token; check GITHUB_TOKEN"),
            (403, NO_TOKEN, "without a token it allows only 60 calls an hour"),
            (429, NO_TOKEN, "without a token it allows only 60 calls an hour"),
            (403, WITH_TOKEN, "GitHub denied this action; check the token's permissions and rate limit"),
            (429, WITH_TOKEN, "GitHub denied this action; check the token's permissions and rate limit"),
            (404, NO_TOKEN, "not found on GitHub; a private repository needs GITHUB_TOKEN"),
            (404, WITH_TOKEN, "not found on GitHub, or the token has no access to it"),
            (500, WITH_TOKEN, "GitHub returned HTTP 500"),
            (502, NO_TOKEN, "GitHub returned HTTP 502"),
            (422, WITH_TOKEN, "GitHub returned HTTP 422"),
        ]
        for status, env, expected in cases:
            with self.subTest(status=status, token=bool(env)):
                server = FakeGitHub(httpx.Response(status, json={"message": f"secret detail {TOKEN}"}))
                message = self.refused(github.get_default_branch, REPO, server=server, env=env)
                self.assertIn(expected, message)
                self.assertEqual(len(server.requests), 1)  # an answer from GitHub is never retried
                self.assertEqual(self.sleeps.waits, [])
                self.assertNotIn("secret detail", message)
                self.assert_no_token_anywhere(message)
                self.assertTrue(any(f"HTTP {status}" in line for line in self.logs))

    def test_a_read_that_cannot_connect_is_tried_three_times(self):
        server = FakeGitHub(httpx.ConnectError("name lookup failed"), httpx.ConnectTimeout("slow"),
                            ok({"default_branch": "main"}))
        self.assertEqual(self.call(github.get_default_branch, REPO, server=server), "main")
        self.assertEqual(len(server.requests), 3)
        self.assertEqual(self.sleeps.waits, list(github.RETRY_DELAYS_S))
        attempts = [step.get("attempt") for step in self.steps if step["kind"] == "github"]
        self.assertEqual(attempts, [None, 2, 3])
        self.assertEqual(self.steps[-1]["status"], 200)

    def test_a_read_gives_up_after_the_last_try(self):
        server = FakeGitHub(*(httpx.ConnectError("name lookup failed") for _ in range(3)))
        with self.assertRaises(GitHubError) as caught:
            self.call(github.get_default_branch, REPO, server=server)
        self.assertEqual(str(caught.exception), "could not reach GitHub (ConnectError)")
        self.assertEqual(len(server.requests), 3)
        self.assertEqual(self.sleeps.waits, [1, 3])
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)
        self.assert_no_token_anywhere("".join(traceback.format_exception(caught.exception)))

    def test_other_transport_errors_are_not_retried(self):
        for error in (httpx.ReadTimeout("read timed out"), httpx.RemoteProtocolError("bad answer")):
            with self.subTest(error=type(error).__name__):
                server = FakeGitHub(error)
                message = self.refused(github.get_default_branch, REPO, server=server)
                self.assertEqual(message, f"could not reach GitHub ({type(error).__name__})")
                self.assertEqual(len(server.requests), 1)
                self.assertEqual(self.sleeps.waits, [])

    def test_a_write_is_never_retried(self):
        server = FakeGitHub(ok(status=404), ref_answer(SHA_MAIN), httpx.ConnectError("connection reset"))
        message = self.refused(github.create_branch, REPO, "patchpilot/fix", "main", server=server)
        self.assertEqual(message, "could not reach GitHub (ConnectError)")
        self.assertEqual([m for m, _ in server.calls()], ["GET", "GET", "POST"])
        self.assertEqual(self.sleeps.waits, [])

    def test_a_refused_write_sends_nothing_at_all(self):
        for method, path in (("DELETE", "/git/refs/heads/patchpilot/fix"), ("PUT", "/pulls/1/merge"),
                             ("PATCH", "/pulls/1"), ("POST", "/issues/1/comments")):
            with self.subTest(method=method, path=path):
                message = self.refused(github._request, method, REPO, path)
                self.assertIn("never sends", message)
                self.assertEqual(self.server.requests, [])
                self.assertEqual(self.clients, [])

    def test_the_run_record_has_no_token_and_no_file_content(self):
        content = "very private file content"
        server = FakeGitHub(ok(status=404), ok({"commit": {"sha": SHA_NEW}}, status=201))
        self.call(github.write_file, REPO, "patchpilot/fix", "src/a.py", content, "Fix it", server=server)
        recorded = json.dumps(self.steps)
        self.assertNotIn(content, recorded)
        self.assertNotIn(base64.b64encode(content.encode()).decode(), recorded)
        self.assert_no_token_anywhere()
        github_steps = [s for s in self.steps if s["kind"] == "github"]
        self.assertEqual([(s["method"], s["path"], s["status"]) for s in github_steps],
                         [("GET", "/contents/src/a.py", 404), ("PUT", "/contents/src/a.py", 201)])
        self.assertEqual(github_steps[0]["ref"], "patchpilot/fix")


# ---------- Reading ----------

class ReadingTests(GitHubCase):

    def test_default_branch(self):
        self.assertEqual(self.call(github.get_default_branch, REPO,
                                   server=FakeGitHub(ok({"default_branch": "develop"}))), "develop")

    def test_a_missing_or_odd_default_branch_is_refused(self):
        for data in ({}, {"default_branch": None}, {"default_branch": "../main"}, {"default_branch": "a b"}):
            with self.subTest(data=data):
                self.refused(github.get_default_branch, REPO, server=FakeGitHub(ok(data)))

    def test_a_bad_repository_name_is_refused_before_any_request(self):
        calls = [
            (github.get_default_branch, ("acme/../x",)),
            (github.list_files, ("acme", "main")),
            (github.read_file, ("a/b/c", "x.py", "main")),
            (github.get_issue, ("acme/..", 1)),
            (github.get_diff, ("../x", "main", "dev")),
            (github.branch_head, ("acme/w?x", "main")),
        ]
        for fn, args in calls:
            with self.subTest(fn=fn.__name__):
                self.refused(fn, *args)
                self.assertEqual(self.server.requests, [])

    def test_list_files_keeps_files_only(self):
        tree = {"tree": [{"path": "src", "type": "tree"}, {"path": "src/a.py", "type": "blob"},
                         {"path": "vendor/lib", "type": "commit"}, {"path": "README.md", "type": "blob"}],
                "truncated": False}
        paths = self.call(github.list_files, REPO, "feature/x", server=FakeGitHub(ok(tree)))
        self.assertEqual(paths, ["src/a.py", "README.md"])
        request = self.server.requests[0]
        self.assertEqual(request.url.path, "/repos/acme/widgets/git/trees/feature/x")
        self.assertEqual(request.url.params["recursive"], "1")
        self.assertEqual(self.logs, [])

    def test_list_files_warns_when_github_cut_the_list(self):
        tree = {"tree": [{"path": "a.py", "type": "blob"}], "truncated": True}
        self.assertEqual(self.call(github.list_files, REPO, "main", server=FakeGitHub(ok(tree))), ["a.py"])
        self.assertTrue(any("incomplete" in line for line in self.logs))

    def test_list_files_stops_at_max_files(self):
        tree = {"tree": [{"path": f"f{i}.py", "type": "blob"} for i in range(5)]}
        with mock.patch.object(github, "MAX_FILES", 3):
            paths = self.call(github.list_files, REPO, "main", server=FakeGitHub(ok(tree)))
        self.assertEqual(paths, ["f0.py", "f1.py", "f2.py"])
        self.assertTrue(any("incomplete" in line for line in self.logs))

    def test_list_files_with_an_empty_answer(self):
        self.assertEqual(self.call(github.list_files, REPO, "main", server=FakeGitHub(ok({}))), [])

    def test_list_files_refuses_a_bad_ref(self):
        self.refused(github.list_files, REPO, "main/../x")
        self.assertEqual(self.server.requests, [])

    def test_read_file_returns_the_raw_text(self):
        text = self.call(github.read_file, REPO, "docs/a b#1.md", "main", server=FakeGitHub(ok(text="hello\n")))
        self.assertEqual(text, "hello\n")
        request = self.server.requests[0]
        self.assertEqual(request.url.raw_path, b"/repos/acme/widgets/contents/docs/a%20b%231.md?ref=main")
        self.assertEqual(request.headers["Accept"], "application/vnd.github.raw+json")

    def test_read_file_may_read_a_protected_file(self):
        self.assertEqual(self.call(github.read_file, REPO, "Dockerfile", "main",
                                   server=FakeGitHub(ok(text="FROM x"))), "FROM x")

    def test_read_file_refuses_a_file_that_is_too_large(self):
        big = "x" * (github.MAX_FILE_CHARS + 1)
        message = self.refused(github.read_file, REPO, "src/big.py", "main", server=FakeGitHub(ok(text=big)))
        self.assertEqual(message, "file is too large to read: src/big.py")
        exact = "x" * github.MAX_FILE_CHARS
        self.assertEqual(self.call(github.read_file, REPO, "a.py", "main", server=FakeGitHub(ok(text=exact))), exact)

    def test_read_file_refuses_bad_paths_and_refs_before_any_request(self):
        for path, ref in (("../etc/passwd", "main"), ("/etc/passwd", "main"), ("a/./b", "main"), ("a.py", "a..b")):
            with self.subTest(path=path, ref=ref):
                self.refused(github.read_file, REPO, path, ref)
                self.assertEqual(self.server.requests, [])

    def test_get_issue_returns_number_title_and_body(self):
        data = {"number": 7, "state": "open", "title": "Login is broken", "body": "Steps..."}
        issue = self.call(github.get_issue, REPO, 7, server=FakeGitHub(ok(data)))
        self.assertEqual(issue, {"number": 7, "title": "Login is broken", "body": "Steps..."})
        self.assertEqual(self.server.requests[0].url.path, "/repos/acme/widgets/issues/7")

    def test_get_issue_with_no_body_or_title(self):
        issue = self.call(github.get_issue, REPO, 3, server=FakeGitHub(ok({"state": "open", "body": None})))
        self.assertEqual(issue, {"number": 3, "title": "", "body": ""})

    def test_get_issue_cuts_a_long_body(self):
        data = {"state": "open", "title": "t", "body": "y" * (github.MAX_TEXT_CHARS + 50)}
        issue = self.call(github.get_issue, REPO, 1, server=FakeGitHub(ok(data)))
        self.assertEqual(len(issue["body"]), github.MAX_TEXT_CHARS)

    def test_get_issue_refuses_a_pull_request(self):
        data = {"state": "open", "title": "t", "pull_request": {"url": "x"}}
        message = self.refused(github.get_issue, REPO, 5, server=FakeGitHub(ok(data)))
        self.assertIn("#5 is a pull request", message)

    def test_get_issue_refuses_a_closed_issue(self):
        for data in ({"state": "closed", "title": "t"}, {"title": "t"}):
            with self.subTest(data=data):
                message = self.refused(github.get_issue, REPO, 9, server=FakeGitHub(ok(data)))
                self.assertIn("issue #9 is closed", message)

    def test_get_issue_refuses_bad_numbers_before_any_request(self):
        for number in (0, -1, "3", 2.0, None):
            with self.subTest(number=number):
                message = self.refused(github.get_issue, REPO, number)
                self.assertEqual(message, "issue number is not valid")
                self.assertEqual(self.server.requests, [])

    def test_get_diff(self):
        diff = self.call(github.get_diff, REPO, "main", "patchpilot/fix", server=FakeGitHub(ok(text="diff --git")))
        self.assertEqual(diff, "diff --git")
        request = self.server.requests[0]
        self.assertEqual(request.url.path, "/repos/acme/widgets/compare/main...patchpilot/fix")
        self.assertEqual(request.headers["Accept"], "application/vnd.github.diff")

    def test_get_diff_refuses_a_diff_that_is_too_large(self):
        big = "+" * (github.MAX_DIFF_CHARS + 1)
        message = self.refused(github.get_diff, REPO, "main", "dev", server=FakeGitHub(ok(text=big)))
        self.assertIn("too large", message)

    def test_get_diff_refuses_bad_refs_before_any_request(self):
        for base, head in (("main..dev", "x"), ("main", "dev/"), ("ma in", "dev")):
            with self.subTest(base=base, head=head):
                self.refused(github.get_diff, REPO, base, head)
                self.assertEqual(self.server.requests, [])

    def test_branch_head_gives_the_commit_or_none(self):
        self.assertEqual(self.call(github.branch_head, REPO, "patchpilot/fix",
                                   server=FakeGitHub(ref_answer(SHA_MAIN))), SHA_MAIN)
        self.assertEqual(self.server.requests[0].url.path, "/repos/acme/widgets/git/ref/heads/patchpilot/fix")
        self.assertIsNone(self.call(github.branch_head, REPO, "gone", server=FakeGitHub(ok(status=404))))
        self.assertEqual(self.logs, [])

    def test_branch_head_reports_other_errors(self):
        self.assertEqual(self.refused(github.branch_head, REPO, "main", server=FakeGitHub(ok(status=500))),
                         "GitHub returned HTTP 500")

    def test_require_head_passes_when_the_branch_has_not_moved(self):
        self.assertIsNone(self.call(github.require_head, REPO, "patchpilot/fix", SHA_MAIN,
                                    server=FakeGitHub(ref_answer(SHA_MAIN))))

    def test_require_head_refuses_a_branch_someone_else_moved(self):
        message = self.refused(github.require_head, REPO, "patchpilot/fix", SHA_MAIN,
                               server=FakeGitHub(ref_answer(SHA_NEW)))
        self.assertIn("has changed since PatchPilot last wrote to it", message)
        self.assertIn(f"expected {SHA_MAIN[:12]}, found {SHA_NEW[:12]}", message)
        self.assertNotIn(SHA_NEW, message)

    def test_require_head_refuses_a_deleted_branch(self):
        message = self.refused(github.require_head, REPO, "patchpilot/fix", SHA_MAIN,
                               server=FakeGitHub(ok(status=404)))
        self.assertIn("found no branch", message)


# ---------- Writing ----------

class CreateBranchTests(GitHubCase):

    def test_creates_the_branch_from_the_tip_of_the_base(self):
        server = FakeGitHub(ok(status=404), ref_answer(SHA_MAIN), ok({"ref": "refs/heads/patchpilot/fix"}, 201))
        self.assertEqual(self.call(github.create_branch, REPO, "patchpilot/fix", "main", server=server), SHA_MAIN)
        self.assertEqual(server.calls(), [
            ("GET", "/repos/acme/widgets/git/ref/heads/patchpilot/fix"),
            ("GET", "/repos/acme/widgets/git/ref/heads/main"),
            ("POST", "/repos/acme/widgets/git/refs"),
        ])
        self.assertEqual(server.body(2), {"ref": "refs/heads/patchpilot/fix", "sha": SHA_MAIN})
        wrote = [s for s in self.steps if s["kind"] == "branch_write"]
        self.assertEqual(len(wrote), 1)
        self.assertEqual((wrote[0]["branch"], wrote[0]["commit"], wrote[0]["created_from"]),
                         ("patchpilot/fix", SHA_MAIN, "main"))

    def test_an_existing_branch_is_refused_and_nothing_is_written(self):
        server = FakeGitHub(ref_answer(SHA_NEW))
        message = self.refused(github.create_branch, REPO, "patchpilot/fix", "main", server=server)
        self.assertIn("already exists", message)
        self.assertEqual([m for m, _ in server.calls()], ["GET"])

    def test_a_missing_base_branch_is_refused(self):
        server = FakeGitHub(ok(status=404), ok(status=404))
        self.assertIn("branch nope was not found",
                      self.refused(github.create_branch, REPO, "patchpilot/fix", "nope", server=server))
        self.assertEqual([m for m, _ in server.calls()], ["GET", "GET"])

    def test_refused_before_any_request(self):
        cases = [
            (NO_TOKEN, ("patchpilot/fix", "main")),
            (WITH_TOKEN, ("main", "patchpilot/fix")),
            (WITH_TOKEN, ("feature/x", "main")),
            (WITH_TOKEN, ("patchpilot/", "main")),
            (WITH_TOKEN, ("patchpilot/fix", "main..x")),
        ]
        for env, (branch, base) in cases:
            with self.subTest(branch=branch, base=base, token=bool(env)):
                self.refused(github.create_branch, REPO, branch, base, env=env)
                self.assertEqual(self.server.requests, [])


class WriteFileTests(GitHubCase):

    def test_a_new_file_is_created_on_the_agent_branch(self):
        server = FakeGitHub(ok(status=404), ok({"commit": {"sha": SHA_NEW}}, status=201))
        commit = self.call(github.write_file, REPO, "patchpilot/fix", "src/a b.py", "print(1)\n", "  Fix it  ",
                           server=server)
        self.assertEqual(commit, SHA_NEW)
        get, put = server.requests
        self.assertEqual((get.method, get.url.raw_path),
                         ("GET", b"/repos/acme/widgets/contents/src/a%20b.py?ref=patchpilot%2Ffix"))
        self.assertEqual((put.method, put.url.raw_path), ("PUT", b"/repos/acme/widgets/contents/src/a%20b.py"))
        self.assertEqual(server.body(1), {"message": "Fix it", "branch": "patchpilot/fix",
                                          "content": base64.b64encode(b"print(1)\n").decode()})
        wrote = [s for s in self.steps if s["kind"] == "branch_write"]
        self.assertEqual([(w["branch"], w["commit"], w["path"]) for w in wrote],
                         [("patchpilot/fix", SHA_NEW, "src/a b.py")])

    def test_replacing_a_file_sends_the_id_of_the_old_version(self):
        server = FakeGitHub(ok({"sha": "c" * 40, "type": "file"}), ok({"commit": {"sha": SHA_NEW}}))
        self.call(github.write_file, REPO, "patchpilot/fix", "README.md", "new", "Update", server=server)
        self.assertEqual(server.body(1)["sha"], "c" * 40)

    def test_a_folder_is_not_overwritten(self):
        server = FakeGitHub(ok([{"name": "a.py"}]))
        message = self.refused(github.write_file, REPO, "patchpilot/fix", "src", "x", "m", server=server)
        self.assertIn("folder", message)
        self.assertEqual([m for m, _ in server.calls()], ["GET"])

    def test_refused_before_any_request(self):
        big = "x" * (github.MAX_FILE_CHARS + 1)
        cases = [
            ("no token", NO_TOKEN, ("patchpilot/fix", "src/a.py", "x", "m")),
            ("main branch", WITH_TOKEN, ("main", "src/a.py", "x", "m")),
            ("other branch", WITH_TOKEN, ("feature/x", "src/a.py", "x", "m")),
            ("workflow", WITH_TOKEN, ("patchpilot/fix", ".github/workflows/ci.yml", "x", "m")),
            ("dockerfile", WITH_TOKEN, ("patchpilot/fix", "svc/dockerfile", "x", "m")),
            ("lock file", WITH_TOKEN, ("patchpilot/fix", "poetry.lock", "x", "m")),
            ("traversal", WITH_TOKEN, ("patchpilot/fix", "../x.py", "x", "m")),
            ("absolute", WITH_TOKEN, ("patchpilot/fix", "/x.py", "x", "m")),
            ("too large", WITH_TOKEN, ("patchpilot/fix", "src/a.py", big, "m")),
            ("empty message", WITH_TOKEN, ("patchpilot/fix", "src/a.py", "x", "   ")),
            ("long message", WITH_TOKEN, ("patchpilot/fix", "src/a.py", "x", "m" * 501)),
        ]
        for name, env, args in cases:
            with self.subTest(name):
                self.refused(github.write_file, REPO, *args, env=env)
                self.assertEqual(self.server.requests, [])

    def test_an_extra_protected_pattern_blocks_the_write(self):
        env = {**WITH_TOKEN, "EXTRA_PROTECTED_PATHS": "infra/,*.tf"}
        message = self.refused(github.write_file, REPO, "patchpilot/fix", "infra/x.yml", "x", "m", env=env)
        self.assertIn("'infra/'", message)
        self.assertEqual(self.server.requests, [])


class OpenPullRequestTests(GitHubCase):

    def test_opens_a_pull_request_when_none_is_open(self):
        server = FakeGitHub(ok([]), ok({"number": 12, "html_url": "https://github.com/acme/widgets/pull/12"}, 201))
        result = self.call(github.open_pull_request, REPO, "patchpilot/fix", "main", "  Fix login  ", "Details",
                           server=server)
        self.assertEqual(result, {"number": 12, "url": "https://github.com/acme/widgets/pull/12", "created": True})
        get, post = server.requests
        self.assertEqual(get.url.path, "/repos/acme/widgets/pulls")
        self.assertEqual(dict(get.url.params), {"head": "acme:patchpilot/fix", "state": "open"})
        self.assertEqual(post.method, "POST")
        self.assertEqual(server.body(1), {"title": "Fix login", "head": "patchpilot/fix", "base": "main",
                                          "body": "Details"})

    def test_an_open_pull_request_for_the_branch_is_not_reused(self):
        server = FakeGitHub(ok([{"number": 4, "html_url": "x"}]))
        message = self.refused(github.open_pull_request, REPO, "patchpilot/fix", "main", "t", "d", server=server)
        self.assertIn("pull request #4 is already open", message)
        self.assertEqual([m for m, _ in server.calls()], ["GET"])

    def test_refused_before_any_request(self):
        cases = [
            ("no token", NO_TOKEN, ("patchpilot/fix", "main", "t", "d")),
            ("head is main", WITH_TOKEN, ("main", "patchpilot/fix", "t", "d")),
            ("head not an agent branch", WITH_TOKEN, ("feature/x", "main", "t", "d")),
            ("bad base", WITH_TOKEN, ("patchpilot/fix", "../main", "t", "d")),
            ("empty title", WITH_TOKEN, ("patchpilot/fix", "main", "  ", "d")),
            ("long title", WITH_TOKEN, ("patchpilot/fix", "main", "t" * 201, "d")),
            ("long description", WITH_TOKEN, ("patchpilot/fix", "main", "t", "d" * (github.MAX_TEXT_CHARS + 1))),
        ]
        for name, env, args in cases:
            with self.subTest(name):
                self.refused(github.open_pull_request, REPO, *args, env=env)
                self.assertEqual(self.server.requests, [])


if __name__ == "__main__":
    unittest.main()


class TokenHardening(unittest.TestCase):
    """A token that cannot be valid is refused before it goes into a header, and error text
    never carries the token into the log or the run record."""

    def test_a_token_with_spaces_or_control_characters_is_refused(self):
        for bad in ("ghp_abc def", "ghp_abc\ndef", "ghp_abc\x07def"):
            with mock.patch.dict(os.environ, {"GITHUB_TOKEN": bad}):
                with self.assertRaises(github.GitHubError) as caught:
                    github._token()
                self.assertNotIn("ghp_abc", str(caught.exception))

    def test_error_text_is_cleaned_of_the_token(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_fake_token_123"}):
            err = httpx.LocalProtocolError("Illegal header value b'Bearer ghp_fake_token_123'")
            self.assertNotIn("ghp_fake_token_123", github._safe_error(err))

    def test_true_is_not_an_issue_number(self):
        with self.assertRaises(github.GitHubError):
            asyncio.run(github.get_issue("owner/repo", True))
