"""The whole happy flow, as a person would run it: the five agents as separate processes, the
orchestrator as a command, a fake model server and a fake GitHub on this machine.

Two stages use a different provider (Claude's own format for security, an OpenAI-style server
for everything else), so the test also shows that each stage really uses its own model.
It takes a few seconds; it is skipped when the agents' ports are already in use.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from common.llm import JSON_RULE
from tests.fakes import base_env

ROOT = Path(__file__).resolve().parent.parent
AGENT_MODULES = {
    9101: "agents.analysis_planning_agent",
    9102: "agents.development_testing_agent",
    9103: "agents.code_review_agent",
    9104: "agents.security_agent",
    9105: "agents.integration_release_agent",
}
FILES = {"app.py": "def login(user, password):\n    return password == 'admin'\n", "README.md": "# demo\n"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def port_busy(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


# ---------- The fake model ----------

def answer_for(system: str) -> dict:
    """A valid answer for whichever report the prompt's schema describes."""
    schema = json.loads(system.split(JSON_RULE, 1)[1].strip())
    props = set(schema.get("properties", {}))
    if {"paths", "reason"} <= props:
        return {"paths": ["app.py", "not-a-real-file.py"], "reason": "the login code"}
    if "implementation_plan" in props:
        return {"status": "COMPLETED", "task_summary": "t", "repository_summary": "r", "selected_approach": "a",
                "implementation_plan": [{"step": 1, "description": "check the password safely", "files": ["app.py"]}]}
    if "review_scope" in props:
        return {"status": "COMPLETED", "review_scope": "app.py", "summary": "s", "decision": "APPROVED_WITH_COMMENTS",
                "findings": [{"id": "R1", "severity": "low", "category": "style", "title": "naming",
                              "description": "d", "file": "app.py"}]}
    if "overall_risk" in props:
        return {"status": "COMPLETED", "assessment_scope": "app.py", "summary": "s", "overall_risk": "low",
                "findings": []}
    if "scope" in props:
        return {"scope": "review_and_security", "reason": "the request asks for a review"}
    if props == {"ok"}:  # --check's connection test
        return {"ok": True}
    raise AssertionError(f"unexpected schema with {sorted(props)}")


class FakeModel:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []  # (format, model)
        self.app = Starlette(routes=[
            Route("/v1/chat/completions", self.chat, methods=["POST"]),
            Route("/v1/messages", self.messages, methods=["POST"]),
            Route("/v1/models", self.models),
        ])

    async def chat(self, request: Request):
        body = await request.json()
        self.calls.append(("openai", body["model"]))
        text = "<think>{let me think}</think>" + json.dumps(answer_for(body["messages"][0]["content"]))
        return JSONResponse({"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                             "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}})

    async def messages(self, request: Request):
        if request.headers.get("x-api-key") != "sk-ant-test":
            return JSONResponse({"type": "error", "error": {"type": "authentication_error", "message": "bad"}}, 401)
        body = await request.json()
        self.calls.append(("anthropic", body["model"]))
        return JSONResponse({"content": [{"type": "text", "text": json.dumps(answer_for(body["system"]))}],
                             "stop_reason": "end_turn", "usage": {"input_tokens": 100, "output_tokens": 20}})

    async def models(self, request: Request):
        return JSONResponse({"data": [{"id": "local-model"}, {"id": "claude-test"}], "has_more": False})


# ---------- The fake GitHub (read-only) ----------

async def repo(request: Request):
    return JSONResponse({"default_branch": "main"})


async def tree(request: Request):
    return JSONResponse({"tree": [{"path": p, "type": "blob"} for p in FILES], "truncated": False})


async def contents(request: Request):
    path = request.path_params["path"]
    return PlainTextResponse(FILES[path]) if path in FILES else PlainTextResponse("", 404)


GITHUB = Starlette(routes=[
    Route("/repos/demo/app", repo),
    Route("/repos/demo/app/git/trees/{ref}", tree),
    Route("/repos/demo/app/contents/{path:path}", contents),
])


def serve(app, port: int) -> uvicorn.Server:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    server.thread = threading.Thread(target=server.run, daemon=True)
    server.thread.start()
    return server


class HappyFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if any(port_busy(p) for p in AGENT_MODULES):
            raise unittest.SkipTest("the agents' ports 9101-9105 are in use")
        cls.model, model_port, github_port = FakeModel(), free_port(), free_port()
        cls.servers = [serve(cls.model.app, model_port), serve(GITHUB, github_port)]
        cls.runs = tempfile.TemporaryDirectory()
        cls.env = {
            **base_env(),
            "A2A_SERVICE_TOKEN": "e2e-" + "t" * 40,
            "MODEL": "openai_compatible:local-model",
            "LLM_BASE_URL": f"http://127.0.0.1:{model_port}/v1",
            "LLM_API_KEY": "local",
            "MODEL_SECURITY": "anthropic:claude-test",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model_port}",
            "ANTHROPIC_API_KEY": "sk-ant-test",
            "GITHUB_API_URL": f"http://127.0.0.1:{github_port}",
            "PATCHPILOT_RUNS_DIR": cls.runs.name,
        }
        cls.agents = [
            subprocess.Popen([sys.executable, "-m", module], cwd=ROOT, env=cls.env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8")
            for module in AGENT_MODULES.values()
        ]
        deadline = time.monotonic() + 30
        for port in AGENT_MODULES:
            while not port_busy(port):
                if time.monotonic() > deadline:
                    cls.tearDownClass()
                    raise AssertionError("the agents did not start")
                time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        for agent in getattr(cls, "agents", []):
            agent.terminate()
            agent.wait(timeout=10)
        for server in getattr(cls, "servers", []):
            server.should_exit = True
        for server in getattr(cls, "servers", []):
            server.thread.join(timeout=10)
        if hasattr(cls, "runs"):
            cls.runs.cleanup()

    def orchestrator(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "orchestrator", *args], cwd=ROOT, env=env or self.env,
                              capture_output=True, text=True, encoding="utf-8", timeout=120)

    def test_1_check_says_all_good(self):
        done = self.orchestrator("--check")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("anthropic:claude-test", done.stderr)
        self.assertIn("answered in", done.stderr)
        self.assertIn("security           running with anthropic:claude-test", done.stderr)
        self.assertIn("All good", done.stderr)

    def test_2_review_and_security_with_two_providers(self):
        before = len(self.model.calls)
        done = self.orchestrator("--repo", "demo/app", "Review the login code")
        self.assertIn(done.returncode, (0, 2), done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result["status"], result["scope"]), ("completed", "review_and_security"))
        self.assertEqual(result["results"]["code_review"]["decision"], "APPROVED_WITH_COMMENTS")
        self.assertEqual(result["results"]["security"]["overall_risk"], "low")

        live = done.stderr
        if os.environ.get("PATCHPILOT_SHOW_LIVE"):  # to see what a person would see
            print("\n" + live)
        for expected in ("Scope                          review_and_security (chosen by the model)",
                         "orchestrator → code review", "  code review                  picked 1 of 2 files",
                         "asking openai_compatible:local-model which files matter", "code review → orchestrator",
                         "orchestrator → security", "asking anthropic:claude-test",
                         "security → orchestrator", "Done"):
            self.assertIn(expected, live)
        self.assertLess(live.index("orchestrator → code review"), live.index("security → orchestrator"))

        # Each stage asked its own model: security went to Claude's format, everything else did not.
        calls = self.model.calls[before:]
        self.assertIn(("anthropic", "claude-test"), calls)
        self.assertTrue(all(model == "local-model" for fmt, model in calls if fmt == "openai"))
        report = Path(result["report"], "report.json").read_text(encoding="utf-8")
        self.assertIn('"provider": "anthropic"', report)
        self.assertNotIn("sk-ant-test", report)

    def test_3_a_stage_on_a_provider_that_is_not_set_up_stops_before_any_work(self):
        before = len(self.model.calls)
        env = {**self.env, "MODEL_REVIEW": "huggingface:openai/gpt-oss-120b"}
        done = self.orchestrator("--repo", "demo/app", "--scope", "plan", "Plan a fix", env=env)
        self.assertEqual(done.returncode, 1)
        self.assertIn("stage review (MODEL_REVIEW): huggingface: HF_TOKEN is empty", done.stderr)
        self.assertEqual(self.model.calls[before:], [])

    def test_4_an_unknown_model_name_stops_with_a_suggestion(self):
        env = {**self.env, "MODEL_PLANNING": "anthropic:claude-tset"}
        done = self.orchestrator("--repo", "demo/app", "--scope", "plan", "Plan a fix", env=env)
        self.assertEqual(done.returncode, 1)
        self.assertIn("no model named 'claude-tset'; did you mean claude-test?", done.stderr)

    def test_5_agents_with_older_settings_are_noticed(self):
        env = {**self.env, "MODEL_REVIEW": "anthropic:claude-test"}  # the review agent still runs local-model
        done = self.orchestrator("--repo", "demo/app", "--scope", "code_review", "Review", env=env)
        self.assertEqual(done.returncode, 1)
        self.assertIn("the code review agent runs with openai_compatible:local-model, but .env now says "
                      "anthropic:claude-test", done.stderr)

    def test_6_quiet_prints_only_the_summary(self):
        done = self.orchestrator("--repo", "demo/app", "--scope", "plan", "--quiet", "Plan a safer password check")
        self.assertIn(done.returncode, (0, 2), done.stderr)
        self.assertEqual(json.loads(done.stdout)["results"]["analysis_planning"]["status"], "COMPLETED")
        self.assertNotIn("orchestrator →", done.stderr)


if __name__ == "__main__":
    unittest.main()
