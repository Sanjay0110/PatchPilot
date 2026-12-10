"""The front door (common/llm.py) with OpenAI-style providers, against a fake model server."""

import asyncio
import json
import os
import unittest
from unittest import mock

import httpx
from pydantic import BaseModel

from common import llm, trace

LEGACY = {"LLM_BASE_URL": "http://localhost:8080/v1", "LLM_API_KEY": "local-key", "LLM_MODEL": "qwen-4b"}


class Report(BaseModel):
    verdict: str


def reply(content: str, finish: str = "stop", status: int = 200) -> httpx.Response:
    body = {"choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}}
    return httpx.Response(status, json=body)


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


async def _no_wait(seconds: float) -> None:
    return None


class FrontDoor(unittest.TestCase):
    def run_call(self, env: dict, server: FakeServer, stage: str | None = None, text: str = "material"):
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(llm, "_transport", httpx.MockTransport(server)), \
                mock.patch.object(llm, "RETRY_WAIT_S", 0), \
                mock.patch.object(llm.asyncio, "sleep", _no_wait):
            llm.use_stage(stage)
            try:
                return asyncio.run(llm.call_llm("You review code.", text, Report))
            finally:
                llm.use_stage(None)

    def test_todays_settings_send_todays_request(self):
        server = FakeServer(reply('Sure: {"verdict": "ok"}'))
        result = self.run_call(LEGACY, server)
        self.assertEqual(result.verdict, "ok")
        sent = server.requests[0]
        self.assertEqual(str(sent.url), "http://localhost:8080/v1/chat/completions")
        self.assertEqual(sent.headers["authorization"], "Bearer local-key")
        body = server.body()
        self.assertEqual((body["model"], body["max_tokens"]), ("qwen-4b", 2000))
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertIn(llm.JSON_RULE, body["messages"][0]["content"])
        self.assertNotIn("response_format", body)

    def test_each_stage_uses_its_own_model_and_server(self):
        env = {**LEGACY, "MODEL_REVIEW": "lmstudio:qwen3:4b", "LMSTUDIO_BASE_URL": "http://localhost:1234/v1"}
        server = FakeServer(reply('{"verdict": "ok"}'), reply('{"verdict": "ok"}'))
        self.run_call(env, server, stage="review")
        self.run_call(env, server, stage="planning")
        self.assertEqual(str(server.requests[0].url), "http://localhost:1234/v1/chat/completions")
        self.assertEqual(server.body(0)["model"], "qwen3:4b")
        self.assertNotIn("authorization", server.requests[0].headers)  # no key set for lmstudio
        self.assertEqual(str(server.requests[1].url), "http://localhost:8080/v1/chat/completions")
        self.assertEqual(server.body(1)["model"], "qwen-4b")

    def test_json_mode_is_sent_only_when_asked(self):
        server = FakeServer(reply('{"verdict": "ok"}'))
        self.run_call({**LEGACY, "LLM_JSON_MODE": "json_object"}, server)
        self.assertEqual(server.body()["response_format"], {"type": "json_object"})

    def test_a_refused_key_stops_at_once_and_names_the_key_setting(self):
        server = FakeServer(httpx.Response(401, json={"error": "nope"}))
        with self.assertRaises(llm.LLMError) as caught:
            self.run_call(LEGACY, server)
        self.assertIn("check LLM_API_KEY", str(caught.exception))
        self.assertEqual(len(server.requests), 1)

    def test_a_rejected_request_names_the_address_and_model_settings(self):
        env = {"MODEL": "groq:wrong-name", "GROQ_BASE_URL": "https://api.groq.com/openai/v1", "GROQ_API_KEY": "k"}
        server = FakeServer(httpx.Response(404, text="model wrong-name does not exist"))
        with self.assertRaises(llm.LLMError) as caught:
            self.run_call(env, server)
        self.assertIn("check GROQ_BASE_URL and the model name in MODEL", str(caught.exception))
        self.assertIn("the provider said: model wrong-name does not exist", str(caught.exception))
        self.assertEqual(len(server.requests), 1)

    def test_busy_then_fine_is_retried(self):
        server = FakeServer(httpx.Response(429), httpx.Response(503), reply('{"verdict": "ok"}'))
        with self.assertLogs("common.llm", level="WARNING"):
            self.assertEqual(self.run_call(LEGACY, server).verdict, "ok")
        self.assertEqual(len(server.requests), 3)

    def test_wrong_shape_is_retried_then_gives_up(self):
        server = FakeServer(*(reply('{"other": 1}') for _ in range(4)))
        with self.assertLogs("common.llm", level="WARNING"), self.assertRaises(llm.LLMError) as caught:
            self.run_call(LEGACY, server)
        self.assertIn("after 3 retries", str(caught.exception))
        self.assertEqual(len(server.requests), 4)

    def test_an_answer_in_an_unexpected_format_is_retried(self):
        server = FakeServer(httpx.Response(200, json={"nothing": True}), reply('{"verdict": "ok"}'))
        with self.assertLogs("common.llm", level="WARNING"):
            self.assertEqual(self.run_call(LEGACY, server).verdict, "ok")

    def test_too_large_a_prompt_is_refused_before_sending(self):
        env = {**LEGACY, "LLM_CONTEXT_TOKENS": "3000", "LLM_MAX_TOKENS": "2500"}
        server = FakeServer()
        with self.assertRaises(llm.LLMError) as caught:
            self.run_call(env, server, text="x" * 5000)
        self.assertIn("LLM_CONTEXT_TOKENS 3000 minus LLM_MAX_TOKENS 2500", str(caught.exception))
        self.assertEqual(server.requests, [])

    def test_the_limit_follows_the_stages_provider(self):
        env = {**LEGACY, "LLM_CONTEXT_TOKENS": "7000", "LLM_MAX_TOKENS": "2500", "LLM_CHARS_PER_TOKEN": "4",
               "MODEL_REVIEW": "big:m", "BIG_BASE_URL": "https://big.example/v1"}
        with mock.patch.dict(os.environ, env, clear=True):
            llm.use_stage("planning")
            self.assertEqual(llm.prompt_limit_chars(), 18_000)
            llm.use_stage("review")
            self.assertEqual(llm.prompt_limit_chars(), llm.MAX_PROMPT_CHARS)
            llm.use_stage(None)

    def test_incomplete_settings_become_a_clear_llm_error(self):
        with self.assertRaises(llm.LLMError) as caught:
            self.run_call({"MODEL": "groq:m"}, FakeServer())
        self.assertIn("GROQ_BASE_URL is empty", str(caught.exception))

    def test_each_try_is_recorded_with_its_provider(self):
        server = FakeServer(reply('{"verdict": "ok"}'))
        with trace.collect("run1") as steps:
            self.run_call(LEGACY, server)
        llm_steps = [s for s in steps if s["kind"] == "llm"]
        self.assertEqual(len(llm_steps), 1)
        self.assertEqual((llm_steps[0]["provider"], llm_steps[0]["model"]), ("openai_compatible", "qwen-4b"))
        self.assertEqual(llm_steps[0]["tokens"]["prompt_tokens"], 10)
        self.assertNotIn("local-key", json.dumps(steps))


class Answers(unittest.TestCase):
    """Finding the answer in what a model writes."""

    def ask(self, *contents: str, finish: str = "stop"):
        server = FakeServer(*(reply(c, finish) for c in contents))
        with mock.patch.dict(os.environ, LEGACY, clear=True), \
                mock.patch.object(llm, "_transport", httpx.MockTransport(server)), \
                mock.patch.object(llm.asyncio, "sleep", _no_wait):
            llm.use_stage(None)
            try:
                return asyncio.run(llm.call_llm("s", "material", Report)), server
            finally:
                llm.use_stage(None)

    def test_thinking_text_with_braces_is_ignored(self):
        result, _ = self.ask('<think>maybe {"verdict": "wrong"} or {not json}</think>\n{"verdict": "ok"}')
        self.assertEqual(result.verdict, "ok")

    def test_a_lone_closing_think_tag(self):
        result, _ = self.ask('I should answer {carefully}.</think>{"verdict": "ok"}')
        self.assertEqual(result.verdict, "ok")

    def test_the_answer_among_other_braces(self):
        result, _ = self.ask('Example: {"x": 1}. The answer: {"verdict": "ok"} (done) {see above}')
        self.assertEqual(result.verdict, "ok")

    def test_the_retry_says_what_was_wrong_but_not_the_values(self):
        with self.assertLogs("common.llm", level="WARNING"):
            result, server = self.ask('{"verdikt": "secret-value"}', '{"verdict": "ok"}')
        self.assertEqual(result.verdict, "ok")
        second = json.loads(server.requests[1].content)["messages"][1]["content"]
        self.assertIn("these fields were missing or wrong: verdict", second)
        self.assertNotIn("secret-value", second)
        first = json.loads(server.requests[0].content)["messages"][1]["content"]
        self.assertEqual(first, "material")

    def test_no_json_at_all_is_said_too(self):
        with self.assertLogs("common.llm", level="WARNING"):
            _, server = self.ask("I cannot help with that.", '{"verdict": "ok"}')
        self.assertIn("it held no JSON object", json.loads(server.requests[1].content)["messages"][1]["content"])

    def test_a_cut_off_reply_that_still_parses_is_used(self):
        result, _ = self.ask('{"verdict": "ok"}', finish="length")
        self.assertEqual(result.verdict, "ok")

    def test_progress_lines_name_the_model(self):
        lines = []
        with trace.collect("r"), trace.listen(lines.append):
            self.ask('{"verdict": "ok"}')
        self.assertTrue(lines[0].startswith("asking openai_compatible:qwen-4b for the report ("), lines[0])
        self.assertTrue(lines[1].startswith("answer from openai_compatible:qwen-4b in "))
        self.assertIn("10 tokens in, 3 out", lines[1])


if __name__ == "__main__":
    unittest.main()
