"""Small fakes shared by the tests: a model server that answers from a list, and helpers to
run the front door (common/llm.py) against it without touching the network."""

import asyncio
import json
import os
import re
from unittest import mock

import httpx

from common import llm


def chat_reply(content: str, finish: str = "stop", prompt_tokens: int = 10) -> httpx.Response:
    """An OpenAI-style answer."""
    body = {"choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 3, "total_tokens": prompt_tokens + 3}}
    return httpx.Response(200, json=body)


def claude_reply(text: str, stop: str = "end_turn") -> httpx.Response:
    """An Anthropic Messages answer, with a thinking block first (to be left out)."""
    body = {"content": [{"type": "thinking", "thinking": "{not the answer}"}, {"type": "text", "text": text}],
            "stop_reason": stop, "usage": {"input_tokens": 20, "output_tokens": 5}}
    return httpx.Response(200, json=body)


class FakeServer:
    """Answers each request with the next prepared response and keeps what it received."""

    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0)

    def body(self, index: int = 0) -> dict:
        return json.loads(self.requests[index].content)


class Sleeps:
    """Stands in for asyncio.sleep: records the waits instead of waiting."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


def run_call(env: dict, server: FakeServer, output, stage: str | None = None, text: str = "material",
             sleeps: Sleeps | None = None):
    """call_llm() with these settings, against the fake server."""
    with mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(llm, "_transport", httpx.MockTransport(server)), \
            mock.patch.object(llm.asyncio, "sleep", sleeps or Sleeps()):
        llm.use_stage(stage)
        try:
            return asyncio.run(llm.call_llm("You review code.", text, output))
        finally:
            llm.use_stage(None)


_BLOCK = re.compile(r'^<<<(?:file (".*")|(\w+)) ([0-9a-f]{8})>>>$')


def parse_rendered(text: str) -> dict:
    """Read a message made by llm.render() back into the dictionary it came from, so tests can
    look at what a model was sent. Code blocks come back as text, exactly."""
    out: dict = {}
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        match = _BLOCK.match(line)
        if match:
            end = lines.index(f"<<<end {match.group(3)}>>>", i + 1)
            body = "\n".join(lines[i + 1:end])
            if match.group(1):
                out.setdefault("files", {})[json.loads(match.group(1))] = body
            else:
                out[match.group(2)] = body
            i = end + 1
            continue
        key, _, value = line.partition(": ")
        if line == "files:":
            out["files"] = {}
        elif not (line.endswith(":") and not value):   # "diff:" before its block
            out[key] = json.loads(value)
        i += 1
    return out


# Windows needs SYSTEMROOT (and friends) for Python's networking to start at all.
SYSTEM_VARS = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME", "LANG")


def base_env() -> dict[str, str]:
    """What a child process needs on any OS, without the caller's own settings; output in UTF-8."""
    env = {name: os.environ[name] for name in SYSTEM_VARS if name in os.environ}
    return {**env, "PATH": os.environ.get("PATH", ""), "PYTHONIOENCODING": "utf-8"}
