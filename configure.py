"""PatchPilot setup: asks a few questions and writes your .env file.

    python3 configure.py        (on Windows: python configure.py)

It needs nothing but Python 3.9 or newer: no packages, no Docker yet. It
  1. asks which model provider(s) you want, and checks each key with the provider's free
     "list models" request (for Ollama: that it is running and the model is pulled);
  2. asks which model each stage uses (one for all, or one per stage);
  3. asks for a GitHub token (optional) and creates the agents' shared secret itself;
  4. shows the result with keys hidden, then writes .env (on macOS and Linux readable only by
     you). An existing .env is first copied to .env.backup. Settings it does not ask about are
     kept. On Linux it also records your user id, so run reports in runs/ belong to you.

Editing .env by hand keeps working; see .env.example and the README.
"""

import getpass
import json
import os
import re
import secrets
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from providers.catalog import CHECKED_ON, PROVIDERS  # noqa: E402  (plain data, standard library only)

STAGES = {
    "scope": "the orchestrator choosing what to run",
    "planning": "planning",
    "development": "writing code",
    "review": "code review",
    "security": "security review",
    "release": "writing the pull request",
}
TIMEOUT_S = 15
_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
RESERVED = set(PROVIDERS) | {"llm", "hf", "model"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


# ---------- Small helpers (tested in tests/test_configure.py) ----------

def clean_value(value: str) -> str:
    """A value goes into .env as one plain word: no spaces, quotes, # or control characters."""
    value = value.strip()
    if not value or any(c.isspace() or not c.isprintable() or c in "\"'#`$" for c in value):
        raise ValueError("this value has spaces, quotes or other characters .env cannot hold")
    return value


def for_docker(url: str) -> str:
    """The agents run in Docker, where "localhost" is the container itself: use the machine's
    name inside Docker instead."""
    parts = urlsplit(url)
    if parts.hostname in LOCAL_HOSTS:
        netloc = "host.docker.internal" + (f":{parts.port}" if parts.port else "")
        return urlunsplit(parts._replace(netloc=netloc))
    return url


def update_env_text(text: str, values: dict[str, str], disable: list[str]) -> str:
    """Set `values` in a .env text: an existing line (or a commented example line) for the
    setting is replaced in place, the others are added at the end. Lines for the settings in
    `disable` are commented out. Everything else is kept as it was."""
    lines = text.splitlines()
    done = set()
    for i, line in enumerate(lines):
        match = re.match(r"^(#\s?)?([A-Z][A-Z0-9_]*)=", line)
        if not match:
            continue
        name, commented = match.group(2), bool(match.group(1))
        if name in values and name not in done:
            lines[i] = f"{name}={values[name]}"
            done.add(name)
        elif name in values and not commented:
            lines[i] = f"# {line}"   # a second active line for the same setting: keep only ours
        elif name in disable and not commented:
            lines[i] = f"# {line}"
    missing = [n for n in values if n not in done]
    if missing:
        lines += ["", "# ---------- Added by configure.py ----------"] + [f"{n}={values[n]}" for n in missing]
    return "\n".join(lines) + "\n"


def read_env(text: str) -> dict[str, str]:
    found = {}
    for line in text.splitlines():
        match = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if match:
            found[match.group(1)] = match.group(2).strip()
    return found


def write_private(path: Path, text: str) -> None:
    """Write a file only its owner can read: it holds keys. Windows cannot restrict a file
    this way; there the file is written normally (it is kept out of git all the same)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def list_models(url: str, headers: dict[str, str]) -> tuple[str, list[str]]:
    """GET a provider's model list. Returns ("ok", names), ("refused", []) or ("unreachable", [])."""
    request = urllib.request.Request(url, headers={"User-Agent": "PatchPilot-configure", **headers})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:  # https is verified
            data = json.loads(response.read(20_000_000))
    except urllib.error.HTTPError as err:
        return ("refused" if err.code in (401, 403) else "unreachable"), []
    except (urllib.error.URLError, OSError, ValueError):
        return "unreachable", []
    items = data.get("data") if isinstance(data, dict) else None
    return "ok", [m["id"] for m in items or [] if isinstance(m, dict) and isinstance(m.get("id"), str)]


# ---------- Questions ----------

def ask(question: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    answer = input(f"{question}{hint}: ").strip()
    return answer or default


def ask_value(question: str, default: str = "", secret: bool = False) -> str:
    while True:
        raw = getpass.getpass(f"{question} (hidden): ") if secret else ask(question, default)
        try:
            return clean_value(raw)
        except ValueError as err:
            print(f"  {err}; try again.")


def yes(question: str, default: bool = True) -> bool:
    answer = ask(question + (" (Y/n)" if default else " (y/N)")).lower()
    return default if not answer else answer.startswith("y")


def choose(question: str, options: list[str]) -> int:
    for number, option in enumerate(options, 1):
        print(f"  {number}. {option}")
    while True:
        answer = ask(question)
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer) - 1
        print(f"  Type a number from 1 to {len(options)}.")


def check_model(names: list[str], model: str) -> None:
    if names and model.split(":")[0] not in names and model not in names:
        close = [n for n in names if model.split("-")[0] in n][:3]
        print(f"  Note: the provider did not list '{model}'." + (f" Similar: {', '.join(close)}" if close else ""))


def set_up_provider(values: dict[str, str], trusted: set[str]) -> str:
    """Ask about one provider; add its settings to `values`. Returns provider:model."""
    names = list(PROVIDERS)
    index = choose("Which provider?", [PROVIDERS[n]["label"] for n in names])
    name, info = names[index], PROVIDERS[names[index]]
    if info.get("note"):
        print(f"  Good to know: {info['note']}")

    if name == "ollama":
        status, models = list_models("http://localhost:11434/v1/models", {})
        if status != "ok":
            print("  Ollama is not answering at http://localhost:11434. Start it (and pull a model), then run setup again,")
            print("  or carry on and fix it later.")
        elif models:
            print(f"  Models pulled in Ollama: {', '.join(models[:15])}")
        model = ask_value("Model name", models[0] if models else "")
        context = ask_value("The context Ollama runs with (OLLAMA_CONTEXT_LENGTH), in tokens", "16384")
        values["OLLAMA_CONTEXT_TOKENS"] = context
        print(f"  Start Ollama with OLLAMA_CONTEXT_LENGTH={context}, so it really uses that context.")
        return f"ollama:{model}"

    if name == "openai_compatible":
        server = ask_value("A short name for this server (letters, digits, _), or keep the default", "openai_compatible")
        while server != "openai_compatible" and (not _NAME.fullmatch(server) or server in RESERVED):
            print("  Use lowercase letters, digits and _, starting with a letter, and not a built-in name.")
            server = ask_value("A short name for this server", "openai_compatible")
        prefix = "LLM" if server == "openai_compatible" else server.upper()
        url = ask_value("Its address as this computer reaches it, ending at /v1 (e.g. http://localhost:1234/v1)")
        key = ask_value("Its key (leave empty if it needs none; type -)", "-")
        key = "" if key == "-" else key
        status, models = list_models(url.rstrip("/") + "/models", {"Authorization": f"Bearer {key}"} if key else {})
        print("  The server answered." if status == "ok" else f"  Could not check the server ({status}).")
        docker_url = for_docker(url)
        if docker_url != url:
            print(f"  Inside Docker this becomes {docker_url}.")
        host = urlsplit(docker_url).hostname or ""
        if urlsplit(docker_url).scheme == "http" and host not in LOCAL_HOSTS | {"host.docker.internal"}:
            trusted.add(host)
        values[f"{prefix}_BASE_URL"] = docker_url
        if key or prefix == "LLM":
            values[f"{prefix}_API_KEY"] = key or "not-needed"
        model = ask_value("Model name, exactly as the server lists it", models[0] if models else "")
        check_model(models, model)
        return f"{server}:{model}"

    # A hosted provider: only the key is needed.
    if info.get("key_page"):
        print(f"  Get a key at: {info['key_page']}")
    key = ask_value(f"{info['key_setting']}", secret=True)
    headers = ({"x-api-key": key, "anthropic-version": "2023-06-01"} if name == "anthropic"
               else {"Authorization": f"Bearer {key}"})
    suffix = "/v1/models?limit=1000" if name == "anthropic" else "/models"
    status, models = list_models(info["default_url"] + suffix, headers)
    if info.get("key_check_url"):  # the model list is public here: check the key on its own
        status, _ = list_models(info["key_check_url"], headers)
    print({"ok": "  The key works.", "refused": "  The provider refused this key: check it, then run setup again.",
           "unreachable": "  Could not check the key right now (no connection?)."}[status])
    values[info["key_setting"]] = key
    print(f"  Suggested model (checked {CHECKED_ON}): {info['suggested_model']}. Others: {info['other_models']}")
    model = ask_value("Model name", info["suggested_model"])
    check_model([m for m in models], model.split(":")[0] if name == "huggingface" else model)
    return f"{name}:{model}"


def main() -> int:
    print(__doc__.split("\n\n")[0] + "\n")
    env_path, example = ROOT / ".env", ROOT / ".env.example"
    existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    current = read_env(existing)
    values: dict[str, str] = {}
    trusted: set[str] = {h.strip() for h in current.get("TRUSTED_HTTP_HOSTS", "").split(",") if h.strip()}

    models = [set_up_provider(values, trusted)]
    while yes("\nAdd another provider?", default=False):
        models.append(set_up_provider(values, trusted))

    print()
    stage_lines: dict[str, str] = {}
    if len(models) == 1 or yes(f"Use {models[0]} for every stage?"):
        values["MODEL"] = models[0]
    else:
        values["MODEL"] = models[choose("Model for every stage not set below", models)]
        for stage, what in STAGES.items():
            pick = models[choose(f"Model for {stage} ({what})", models)]
            if pick != values["MODEL"]:
                stage_lines[f"MODEL_{stage.upper()}"] = pick
    values.update(stage_lines)

    print("\nGitHub: reading a public repository works without a token, but GitHub then allows only 60 calls")
    print("an hour. A token raises that to 5,000; writing changes needs one (see the README, 'Create a GitHub token').")
    if not current.get("GITHUB_TOKEN") or yes("Replace the GitHub token in your .env?", default=False):
        token = getpass.getpass("GitHub token (hidden; leave empty for none): ").strip()
        if token:
            values["GITHUB_TOKEN"] = clean_value(token)
    if not current.get("A2A_SERVICE_TOKEN"):
        values["A2A_SERVICE_TOKEN"] = secrets.token_urlsafe(32)
    if trusted:
        values["TRUSTED_HTTP_HOSTS"] = ",".join(sorted(trusted))
    if sys.platform.startswith("linux"):  # Docker on Linux: reports in runs/ are written as you
        values["PATCHPILOT_UID"], values["PATCHPILOT_GID"] = str(os.getuid()), str(os.getgid())

    disable = [f"MODEL_{s.upper()}" for s in STAGES if f"MODEL_{s.upper()}" not in values]
    secret_names = {"GITHUB_TOKEN", "A2A_SERVICE_TOKEN"} | {i["key_setting"] for i in PROVIDERS.values() if i["key_setting"]}
    print("\nThese settings will be written to .env:")
    for name, value in values.items():
        shown = "(hidden)" if (name in secret_names or name.endswith("_API_KEY")) and value else value
        print(f"  {name}={shown}")
    if not yes("Write them?"):
        print("Nothing was written.")
        return 1

    if existing:
        write_private(ROOT / ".env.backup", existing)
        print("Your old .env is saved as .env.backup.")
    base = existing or (example.read_text(encoding="utf-8") if example.exists() else "")
    write_private(env_path, update_env_text(base, values, disable))
    (ROOT / "runs").mkdir(exist_ok=True)  # created by you, not by Docker, so reports can be written
    where = "keep it private" if os.name == "nt" else "readable only by you"
    print(f"\n.env is written ({where}; it is never committed). Next:")
    print("  docker compose up -d --build")
    print("  docker compose run --rm orchestrator --check")
    print('  docker compose run --rm orchestrator --repo https://github.com/OWNER/REPO --scope review_and_security "Review this repository"')
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("\nStopped; nothing was written.")
        sys.exit(1)
