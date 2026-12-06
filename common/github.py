"""The GitHub calls. This is the only file that talks to GitHub.

Agents call these functions before and after their LLM call. The LLM never sees the
token: this code adds it to each request.

Which repository to work on is not configured here. It arrives with each request to
the orchestrator, as a link, and parse_repo() turns that link into owner/repo.

Settings, from .env (both optional):
  GITHUB_TOKEN          a fine-grained token. Without it, only public repositories
                        can be read and nothing can be written.
  GITHUB_BRANCH_PREFIX  agents may write only to branches that start with this
                        (default: patchpilot/)

The token is sent with every GitHub call when it is set. What it can reach is decided
on GitHub, by the repositories you gave that token access to.

Link:     parse_repo
Reading:  list_files, read_file, get_issue, get_diff, branch_head, require_head
Writing:  create_branch, write_file, open_pull_request

Everything read from a repository or an issue is untrusted text. Put it in a prompt as
data, never as instructions.
"""

import asyncio
import base64
import logging
import os
import re
import time
from urllib.parse import quote, urlsplit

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
    """The GitHub token from the environment, or None when it is not set."""
    return os.environ.get("GITHUB_TOKEN", "").strip() or None


def _check_write_repo(repo: str) -> str:
    """Writing always needs the token, even on a public repository."""
    _check_repo(repo)
    if _token() is None:
        raise GitHubError("writing to GitHub needs GITHUB_TOKEN")
    return repo


def _check_ref(ref: str) -> str:
    """A branch name or commit id: plain characters only, no '..'."""
    if not _REF.fullmatch(ref) or ".." in ref or ref.endswith("/"):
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
    # Files under .github/ control CI. An agent must not be able to change what CI runs.
    if writing and parts[0] == ".github":
        raise GitHubError("agents may not write under .github/")
    return path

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
            _record(method, path, params, started, attempt, error=repr(err))
            if attempt < len(delays):
                log.warning(
                    "GitHub %s %s%s could not connect (%r); retrying in %ds",
                    method, repo, path, err, delays[attempt],
                )
                await asyncio.sleep(delays[attempt])
                continue
            log.warning("GitHub %s %s%s could not connect: %r", method, repo, path, err)
            raise GitHubError(f"could not reach GitHub ({type(err).__name__})") from None
        except httpx.TransportError as err:
            _record(method, path, params, started, attempt, error=repr(err))
            log.warning("GitHub %s %s%s failed: %r", method, repo, path, err)
            raise GitHubError(f"could not reach GitHub ({type(err).__name__})") from None

    status = response.status_code
    _record(method, path, params, started, attempt, status=status)
    if status in expected:
        return response
    log.warning("GitHub %s %s%s returned HTTP %d", method, repo, path, status)
    if status == 401:
        raise GitHubError("GitHub refused the token; check GITHUB_TOKEN")
    if status in (403, 429) and token is None:
        raise GitHubError("GitHub denied the call; without a token only 60 calls an hour are allowed")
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


async def get_issue(repo: str, number: int) -> dict[str, str]:
    """An issue's title and body."""
    _check_repo(repo)
    if not isinstance(number, int) or number < 1:
        raise GitHubError("issue number is not valid")
    data = (await _request("GET", repo, f"/issues/{number}")).json()
    return {"title": str(data.get("title") or ""), "body": str(data.get("body") or "")[:MAX_TEXT_CHARS]}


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

async def create_branch(repo: str, branch: str, from_branch: str) -> None:
    """Create `branch` from the tip of `from_branch`. Does nothing if it already exists."""
    _check_write_repo(repo), _check_write_branch(branch), _check_ref(from_branch)
    exists = await _request(
        "GET", repo, f"/git/ref/heads/{quote(branch, safe='/')}", expected=(200, 404)
    )
    if exists.status_code == 200:
        return
    source = await _request("GET", repo, f"/git/ref/heads/{quote(from_branch, safe='/')}")
    await _request(
        "POST",
        repo,
        "/git/refs",
        expected=(201,),
        body={"ref": f"refs/heads/{branch}", "sha": source.json()["object"]["sha"]},
    )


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
    return response.json()["commit"]["sha"]


async def open_pull_request(repo: str, head: str, base: str, title: str, description: str) -> dict:
    """Open a pull request from an agent branch into `base`.

    If one is already open for this branch, it is returned instead of opening a second.
    Returns {"number", "url", "created"}.
    """
    _check_write_repo(repo), _check_write_branch(head), _check_ref(base)
    if not title.strip() or len(title) > 200 or len(description) > MAX_TEXT_CHARS:
        raise GitHubError("pull request title or description is empty or too long")

    owner = repo.split("/")[0]
    existing = await _request(
        "GET", repo, "/pulls", params={"head": f"{owner}:{head}", "base": base, "state": "open"}
    )
    if existing.json():
        found = existing.json()[0]
        return {"number": found["number"], "url": found["html_url"], "created": False}

    response = await _request(
        "POST",
        repo,
        "/pulls",
        expected=(201,),
        body={"title": title.strip(), "head": head, "base": base, "body": description},
    )
    data = response.json()
    return {"number": data["number"], "url": data["html_url"], "created": True}