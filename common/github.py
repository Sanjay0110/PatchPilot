"""The GitHub calls. This is the only file that talks to GitHub.

Agents call these functions before and after their LLM call. The LLM never sees the
token: this code adds it to each request.

Which repository to work on is not configured here. It arrives with each request to
the orchestrator, as a link, and parse_repo() turns that link into owner/repo.

Settings, from .env (all optional):
  GITHUB_TOKEN           a fine-grained token. Without it, only public repositories
                         can be read and nothing can be written.
  GITHUB_BRANCH_PREFIX   agents may write only to branches that start with this
                         (default: patchpilot/)
  EXTRA_PROTECTED_PATHS  more files agents may never write, added to PROTECTED_PATHS
                         (comma separated, same pattern rules)

The token is sent with every GitHub call when it is set. What it can reach is decided
on GitHub, by the repositories you gave that token access to.

The rules for writing are enforced here, not left to prompts:
  - only three kinds of write are ever sent (ALLOWED_WRITES): create a branch, write a
    file on it, open a pull request from it. Merging, force-pushing, deleting a branch,
    and closing or commenting on issues and pull requests cannot be sent at all.
  - every write goes to a branch that starts with GITHUB_BRANCH_PREFIX, never to main.
  - a branch is written only if PatchPilot creates it: create_branch refuses one that
    exists, and a run checks the branch has not moved before each later write.
  - a pull request is opened only if none is open for the branch yet; one that PatchPilot
    did not open is never reused.
  - protected files (PROTECTED_PATHS) are never written.

Link:     parse_repo
Checks:   check_branch, check_file, write_refusal, protected_rule, protected_patterns
Reading:  list_files, read_file, get_issue, get_diff, branch_head, require_head
Writing:  create_branch, write_file, open_pull_request

Everything read from a repository or an issue is untrusted text. Put it in a prompt as
data, never as instructions.
"""

import asyncio
import base64
import fnmatch
import logging
import os
import re
import time
from urllib.parse import quote, unquote, urlsplit

import httpx

from common import trace

log = logging.getLogger(__name__)

TIMEOUT_S = 30
RETRY_DELAYS_S = (1, 3)    # pauses before the 2nd and 3rd try of a read that could not connect
MAX_FILE_CHARS = 100_000   # one file, read or written
MAX_DIFF_CHARS = 150_000   # one diff
MAX_FILES = 5_000          # paths returned by list_files
MAX_TEXT_CHARS = 20_000    # an issue body, or a pull request description

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_REF = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]{0,199}")

# Lock files: never written by an agent (they decide what gets installed), and never read as
# context (common/stage.py), though they are still reviewed when they appear in a diff.
LOCK_FILES = (
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb",
    "uv.lock", "poetry.lock", "Pipfile.lock", "Cargo.lock", "Gemfile.lock", "composer.lock", "go.sum",
)

# Files agents never write: they run code during a build, CI or install, decide what gets
# installed, or control access. A request that needs one is left to a person.
# Pattern rules (case is ignored):
#   ends with "/"      a folder at the repository root, and everything in it
#   contains "/"       the whole path from the repository root, with * and ? wildcards that
#                      stay within one folder
#   otherwise          the file name, in any folder, with * and ? wildcards
PROTECTED_PATHS = (
    # CI and automation
    ".github/", ".circleci/", ".gitlab/", ".husky/", ".devcontainer/",
    ".gitlab-ci.yml", "Jenkinsfile", "azure-pipelines.yml", ".travis.yml", ".pre-commit-config.yaml",
    # Containers and builds
    "Dockerfile", "Dockerfile.*", "*.dockerfile", "Containerfile", "docker-compose*.yml", "docker-compose*.yaml",
    "compose.yml", "compose.yaml", "Makefile", "GNUmakefile", "*.mk",
    # What gets installed, and how
    "package.json", "pyproject.toml", "setup.py", "setup.cfg", "requirements*.txt", "Pipfile",
    "go.mod", "Cargo.toml", "Gemfile", "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle*",
    ".npmrc", ".gitmodules",
    *LOCK_FILES,
    # Access and secrets
    "CODEOWNERS", ".env*",
)

# The only writes ever sent to GitHub: (method, path pattern). _request refuses every other
# method that is not a read, so no code path can merge, force-push, delete a branch, or close
# or comment on an issue or pull request.
ALLOWED_WRITES = (
    ("POST", re.compile(r"/git/refs")),        # create a branch (create_branch)
    ("PUT", re.compile(r"/contents/[^?#]+")),  # create or replace one file on a branch (write_file)
    ("POST", re.compile(r"/pulls")),           # open a pull request (open_pull_request)
)


# "Fixes #12", "closes: owner/repo#12", "Resolved #12" ...: GitHub closes the issue on merge.
_CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b\s*:?\s*((?:[\w.-]+/[\w.-]+)?#\d+)", re.IGNORECASE
)


def no_closing_keywords(text: str) -> str:
    """Turn closing keywords into plain references ("Fixes #12" -> "Refs #12"), so nothing
    PatchPilot writes (a commit message, a pull request) closes an issue by itself."""
    return _CLOSING.sub(lambda m: f"Refs {m.group(1)}", text)


class GitHubError(Exception):
    """A GitHub call failed or was refused. The message is safe to show to the user."""


# ---------- Checks: what agents are allowed to touch ----------

def _check_repo(repo: str) -> str:
    """The repository name must look like owner/repo."""
    owner, _, name = repo.partition("/")
    if not _REPO.fullmatch(repo) or owner in (".", "..") or name in (".", ".."):
        raise GitHubError("repository must be written as owner/repo")
    return repo


def parse_repo(link: str) -> str:
    """Turn a repository link into owner/repo.

    Accepts https://github.com/owner/repo (also with .git or a trailing slash) and
    plain owner/repo. Any other host is refused, so the token is only ever used
    against GitHub.
    """
    text = link.strip()
    if "://" in text:
        parts = urlsplit(text)
        if parts.scheme != "https" or parts.netloc.lower() != "github.com":
            raise GitHubError("repository link must look like https://github.com/owner/repo")
        text = parts.path
    return _check_repo(text.strip("/").removesuffix(".git"))


def _token() -> str | None:
    """The GitHub token from the environment, or None when it is not set. A token with spaces
    or control characters is refused: it cannot be valid, and an HTTP library may repeat an
    illegal header value, token included, in its error message."""
    token = os.environ.get("GITHUB_TOKEN", "").strip() or None
    if token and any(c.isspace() or not c.isprintable() for c in token):
        raise GitHubError("GITHUB_TOKEN contains spaces or control characters; paste the token again")
    return token


def _safe_error(err: BaseException) -> str:
    """An error's text for the log and the run record, with the token blanked out."""
    text, token = repr(err), _token()
    return text.replace(token, "***") if token else text


def _check_write_repo(repo: str) -> str:
    """Writing always needs the token, even on a public repository."""
    _check_repo(repo)
    if _token() is None:
        raise GitHubError("writing to GitHub needs GITHUB_TOKEN")
    return repo


def _check_ref(ref: str) -> str:
    """A branch name or commit id: plain characters only, no '..' and no '.' folder: the web
    address would drop it, and GitHub would be asked about a different branch than the one checked."""
    if not _REF.fullmatch(ref) or ".." in ref or ref.endswith("/") or "." in ref.split("/"):
        raise GitHubError("branch or commit name is not valid")
    return ref


def _check_write_branch(branch: str) -> str:
    """Agents may write only to their own branches, never to main."""
    prefix = os.environ.get("GITHUB_BRANCH_PREFIX", "patchpilot/")
    _check_ref(branch)
    if not prefix or not branch.startswith(prefix) or branch == prefix:
        raise GitHubError(f"agents may write only to branches that start with '{prefix}'")
    return branch


def _check_path(path: str, writing: bool = False) -> str:
    """A file path inside the repository: relative, no '..', no odd characters."""
    parts = path.split("/")
    bad = (
        not path or len(path) > 400 or "\\" in path or "\x00" in path
        or any(p in ("", ".", "..") for p in parts)
    )
    if bad:
        raise GitHubError("file path is not valid")
    rule = protected_rule(path) if writing else None
    if rule:
        raise GitHubError(
            f"agents may not write {path}: it matches the protected pattern '{rule}' (files that run "
            "code in builds or CI, decide what gets installed, or control access); a person must make this change"
        )
    return path


def protected_patterns() -> list[str]:
    """PROTECTED_PATHS and the patterns EXTRA_PROTECTED_PATHS adds (it cannot remove any)."""
    extra = os.environ.get("EXTRA_PROTECTED_PATHS", "")
    return list(PROTECTED_PATHS) + [p.strip() for p in extra.split(",") if p.strip()]


def protected_rule(path: str) -> str | None:
    """The protected pattern this path matches, or None. Case is ignored, so Dockerfile and
    dockerfile are both protected."""
    lowered = path.lower()
    name = lowered.rsplit("/", 1)[-1]
    for pattern in protected_patterns():
        p = pattern.lower().lstrip("/")
        if p.endswith("/"):
            hit = lowered.startswith(p)
        elif "/" in p:  # folder by folder, so a wildcard never crosses a "/"
            want, have = p.split("/"), lowered.split("/")
            hit = len(want) == len(have) and all(fnmatch.fnmatchcase(h, w) for h, w in zip(have, want))
        else:
            hit = fnmatch.fnmatchcase(name, p)
        if hit:
            return pattern
    return None


def write_refusal(path: str) -> str | None:
    """Why an agent may not write this path, or None when it may."""
    try:
        _check_path(path, writing=True)
    except GitHubError as err:
        return str(err)
    return None


def _check_write_call(method: str, path: str, body: dict | None) -> None:
    """The last check before any request leaves: only the writes in ALLOWED_WRITES, and each
    one only to an agent branch. Reads (GET) pass."""
    if method == "GET":
        return
    if not any(method == m and pattern.fullmatch(path) for m, pattern in ALLOWED_WRITES):
        raise GitHubError(f"PatchPilot never sends {method} {path} to GitHub")
    body = body or {}
    if "force" in body:
        raise GitHubError("PatchPilot never force-pushes")
    if path == "/git/refs":
        ref = str(body.get("ref", ""))
        if not ref.startswith("refs/heads/"):
            raise GitHubError("PatchPilot creates branches only, never tags or other refs")
        _check_write_branch(ref.removeprefix("refs/heads/"))
    elif path == "/pulls":
        _check_write_branch(str(body.get("head", "")))
    else:  # a file on a branch
        _check_write_branch(str(body.get("branch", "")))
        _check_path(unquote(path.removeprefix("/contents/")), writing=True)

def check_branch(branch: str, writing: bool = False) -> str:
    """Check a branch name. With writing=True, also check that writing to it is possible."""
    if not writing:
        return _check_ref(branch)
    if _token() is None:
        raise GitHubError("writing to GitHub needs GITHUB_TOKEN")
    return _check_write_branch(branch)


def check_file(path: str, content: str) -> None:
    """Check that this file may be written. Call it for every file before the first write."""
    _check_path(path, writing=True)
    if len(content) > MAX_FILE_CHARS:
        raise GitHubError(f"file is too large to write: {path}")


# ---------- One request ----------

def _api_url() -> str:
    url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    parts = urlsplit(url)
    is_local = parts.hostname in ("127.0.0.1", "localhost", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and is_local):
        raise RuntimeError("GITHUB_API_URL must be https")
    return url


def _record(method: str, path: str, params: dict | None, started: float, attempt: int, **outcome) -> None:
    """One GitHub call, for the run report. Never the token or a request body."""
    ref = (params or {}).get("ref")
    trace.record(
        "github",
        method=method,
        path=path or "/",
        **({"ref": ref} if ref else {}),
        **({"attempt": attempt + 1} if attempt else {}),
        seconds=round(time.monotonic() - started, 2),
        **outcome,
    )


async def _request(
    method: str,
    repo: str,
    path: str,
    *,
    expected: tuple[int, ...] = (200,),
    accept: str = "application/vnd.github+json",
    params: dict | None = None,
    body: dict | None = None,
) -> httpx.Response:
    """Send one request about `repo` to GitHub. Any unexpected status becomes GitHubError."""
    _check_write_call(method, path, body)
    headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
    token = _token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    # Only reads are retried: a write might have reached GitHub before the error,
    # and sending it again could repeat it.
    delays = RETRY_DELAYS_S if method == "GET" else ()
    for attempt in range(len(delays) + 1):
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(
                base_url=_api_url(), timeout=TIMEOUT_S, follow_redirects=False
            ) as http:
                response = await http.request(
                    method, f"/repos/{repo}{path}", headers=headers, params=params, json=body
                )
            break
        except (httpx.ConnectError, httpx.ConnectTimeout) as err:
            # The connection never opened (often a failed DNS lookup), so retrying is safe.
            _record(method, path, params, started, attempt, error=_safe_error(err))
            if attempt < len(delays):
                log.warning(
                    "GitHub %s %s%s could not connect (%s); retrying in %ds",
                    method, repo, path, _safe_error(err), delays[attempt],
                )
                await asyncio.sleep(delays[attempt])
                continue
            log.warning("GitHub %s %s%s could not connect: %s", method, repo, path, _safe_error(err))
            raise GitHubError(f"could not reach GitHub ({type(err).__name__})") from None
        except httpx.TransportError as err:
            _record(method, path, params, started, attempt, error=_safe_error(err))
            log.warning("GitHub %s %s%s failed: %s", method, repo, path, _safe_error(err))
            raise GitHubError(f"could not reach GitHub ({type(err).__name__})") from None

    status = response.status_code
    _record(method, path, params, started, attempt, status=status)
    if status in expected:
        return response
    log.warning("GitHub %s %s%s returned HTTP %d", method, repo, path, status)
    if status == 401:
        raise GitHubError("GitHub refused the token; check GITHUB_TOKEN")
    if status in (403, 429) and token is None:
        raise GitHubError(
            "GitHub denied the call: without a token it allows only 60 calls an hour. Add a GITHUB_TOKEN "
            "(a read-only token for public repositories is enough) to raise that to 5,000"
        )
    if status in (403, 429):
        raise GitHubError("GitHub denied this action; check the token's permissions and rate limit")
    if status == 404 and token is None:
        raise GitHubError("not found on GitHub; a private repository needs GITHUB_TOKEN")
    if status == 404:
        raise GitHubError("not found on GitHub, or the token has no access to it")
    raise GitHubError(f"GitHub returned HTTP {status}")


# ---------- Reading ----------

async def get_default_branch(repo: str) -> str:
    """The repository's main branch, usually main or master."""
    _check_repo(repo)
    data = (await _request("GET", repo, "")).json()
    return _check_ref(str(data.get("default_branch") or ""))

async def list_files(repo: str, ref: str) -> list[str]:
    """All file paths in the repository at this branch or commit."""
    _check_repo(repo), _check_ref(ref)
    response = await _request(
        "GET", repo, f"/git/trees/{quote(ref, safe='/')}", params={"recursive": "1"}
    )
    data = response.json()
    paths = [item["path"] for item in data.get("tree", []) if item.get("type") == "blob"]
    if data.get("truncated") or len(paths) > MAX_FILES:
        log.warning("file list for %s is incomplete: the repository is very large", repo)
    return paths[:MAX_FILES]


async def read_file(repo: str, path: str, ref: str) -> str:
    """The text of one file at this branch or commit."""
    _check_repo(repo), _check_ref(ref), _check_path(path)
    response = await _request(
        "GET",
        repo,
        f"/contents/{quote(path, safe='/')}",
        accept="application/vnd.github.raw+json",
        params={"ref": ref},
    )
    if len(response.text) > MAX_FILE_CHARS:
        raise GitHubError(f"file is too large to read: {path}")
    return response.text


async def get_issue(repo: str, number: int) -> dict:
    """An open issue's number, title and body. A pull request number (GitHub serves pull
    requests from the same endpoint) or a closed issue is refused: a run works on an open issue."""
    _check_repo(repo)
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise GitHubError("issue number is not valid")
    data = (await _request("GET", repo, f"/issues/{number}")).json()
    if data.get("pull_request"):
        raise GitHubError(f"#{number} is a pull request, not an issue; give an issue number with --issue")
    if data.get("state") != "open":
        raise GitHubError(f"issue #{number} is closed; PatchPilot works only on open issues")
    return {
        "number": number,
        "title": str(data.get("title") or ""),
        "body": str(data.get("body") or "")[:MAX_TEXT_CHARS],
    }


async def get_diff(repo: str, base: str, head: str) -> str:
    """Everything that changed on `head` compared with `base`, as one diff."""
    _check_repo(repo), _check_ref(base), _check_ref(head)
    response = await _request(
        "GET",
        repo,
        f"/compare/{quote(base, safe='/')}...{quote(head, safe='/')}",
        accept="application/vnd.github.diff",
    )
    if len(response.text) > MAX_DIFF_CHARS:
        raise GitHubError("the diff is too large to read in one piece")
    return response.text


async def branch_head(repo: str, branch: str) -> str | None:
    """The commit a branch points at, or None when the branch does not exist."""
    _check_repo(repo), _check_ref(branch)
    response = await _request("GET", repo, f"/git/ref/heads/{quote(branch, safe='/')}", expected=(200, 404))
    if response.status_code == 404:
        return None
    return str(response.json()["object"]["sha"])


async def require_head(repo: str, branch: str, expected: str) -> None:
    """Refuse to go on when the branch is no longer at the commit PatchPilot last wrote:
    someone else has pushed to it, and PatchPilot never touches a branch it does not control."""
    head = await branch_head(repo, branch)
    if head != expected:
        raise GitHubError(
            f"branch {branch} has changed since PatchPilot last wrote to it "
            f"(expected {expected[:12]}, found {head[:12] if head else 'no branch'}); refusing to write"
        )


# ---------- Writing ----------

def _wrote(branch: str, commit: str, **details) -> None:
    """A commit PatchPilot put on its branch, for the run report. A resumed run takes the last
    one as the branch head it expects, even when the stage that wrote it failed later."""
    trace.record("branch_write", branch=branch, commit=commit, **details)


async def create_branch(repo: str, branch: str, from_branch: str) -> str:
    """Create `branch` from the tip of `from_branch` and return the commit it starts at.
    A branch that already exists is refused: PatchPilot writes only to a branch it created."""
    _check_write_repo(repo), _check_write_branch(branch), _check_ref(from_branch)
    if await branch_head(repo, branch) is not None:
        raise GitHubError(
            f"branch {branch} already exists; PatchPilot writes only to a branch it creates in this run"
        )
    start = await branch_head(repo, from_branch)
    if start is None:
        raise GitHubError(f"branch {from_branch} was not found")
    await _request(
        "POST", repo, "/git/refs", expected=(201,), body={"ref": f"refs/heads/{branch}", "sha": start}
    )
    _wrote(branch, start, created_from=from_branch)
    return start


async def write_file(repo: str, branch: str, path: str, content: str, message: str) -> str:
    """Create or replace one file on an agent branch as one commit. Returns the commit id."""
    _check_write_repo(repo), _check_write_branch(branch), _check_path(path, writing=True)
    if len(content) > MAX_FILE_CHARS:
        raise GitHubError(f"file is too large to write: {path}")
    if not message.strip() or len(message) > 500:
        raise GitHubError("commit message is empty or too long")

    url = f"/contents/{quote(path, safe='/')}"
    body = {
        "message": message.strip(),
        "branch": branch,
        "content": base64.b64encode(content.encode()).decode(),
    }
    # To replace a file, GitHub wants the id of the version being replaced.
    current = await _request("GET", repo, url, expected=(200, 404), params={"ref": branch})
    if current.status_code == 200:
        data = current.json()
        if not isinstance(data, dict):
            raise GitHubError(f"path is a folder, not a file: {path}")
        body["sha"] = data["sha"]
    response = await _request("PUT", repo, url, expected=(200, 201), body=body)
    commit = str(response.json()["commit"]["sha"])
    _wrote(branch, commit, path=path)
    return commit


async def open_pull_request(repo: str, head: str, base: str, title: str, description: str) -> dict:
    """Open a pull request from an agent branch into `base`. Returns {"number", "url", "created"}.

    If a pull request is already open for this branch, PatchPilot did not open it in this step,
    so it is refused rather than reused (a run opens its pull request once, as its last step).
    """
    _check_write_repo(repo), _check_write_branch(head), _check_ref(base)
    if not title.strip() or len(title) > 200 or len(description) > MAX_TEXT_CHARS:
        raise GitHubError("pull request title or description is empty or too long")

    owner = repo.split("/")[0]
    existing = await _request(
        "GET", repo, "/pulls", params={"head": f"{owner}:{head}", "state": "open"}
    )
    if existing.json():
        found = existing.json()[0]
        raise GitHubError(
            f"pull request #{found['number']} is already open for branch {head}; PatchPilot does not "
            "reuse a pull request it did not open. Look at it on GitHub, then close it or start a new run"
        )

    response = await _request(
        "POST",
        repo,
        "/pulls",
        expected=(201,),
        body={"title": title.strip(), "head": head, "base": base, "body": description},
    )
    data = response.json()
    return {"number": data["number"], "url": data["html_url"], "created": True}