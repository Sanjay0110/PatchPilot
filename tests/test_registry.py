"""Choosing a stage's provider and model from the settings (providers/registry.py).

Run all tests with:  uv run python -m unittest discover -s tests -t .
"""

import os
import unittest
from unittest import mock

from providers import registry
from providers.base import SetupError

LEGACY = {"LLM_BASE_URL": "http://localhost:8080/v1", "LLM_API_KEY": "local", "LLM_MODEL": "qwen-4b"}


def problems(env, stage=None) -> list[str]:
    with self_raises() as caught:
        registry.provider_for(stage, env)
    return caught.problems


class self_raises:
    """Collect a SetupError raised inside the block; fail if none is raised."""

    def __enter__(self):
        return self

    def __exit__(self, kind, err, tb):
        if not isinstance(err, SetupError):
            raise AssertionError(f"expected SetupError, got {err!r}")
        self.problems = err.problems
        return True


class TodaysSettings(unittest.TestCase):
    def test_llm_settings_alone_mean_openai_compatible(self):
        p = registry.provider_for("review", LEGACY)
        self.assertEqual((p.name, p.model, p.model_setting), ("openai_compatible", "qwen-4b", "LLM_MODEL"))
        self.assertEqual(p.base_url, "http://localhost:8080/v1")
        self.assertEqual(p.key_setting, "LLM_API_KEY")

    def test_size_settings_keep_their_names_and_defaults(self):
        p = registry.provider_for(None, {**LEGACY, "LLM_CONTEXT_TOKENS": "7000", "LLM_MAX_TOKENS": "2500",
                                         "LLM_CHARS_PER_TOKEN": "4"})
        self.assertEqual((p.limits.context_tokens, p.limits.max_tokens, p.limits.chars_per_token), (7000, 2500, 4.0))
        self.assertEqual(p.limits.context_setting, "LLM_CONTEXT_TOKENS")
        defaults = registry.provider_for(None, LEGACY).limits
        self.assertEqual((defaults.context_tokens, defaults.max_tokens, defaults.chars_per_token), (None, 2000, 3.5))

    def test_every_problem_is_listed_at_once(self):
        found = problems({"LLM_MODEL": "m", "LLM_MAX_TOKENS": "lots", "LLM_CHARS_PER_TOKEN": "-1"})
        text = " | ".join(found)
        for expected in ("LLM_BASE_URL is empty", "LLM_API_KEY is empty", "LLM_MAX_TOKENS must be",
                         "LLM_CHARS_PER_TOKEN must be"):
            self.assertIn(expected, text)
        self.assertEqual(len(found), 4)

    def test_context_must_leave_room_for_the_reply(self):
        found = problems({**LEGACY, "LLM_CONTEXT_TOKENS": "2000", "LLM_MAX_TOKENS": "2000"})
        self.assertIn("LLM_CONTEXT_TOKENS must be larger than LLM_MAX_TOKENS", found[0])

    def test_no_model_at_all(self):
        self.assertIn("no model chosen", problems({})[0])


class PerStageModels(unittest.TestCase):
    ENV = {
        **LEGACY,
        "MODEL": "openai_compatible:shared-model",
        "MODEL_REVIEW": "lmstudio:qwen3:4b",
        "LMSTUDIO_BASE_URL": "http://localhost:1234/v1",
    }

    def test_model_line_wins_over_llm_model(self):
        p = registry.provider_for("planning", self.ENV)
        self.assertEqual((p.name, p.model, p.model_setting), ("openai_compatible", "shared-model", "MODEL"))

    def test_a_stage_line_wins_for_that_stage_only(self):
        review = registry.provider_for("review", self.ENV)
        self.assertEqual((review.name, review.model, review.model_setting), ("lmstudio", "qwen3:4b", "MODEL_REVIEW"))
        self.assertEqual(registry.provider_for("security", self.ENV).name, "openai_compatible")

    def test_the_split_is_at_the_first_colon_and_the_name_is_lowercased(self):
        choice = registry.choose(None, {"MODEL": " OpenAI_Compatible : org/model:fastest "})
        self.assertEqual((choice.provider, choice.model), ("openai_compatible", "org/model:fastest"))

    def test_unknown_stage_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            registry.choose("testing", self.ENV)

    def test_check_stages_names_only_the_broken_stage(self):
        env = {**self.ENV, "MODEL_SECURITY": "groq:llama"}  # no GROQ_BASE_URL
        checks = {c.stage: c for c in registry.check_stages(env)}
        self.assertEqual(set(checks), set(registry.STAGES))
        self.assertEqual(checks["security"].label, "groq:llama")
        self.assertIn("GROQ_BASE_URL is empty", checks["security"].problems[0])
        self.assertIn("stage security (MODEL_SECURITY)", checks["security"].problems[0])
        self.assertEqual([s for s, c in checks.items() if c.problems], ["security"])


class YourOwnNames(unittest.TestCase):
    def test_own_name_reads_its_own_address_key_and_sizes(self):
        env = {"MODEL": "groq:llama-3", "GROQ_BASE_URL": "https://api.groq.com/openai/v1/", "GROQ_API_KEY": "k",
               "GROQ_MAX_TOKENS": "4000"}
        p = registry.provider_for(None, env)
        self.assertEqual((p.base_url, p.key, p.key_setting), ("https://api.groq.com/openai/v1", "k", "GROQ_API_KEY"))
        self.assertEqual((p.limits.max_tokens, p.limits.max_tokens_setting), (4000, "GROQ_MAX_TOKENS"))

    def test_an_unused_providers_missing_settings_do_not_matter(self):
        env = {"MODEL": "lmstudio:m", "LMSTUDIO_BASE_URL": "http://localhost:1234/v1"}  # no LLM_* at all
        self.assertTrue(all(not c.problems for c in registry.check_stages(env)))

    def test_key_is_optional_for_own_names(self):
        p = registry.provider_for(None, {"MODEL": "lmstudio:m", "LMSTUDIO_BASE_URL": "http://localhost:1234/v1"})
        self.assertEqual(p.key, "")

    def test_built_in_names_use_their_own_settings_not_name_prefixed_ones(self):
        found = problems({"MODEL": "anthropic:claude", "ANTHROPIC_BASE_URL": "https://api.anthropic.com"})
        self.assertIn("ANTHROPIC_API_KEY is empty", found[0])

    def test_provider_status_without_a_stage(self):
        provider, missing = registry.provider_status("anthropic", {})
        self.assertIsNone(provider)
        self.assertEqual(missing, ["ANTHROPIC_API_KEY is empty"])
        provider, missing = registry.provider_status("ollama", {})
        self.assertEqual((provider.name, missing), ("ollama", []))

    def test_names_that_would_clash_are_refused(self):
        for name in ("llm", "hf", "model"):
            self.assertIn("would clash", problems({"MODEL": f"{name}:m", f"{name.upper()}_BASE_URL": "https://x.example/v1"})[0])

    def test_bad_forms_are_refused(self):
        self.assertIn("must look like provider:model", problems({"MODEL": "just-a-model"})[0])
        self.assertIn("must look like provider:model", problems({"MODEL": "groq:"})[0])
        self.assertIn("lowercase letters", problems({"MODEL": "my-server:m"})[0])
        self.assertIn("one word of plain text", problems({"MODEL": "groq:two words"})[0])
        self.assertIn("one word of plain text", problems({"MODEL": "groq:bad\x00name"})[0])


class Addresses(unittest.TestCase):
    def test_plain_http_only_to_this_machine_or_trusted_hosts(self):
        env = {"MODEL": "lan:m", "LAN_BASE_URL": "http://192.168.1.50:8080/v1"}
        with mock.patch.dict(os.environ, {"TRUSTED_HTTP_HOSTS": ""}):
            self.assertIn("must be https", problems(env)[0])
        with mock.patch.dict(os.environ, {"TRUSTED_HTTP_HOSTS": "192.168.1.50"}):
            self.assertEqual(registry.provider_for(None, env).base_url, "http://192.168.1.50:8080/v1")

    def test_this_machine_seen_from_docker_is_allowed_over_plain_http(self):
        with mock.patch.dict(os.environ, {"TRUSTED_HTTP_HOSTS": ""}):
            p = registry.provider_for(None, {"MODEL": "ollama:q", "OLLAMA_BASE_URL": "http://host.docker.internal:11434/v1"})
        self.assertEqual(p.base_url, "http://host.docker.internal:11434/v1")

    def test_no_user_name_or_password_in_the_address(self):
        env = {"MODEL": "groq:m", "GROQ_BASE_URL": "https://user:secret@api.groq.com/v1"}
        found = problems(env)
        self.assertIn("without a user name or password", found[0])
        self.assertNotIn("secret", " ".join(found))


class Isolation(unittest.TestCase):
    def test_a_broken_provider_file_only_affects_its_own_stages(self):
        env = {**LEGACY, "MODEL_REVIEW": "broken:m"}
        with mock.patch.dict(registry.BUILT_IN, {"broken": "providers.does_not_exist"}), \
                self.assertLogs("providers.registry", level="ERROR"):
            checks = {c.stage: c for c in registry.check_stages(env)}
        self.assertIn("could not be loaded", checks["review"].problems[0])
        self.assertEqual(checks["planning"].problems, [])

    def test_the_key_never_appears_in_repr_or_problems(self):
        env = {"MODEL": "groq:m", "GROQ_BASE_URL": "https://api.groq.com/v1", "GROQ_API_KEY": "sk-very-secret"}
        self.assertNotIn("sk-very-secret", repr(registry.provider_for(None, env)))
        bad = {**env, "GROQ_MAX_TOKENS": "x"}
        self.assertNotIn("sk-very-secret", " ".join(problems(bad)))


if __name__ == "__main__":
    unittest.main()
