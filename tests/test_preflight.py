"""The checks before any work (orchestrator/preflight.py) and the live view (orchestrator/live.py)."""

import asyncio
import contextlib
import io
import os
import unittest
from unittest import mock

import httpx
from a2a.types import AgentCapabilities, AgentCard, AgentExtension

from common import llm
from orchestrator import live, preflight
from schemas.code_review import CodeReviewReport
from schemas.common import MODEL_EXTENSION, SETUP_EXTENSION
from tests.fakes import FakeServer

LOCAL = {"MODEL": "openai_compatible:qwen-4b", "LLM_BASE_URL": "http://localhost:8080/v1", "LLM_API_KEY": "x",
         "A2A_SERVICE_TOKEN": "test-secret"}


def shown(fn, *args):
    """Run fn and return what the live view printed (and fn's result or exception)."""
    out = io.StringIO()
    live.enable(True)
    with contextlib.redirect_stderr(out):
        try:
            result = fn(*args)
        except Exception as err:  # returned so the test can look at it
            result = err
    return out.getvalue(), result


class Settings(unittest.TestCase):
    def test_ready_providers_and_each_stages_model_are_listed(self):
        env = {**LOCAL, "MODEL_REVIEW": "anthropic:claude-sonnet-5-5", "ANTHROPIC_API_KEY": "k",
               "OPENAI_API_KEY": "k2"}
        text, result = shown(preflight.check_settings, env)
        self.assertIsInstance(result, list)
        self.assertIn("anthropic          ready   https://api.anthropic.com", text)
        self.assertIn("openai             ready, not used", text)
        self.assertIn("ollama             ready, not used", text)  # needs nothing, so always ready
        self.assertNotIn("huggingface", text)  # neither set up nor used: not mentioned
        self.assertIn("scope, planning, development, security, release", text)
        self.assertNotIn("k2", text)

    def test_a_stage_on_a_provider_that_is_not_set_up_stops_the_run(self):
        env = {**LOCAL, "MODEL_SECURITY": "huggingface:openai/gpt-oss-120b", "MODEL_REVIEW": "groq:llama"}
        text, err = shown(preflight.check_settings, env)
        self.assertIsInstance(err, RuntimeError)
        message = str(err)
        self.assertIn("Stopped before any work: 2 stages use a model that is not set up.", message)
        self.assertIn("stage security (MODEL_SECURITY): huggingface: HF_TOKEN is empty", message)
        self.assertIn("stage review (MODEL_REVIEW): groq: GROQ_BASE_URL is empty", message)
        self.assertIn("docker compose up -d", message)
        self.assertIn("huggingface        not set up: HF_TOKEN is empty", text)

    def test_one_problem_shared_by_several_stages_is_one_line(self):
        _, err = shown(preflight.check_settings, {"MODEL": "openai:gpt-6.2-sol"})
        lines = [l for l in str(err).splitlines() if "OPENAI_API_KEY" in l]
        self.assertEqual(lines, ["  - stages scope, planning, development, review, security, release (MODEL): "
                                 "openai: OPENAI_API_KEY is empty"])


class FirstRun(unittest.TestCase):
    def test_nothing_set_up_says_how_to_start(self):
        _, err = shown(preflight.check_settings, {})
        self.assertIn("PatchPilot is not set up yet. Run python3 configure.py", str(err))
        self.assertNotIn("stage", str(err))  # no list of six identical problems

    def test_a_missing_shared_secret_is_found_before_any_work(self):
        env = {k: v for k, v in LOCAL.items() if k != "A2A_SERVICE_TOKEN"}
        _, err = shown(preflight.check_settings, env)
        self.assertIn("A2A_SERVICE_TOKEN (the agents' shared secret) is empty", str(err))

    def test_no_model_with_a_secret_is_one_line_not_six(self):
        _, err = shown(preflight.check_settings, {"A2A_SERVICE_TOKEN": "s", "OPENAI_API_KEY": "k"})
        self.assertEqual(str(err).count("no model chosen"), 1)
        self.assertIn("configure.py", str(err))


class CheckCommand(unittest.TestCase):
    def test_check_with_nothing_set_up_says_how_to_start(self):
        from orchestrator import workflows
        out = io.StringIO()
        live.enable(True)
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(out):
            code = asyncio.run(workflows.run_check())
        self.assertEqual(code, 1)
        self.assertIn("PatchPilot is not set up yet. Run python3 configure.py", out.getvalue())


class AgentsStarting(unittest.TestCase):
    def test_check_waits_for_agents_that_are_still_starting(self):
        from orchestrator import workflows
        answers = {name: [None, None, card("m")] for name in workflows.AGENTS}

        async def fetch(http, name, url):
            return answers[name].pop(0)

        async def no_wait(seconds):
            return None

        with mock.patch.object(workflows, "fetch_card", new=fetch), \
                mock.patch.object(workflows.asyncio, "sleep", new=no_wait), \
                contextlib.redirect_stderr(io.StringIO()):
            cards = asyncio.run(workflows._cards_when_up(None, list(workflows.AGENTS)))
        self.assertTrue(all(c is not None for c in cards))

    def test_an_agent_that_never_starts_is_reported_after_the_wait(self):
        from orchestrator import workflows
        sleeps = []

        async def fetch(http, name, url):
            return None

        async def no_wait(seconds):
            sleeps.append(seconds)

        with mock.patch.object(workflows, "fetch_card", new=fetch), \
                mock.patch.object(workflows.asyncio, "sleep", new=no_wait), \
                contextlib.redirect_stderr(io.StringIO()):
            cards = asyncio.run(workflows._cards_when_up(None, ["code_review"]))
        self.assertEqual(cards, [None])
        self.assertEqual(sum(sleeps), workflows.AGENT_START_WAIT_S)


class ModelNames(unittest.TestCase):
    def check(self, env, server):
        with mock.patch.object(llm, "_transport", httpx.MockTransport(server)):
            return shown(lambda: asyncio.run(preflight.check_model_names(env)))

    def test_known_names_pass_with_one_list_request_per_provider(self):
        server = FakeServer(httpx.Response(200, json={"data": [{"id": "qwen-4b"}]}))
        text, result = self.check(LOCAL, server)
        self.assertIsNone(result)
        self.assertEqual(len(server.requests), 1)

    def test_an_unknown_name_stops_with_the_closest_names(self):
        server = FakeServer(httpx.Response(200, json={"data": [{"id": "qwen-4b-instruct"}, {"id": "llama"}]}))
        _, err = self.check(LOCAL, server)
        self.assertIsInstance(err, RuntimeError)
        self.assertIn("has no model named 'qwen-4b'; did you mean qwen-4b-instruct?", str(err))

    def test_a_provider_without_a_list_is_skipped_with_a_note(self):
        text, result = self.check(LOCAL, FakeServer(httpx.Response(404)))
        self.assertIsNone(result)
        self.assertIn("model name not checked", text)

    def test_a_server_that_cannot_be_reached_is_named(self):
        def down(request):
            raise httpx.ConnectError("connection refused")
        _, err = self.check({"MODEL": "ollama:qwen3:8b"}, down)
        self.assertIn("cannot reach ollama at", str(err))
        self.assertIn("is it running", str(err))

    def test_a_refused_key_is_found_before_the_run(self):
        env = {"MODEL": "openai:gpt-6.2-sol", "OPENAI_API_KEY": "sk-wrong"}
        server = FakeServer(httpx.Response(401, json={"error": {"message": "Incorrect API key provided"}}))
        _, err = self.check(env, server)
        self.assertIn("openai refused the key", str(err))
        self.assertIn("Incorrect API key provided", str(err))


def card(model: str | None, problem: str | None = None) -> AgentCard:
    caps = AgentCapabilities(streaming=True)
    if model:
        caps.extensions.append(AgentExtension(uri=MODEL_EXTENSION, params={"model": model}))
    if problem:
        caps.extensions.append(AgentExtension(uri=SETUP_EXTENSION, params={"problem": problem}))
    return AgentCard(name="a", capabilities=caps)


class Agents(unittest.TestCase):
    def test_agents_with_todays_settings_pass(self):
        preflight.check_agents({"code_review": card("openai_compatible:qwen-4b"), "security": card(None)}, LOCAL)

    def test_an_agent_with_older_settings_stops_the_run(self):
        env = {**LOCAL, "MODEL_REVIEW": "anthropic:claude-sonnet-5-5"}
        with self.assertRaises(RuntimeError) as caught:
            preflight.check_agents({"code_review": card("openai_compatible:qwen-4b")}, env)
        self.assertIn("the code review agent runs with openai_compatible:qwen-4b, but .env now says "
                      "anthropic:claude-sonnet-5-5", str(caught.exception))
        self.assertIn("docker compose up -d", str(caught.exception))


class AgentsNotSetUp(unittest.TestCase):
    def test_an_agent_that_is_not_set_up_stops_the_run_with_its_reason(self):
        with self.assertRaises(RuntimeError) as caught:
            preflight.check_agents({"security": card(None, "A2A_SERVICE_TOKEN (the agents' shared secret) is empty")}, LOCAL)
        self.assertIn("the security agent is not set up: A2A_SERVICE_TOKEN", str(caught.exception))
        self.assertIn("configure.py", str(caught.exception))

    def test_its_tasks_are_refused_with_the_same_reason(self):
        from common.a2a_server import _not_set_up
        refuse = _not_set_up("review", "no model chosen")
        with self.assertRaises(llm.LLMError) as caught:
            asyncio.run(refuse("anything"))
        self.assertIn("the review agent is not set up: no model chosen", str(caught.exception))


class LiveView(unittest.TestCase):
    def test_text_from_agents_cannot_control_the_terminal(self):
        cleaned = live.safe("ok\x1b[2J\x07 done\nnext")
        for control in ("\x1b", "\x07", "\n"):
            self.assertNotIn(control, cleaned)
        self.assertTrue(cleaned.startswith("ok") and cleaned.endswith("next"))
        self.assertTrue(live.safe("x" * 500).endswith("…"))

    def test_a_review_summary(self):
        report = CodeReviewReport.model_validate({
            "status": "COMPLETED", "review_scope": "s", "summary": "s", "decision": "APPROVED_WITH_COMMENTS",
            "findings": [{"id": "1", "severity": "medium", "category": "c", "title": "t", "description": "d"},
                         {"id": "2", "severity": "low", "category": "c", "title": "t", "description": "d"}],
        })
        self.assertEqual(live.summary(report),
                         "COMPLETED, decision: APPROVED_WITH_COMMENTS, 2 findings (1 medium, 1 low)")

    def test_quiet_prints_nothing(self):
        out = io.StringIO()
        live.enable(False)
        with contextlib.redirect_stderr(out):
            live.say("a", "b")
        live.enable(True)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
