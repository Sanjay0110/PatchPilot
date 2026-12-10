"""Each built-in provider in its own format, and the checks every OpenAI-style provider must pass."""

import asyncio
import unittest
from unittest import mock

import httpx
from pydantic import BaseModel

from common import llm
from providers import ollama, registry
from providers.base import Failure, ProviderError
from tests.fakes import FakeServer, Sleeps, chat_reply, claude_reply, run_call


class Report(BaseModel):
    verdict: str


OK = '{"verdict": "ok"}'

# Every provider that speaks the OpenAI way, with settings that make it ready.
OPENAI_STYLE = {
    "openai": {"MODEL": "openai:gpt-6.2-sol", "OPENAI_API_KEY": "sk-secret-1"},
    "huggingface": {"MODEL": "huggingface:openai/gpt-oss-120b:cheapest", "HF_TOKEN": "hf_secret_1"},
    "ollama": {"MODEL": "ollama:qwen3:8b"},
    "openai_compatible": {"MODEL": "openai_compatible:local", "LLM_BASE_URL": "http://localhost:8080/v1",
                          "LLM_API_KEY": "local-secret-1"},
    "your own name": {"MODEL": "groq:llama", "GROQ_BASE_URL": "https://api.groq.com/openai/v1",
                      "GROQ_API_KEY": "gsk-secret-1"},
}
KEYS = ("sk-secret-1", "hf_secret_1", "local-secret-1", "gsk-secret-1")


class SharedOpenAIStyleChecks(unittest.TestCase):
    """The same checks, run against every OpenAI-style provider (they share providers/openai_style.py)."""

    def each(self):
        for name, env in OPENAI_STYLE.items():
            with self.subTest(provider=name):
                yield name, env

    def test_a_normal_answer(self):
        for _, env in self.each():
            server = FakeServer(chat_reply(OK))
            self.assertEqual(run_call(env, server, Report).verdict, "ok")
            self.assertTrue(str(server.requests[0].url).endswith("/chat/completions"))

    def test_a_cut_off_reply_stops_at_once_and_names_the_setting(self):
        for _, env in self.each():
            server = FakeServer(chat_reply('{"verdict": "o', finish="length"))
            with self.assertRaises(llm.LLMError) as caught:
                run_call(env, server, Report)
            self.assertIn("cut off at the reply limit", str(caught.exception))
            self.assertIn("_MAX_TOKENS", str(caught.exception))
            self.assertEqual(len(server.requests), 1)

    def test_busy_waits_as_long_as_the_provider_asks_up_to_a_minute(self):
        for _, env in self.each():
            server = FakeServer(httpx.Response(429, headers={"retry-after": "7"}),
                                httpx.Response(503, headers={"retry-after": "900"}), chat_reply(OK))
            sleeps = Sleeps()
            with self.assertLogs("common.llm", level="WARNING"):
                run_call(env, server, Report, sleeps=sleeps)
            self.assertEqual(sleeps.waits, [7.0, 60])

    def test_a_refused_key_is_not_retried(self):
        for _, env in self.each():
            server = FakeServer(httpx.Response(401, json={"error": {"message": "bad key"}}))
            with self.assertRaises(llm.LLMError) as caught:
                run_call(env, server, Report)
            self.assertIn("refused the key", str(caught.exception))
            self.assertIn("bad key", str(caught.exception))
            self.assertEqual(len(server.requests), 1)

    def test_no_credit_is_not_retried_and_says_so(self):
        for name, env in self.each():
            for response in (httpx.Response(402, json={"error": "Payment required"}),
                             httpx.Response(429, json={"error": {"message": "quota", "type": "insufficient_quota"}})):
                server = FakeServer(response)
                with self.assertRaises(llm.LLMError) as caught:
                    run_call(env, server, Report)
                self.assertIn("no credit left", str(caught.exception))
                self.assertEqual(len(server.requests), 1)

    def test_the_providers_own_words_are_shown_without_the_key(self):
        for _, env in self.each():
            key = next((v for v in env.values() if v in KEYS), None)
            words = f"model not found \x1b[31m for key {key}" if key else "model not found"
            server = FakeServer(httpx.Response(404, json={"error": {"message": words}}))
            with self.assertRaises(llm.LLMError) as caught:
                run_call(env, server, Report)
            message = str(caught.exception)
            self.assertIn("the provider said: model not found", message)
            self.assertNotIn("\x1b", message)
            for k in KEYS:
                self.assertNotIn(k, message)


class OpenAI(unittest.TestCase):
    def test_request_uses_max_completion_tokens_and_the_default_address(self):
        server = FakeServer(chat_reply(OK))
        run_call(OPENAI_STYLE["openai"], server, Report)
        self.assertEqual(str(server.requests[0].url), "https://api.openai.com/v1/chat/completions")
        body = server.body()
        self.assertEqual(body["max_completion_tokens"], 16_000)
        self.assertNotIn("max_tokens", body)
        self.assertNotIn("temperature", body)
        self.assertEqual(server.requests[0].headers["authorization"], "Bearer sk-secret-1")

    def test_the_key_is_required(self):
        checks = {c.stage: c for c in registry.check_stages({"MODEL": "openai:gpt-6.2-sol"})}
        self.assertIn("OPENAI_API_KEY is empty", checks["review"].problems[0])

    def test_an_address_override_is_used(self):
        server = FakeServer(chat_reply(OK))
        run_call({**OPENAI_STYLE["openai"], "OPENAI_BASE_URL": "https://proxy.example/v1"}, server, Report)
        self.assertEqual(str(server.requests[0].url), "https://proxy.example/v1/chat/completions")


class HuggingFace(unittest.TestCase):
    def test_router_address_token_and_reply_cap(self):
        server = FakeServer(chat_reply(OK))
        run_call(OPENAI_STYLE["huggingface"], server, Report)
        self.assertEqual(str(server.requests[0].url), "https://router.huggingface.co/v1/chat/completions")
        self.assertEqual(server.requests[0].headers["authorization"], "Bearer hf_secret_1")
        self.assertEqual(server.body()["model"], "openai/gpt-oss-120b:cheapest")
        self.assertEqual(server.body()["max_tokens"], 8_000)

    def test_the_routing_suffix_is_left_out_when_looking_up_the_name(self):
        p = registry.provider_for(None, OPENAI_STYLE["huggingface"])
        self.assertEqual(p.lookup_name(), "openai/gpt-oss-120b")

    def test_a_wrong_token_is_found_although_the_model_list_is_public(self):
        p = registry.provider_for(None, OPENAI_STYLE["huggingface"])
        server = FakeServer(httpx.Response(401, json={"error": "Invalid credentials"}))
        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
                return await p.list_models(http)
        with self.assertRaises(ProviderError) as caught:
            asyncio.run(go())
        self.assertEqual(caught.exception.kind, Failure.BAD_KEY)
        self.assertEqual(str(server.requests[0].url), "https://huggingface.co/api/whoami-v2")

    def test_a_good_token_then_lists_the_models(self):
        p = registry.provider_for(None, OPENAI_STYLE["huggingface"])
        server = FakeServer(httpx.Response(200, json={"name": "me"}),
                            httpx.Response(200, json={"data": [{"id": "openai/gpt-oss-120b"}]}))
        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
                return await p.list_models(http)
        self.assertEqual(asyncio.run(go()), ["openai/gpt-oss-120b"])

    def test_no_credit_points_to_the_pricing_page(self):
        server = FakeServer(httpx.Response(402, json={"error": "You have exceeded your monthly included credits"}))
        with self.assertRaises(llm.LLMError) as caught:
            run_call(OPENAI_STYLE["huggingface"], server, Report)
        self.assertIn("Free accounts have no monthly credits", str(caught.exception))

    def test_the_token_setting_is_named_hf_token(self):
        checks = {c.stage: c for c in registry.check_stages({"MODEL": "huggingface:x/y"})}
        self.assertIn("HF_TOKEN is empty", checks["planning"].problems[0])


class Ollama(unittest.TestCase):
    def test_default_address_inside_and_outside_docker(self):
        with mock.patch("os.path.exists", return_value=False):
            self.assertEqual(ollama.default_url(), "http://localhost:11434/v1")
        with mock.patch("os.path.exists", return_value=True):
            self.assertEqual(ollama.default_url(), "http://host.docker.internal:11434/v1")

    def test_no_key_is_needed_or_sent(self):
        server = FakeServer(chat_reply(OK))
        run_call(OPENAI_STYLE["ollama"], server, Report)
        self.assertNotIn("authorization", server.requests[0].headers)

    def test_a_silently_cut_prompt_is_caught(self):
        server = FakeServer(chat_reply(OK, prompt_tokens=2_000))  # about 4,000 tokens cut to fit 2,048
        with self.assertRaises(llm.LLMError) as caught:
            run_call(OPENAI_STYLE["ollama"], server, Report, text="x" * 14_000)
        self.assertIn("Ollama cut the prompt", str(caught.exception))
        self.assertIn("OLLAMA_CONTEXT_TOKENS", str(caught.exception))
        self.assertEqual(len(server.requests), 1)

    def test_compact_text_is_not_mistaken_for_a_cut(self):
        # Few tokens read, but nowhere near a context size: text that tokenizes compactly.
        server = FakeServer(chat_reply(OK, prompt_tokens=900))
        self.assertEqual(run_call(OPENAI_STYLE["ollama"], server, Report, text="=" * 14_000).verdict, "ok")

    def test_the_configured_context_is_the_one_checked(self):
        self.assertTrue(ollama.looks_cut(read=15_900, estimated=40_000, context=16_384))
        self.assertFalse(ollama.looks_cut(read=4_000, estimated=40_000, context=16_384))
        self.assertFalse(ollama.looks_cut(read=None, estimated=40_000, context=None))

    def test_a_whole_prompt_passes(self):
        server = FakeServer(chat_reply(OK, prompt_tokens=3_500))
        self.assertEqual(run_call(OPENAI_STYLE["ollama"], server, Report, text="x" * 14_000).verdict, "ok")

    def test_a_name_without_a_tag_is_looked_up_as_latest(self):
        self.assertEqual(registry.provider_for(None, {"MODEL": "ollama:qwen3"}).lookup_name(), "qwen3:latest")
        self.assertEqual(registry.provider_for(None, {"MODEL": "ollama:qwen3:8b"}).lookup_name(), "qwen3:8b")


class Anthropic(unittest.TestCase):
    ENV = {"MODEL": "anthropic:claude-sonnet-5-5", "ANTHROPIC_API_KEY": "sk-ant-secret"}

    def test_claudes_own_request_format(self):
        server = FakeServer(claude_reply(OK))
        self.assertEqual(run_call(self.ENV, server, Report).verdict, "ok")
        request = server.requests[0]
        self.assertEqual(str(request.url), "https://api.anthropic.com/v1/messages")
        self.assertEqual(request.headers["x-api-key"], "sk-ant-secret")
        self.assertEqual(request.headers["anthropic-version"], "2023-06-01")
        self.assertNotIn("authorization", request.headers)
        body = server.body()
        self.assertEqual((body["model"], body["max_tokens"]), ("claude-sonnet-5-5", 16_000))
        self.assertIn(llm.JSON_RULE, body["system"])
        self.assertEqual(body["messages"], [{"role": "user", "content": "material"}])

    def test_tokens_are_reported_in_the_common_names(self):
        p = registry.provider_for(None, self.ENV)
        server = FakeServer(claude_reply(OK))
        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
                return await p.send(http, llm.Request(system="s", text="t"))
        answer = asyncio.run(go())
        self.assertEqual(answer.usage, {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25})

    def test_a_cut_off_reply_stops_at_once(self):
        server = FakeServer(claude_reply('{"verdict": "o', stop="max_tokens"))
        with self.assertRaises(llm.LLMError) as caught:
            run_call(self.ENV, server, Report)
        self.assertIn("raise ANTHROPIC_MAX_TOKENS", str(caught.exception))

    def test_overloaded_is_busy_and_retried(self):
        server = FakeServer(httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error",
                                                                                  "message": "Overloaded"}}),
                            claude_reply(OK))
        with self.assertLogs("common.llm", level="WARNING"):
            self.assertEqual(run_call(self.ENV, server, Report).verdict, "ok")

    def test_spending_limits_and_billing_are_no_credit(self):
        cases = [
            httpx.Response(429, json={"type": "error", "error": {
                "type": "rate_limit_error", "message": "You have reached your API usage limits",
                "details": {"error_code": "enforced_spend_limit_reached"}}}),
            httpx.Response(402, json={"type": "error", "error": {"type": "billing_error", "message": "billing"}}),
            httpx.Response(400, json={"type": "error", "error": {
                "type": "invalid_request_error", "message": "Your credit balance is too low"}}),
        ]
        for response in cases:
            server = FakeServer(response)
            with self.assertRaises(llm.LLMError) as caught:
                run_call(self.ENV, server, Report)
            self.assertIn("no credit left", str(caught.exception))
            self.assertEqual(len(server.requests), 1)

    def test_model_list_follows_pages(self):
        p = registry.provider_for(None, self.ENV)
        server = FakeServer(
            httpx.Response(200, json={"data": [{"id": "claude-opus-5-5"}], "has_more": True, "last_id": "claude-opus-5-5"}),
            httpx.Response(200, json={"data": [{"id": "claude-sonnet-5-5"}], "has_more": False}),
        )
        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
                return await p.list_models(http)
        self.assertEqual(asyncio.run(go()), ["claude-opus-5-5", "claude-sonnet-5-5"])
        self.assertEqual(server.requests[1].url.params["after_id"], "claude-opus-5-5")

    def test_a_refused_key_when_listing_models_is_reported(self):
        p = registry.provider_for(None, self.ENV)
        server = FakeServer(httpx.Response(401, json={"type": "error", "error": {"type": "authentication_error",
                                                                                  "message": "invalid x-api-key"}}))
        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
                return await p.list_models(http)
        with self.assertRaises(ProviderError) as caught:
            asyncio.run(go())
        self.assertEqual(caught.exception.kind, Failure.BAD_KEY)


if __name__ == "__main__":
    unittest.main()
