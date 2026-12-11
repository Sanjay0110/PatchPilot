"""configure.py: the questions, and the .env it writes."""

import contextlib
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import configure
from providers import registry


class Helpers(unittest.TestCase):
    def test_values_must_be_one_plain_word(self):
        self.assertEqual(configure.clean_value("  sk-abc_123  "), "sk-abc_123")
        for bad in ("", "two words", "a#b", 'q"uote', "new\nline", "$HOME"):
            with self.assertRaises(ValueError):
                configure.clean_value(bad)

    def test_localhost_becomes_the_machine_inside_docker(self):
        self.assertEqual(configure.for_docker("http://localhost:1234/v1"), "http://host.docker.internal:1234/v1")
        self.assertEqual(configure.for_docker("http://127.0.0.1/v1"), "http://host.docker.internal/v1")
        self.assertEqual(configure.for_docker("https://api.groq.com/openai/v1"), "https://api.groq.com/openai/v1")

    def test_env_text_is_updated_in_place_and_the_rest_kept(self):
        text = "# comment\nLLM_MODEL=old\n# MODEL=openai_compatible:<model>\nMODEL_REVIEW=openai:x\nGITHUB_TOKEN=keep\n"
        updated = configure.update_env_text(text, {"MODEL": "anthropic:c", "ANTHROPIC_API_KEY": "k"}, ["MODEL_REVIEW"])
        self.assertEqual(updated.splitlines(), [
            "# comment", "LLM_MODEL=old", "MODEL=anthropic:c", "# MODEL_REVIEW=openai:x", "GITHUB_TOKEN=keep",
            "", "# ---------- Added by configure.py ----------", "ANTHROPIC_API_KEY=k",
        ])

    def test_a_new_env_from_the_example_puts_each_value_on_its_own_example_line(self):
        example = (Path(configure.ROOT) / ".env.example").read_text(encoding="utf-8")
        values = {"MODEL": "anthropic:claude-sonnet-5-5", "ANTHROPIC_API_KEY": "k", "MODEL_REVIEW": "ollama:q",
                  "OLLAMA_CONTEXT_TOKENS": "16384", "A2A_SERVICE_TOKEN": "t"}
        text = configure.update_env_text(example, values, [])
        self.assertNotIn("Added by configure.py", text)  # every setting had its place in the example
        self.assertEqual(configure.read_env(text) | {}, {**configure.read_env(text), **values})
        self.assertIn("# The MODEL line (provider:model) chooses", text)  # explanations untouched
        self.assertIn("# MODEL_REVIEW=lmstudio:<model>", text)            # later examples untouched

    @unittest.skipIf(os.name == "nt", "Windows cannot restrict a file to its owner this way")
    def test_the_file_is_private(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, ".env")
            configure.write_private(path, "X=1\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class WholeRun(unittest.TestCase):
    """Answer the questions like a person would, with no network: Claude for most stages,
    Ollama for review, and an existing .env with a GitHub token to keep."""

    def test_two_providers_one_per_stage(self):
        answers = iter([
            "1",                      # Claude
            "",                       # suggested model
            "y",                      # add another provider
            "4",                      # Ollama
            "",                       # model: the first pulled one
            "",                       # context 16384
            "n",                      # no third provider
            "n",                      # not the same model for every stage
            "1",                      # default model: Claude
            "1", "1", "1", "2", "1", "1",  # scope, planning, development, review (Ollama), security, release
            "",                       # keep the GitHub token (default no to replacing)
            "y",                      # write
        ])
        secrets_typed = iter(["sk-ant-typed"])
        lists = {"https://api.anthropic.com/v1/models?limit=1000": ("ok", ["claude-sonnet-5-5"]),
                 "http://localhost:11434/v1/models": ("ok", ["qwen3:8b"])}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / ".env").write_text("GITHUB_TOKEN=keep-me\nMODEL_SECURITY=openai:old\n", encoding="utf-8")
            out = io.StringIO()
            with mock.patch.object(configure, "ROOT", root), \
                    mock.patch("builtins.input", lambda prompt="": next(answers)), \
                    mock.patch.object(configure.getpass, "getpass", lambda prompt="": next(secrets_typed)), \
                    mock.patch.object(configure, "list_models", lambda url, headers: lists[url]), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(configure.main(), 0)
            env = configure.read_env((root / ".env").read_text(encoding="utf-8"))
            backup = (root / ".env.backup").read_text(encoding="utf-8")

        self.assertEqual(env["MODEL"], "anthropic:claude-sonnet-5-5")
        self.assertEqual(env["MODEL_REVIEW"], "ollama:qwen3:8b")
        self.assertNotIn("MODEL_SECURITY", env)          # the old stage line was turned off
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-ant-typed")
        self.assertEqual(env["OLLAMA_CONTEXT_TOKENS"], "16384")
        self.assertEqual(env["GITHUB_TOKEN"], "keep-me")
        self.assertGreater(len(env["A2A_SERVICE_TOKEN"]), 30)
        self.assertIn("MODEL_SECURITY=openai:old", backup)
        self.assertNotIn("sk-ant-typed", out.getvalue())  # keys are never shown
        self.assertIn("The key works.", out.getvalue())
        # What configure.py writes is accepted by PatchPilot's own settings check.
        self.assertTrue(all(not c.problems for c in registry.check_stages(env)))

    def test_a_wrong_hugging_face_token_is_not_called_working(self):
        answers = iter(["3", ""])          # Hugging Face, suggested model
        lists = {"https://router.huggingface.co/v1/models": ("ok", ["openai/gpt-oss-120b"]),  # public list
                 "https://huggingface.co/api/whoami-v2": ("refused", [])}                    # the real check
        out = io.StringIO()
        with mock.patch("builtins.input", lambda prompt="": next(answers)), \
                mock.patch.object(configure.getpass, "getpass", lambda prompt="": "hf_wrong"), \
                mock.patch.object(configure, "list_models", lambda url, headers: lists[url]), \
                contextlib.redirect_stdout(out):
            configure.set_up_provider({}, set())
        self.assertIn("refused this key", out.getvalue())
        self.assertNotIn("The key works", out.getvalue())

    def test_saying_no_writes_nothing(self):
        answers = iter(["4", "my-model", "", "n", "n"])  # Ollama, model, context, no other, do not write
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(configure, "ROOT", Path(folder)), \
                mock.patch("builtins.input", lambda prompt="": next(answers)), \
                mock.patch.object(configure.getpass, "getpass", lambda prompt="": ""), \
                mock.patch.object(configure, "list_models", lambda url, headers: ("unreachable", [])), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(configure.main(), 1)
            self.assertFalse(Path(folder, ".env").exists())


if __name__ == "__main__":
    unittest.main()
