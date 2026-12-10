"""Facts about the built-in providers that setup.py and the README need.

Plain data and standard Python only, so setup.py can read it before anything is installed.
Each provider's own file holds the code; this file holds what a person picks from.

Suggested models were taken from each provider's own model page on CHECKED_ON. They are only
suggestions: any model the provider offers can be used. Update them here when they age.
"""

CHECKED_ON = "2026-12-11"

PROVIDERS = {
    "anthropic": {
        "label": "Claude (Anthropic)",
        "key_setting": "ANTHROPIC_API_KEY",
        "address_setting": "ANTHROPIC_BASE_URL",
        "default_url": "https://api.anthropic.com",
        "suggested_model": "claude-sonnet-5-5",
        "other_models": "claude-opus-5-5 (strongest), claude-haiku-5-5 (fastest, cheapest)",
        "key_page": "https://platform.claude.com (Settings, API keys)",
        "models_page": "https://platform.claude.com/docs/en/about-claude/models/overview",
    },
    "openai": {
        "label": "OpenAI",
        "key_setting": "OPENAI_API_KEY",
        "address_setting": "OPENAI_BASE_URL",
        "default_url": "https://api.openai.com/v1",
        "suggested_model": "gpt-6.2-sol",
        "other_models": "gpt-6.2-astra (strongest), gpt-6-luna (cheapest)",
        "key_page": "https://platform.openai.com/api-keys",
        "models_page": "https://developers.openai.com/api/docs/models",
    },
    "huggingface": {
        "label": "Hugging Face (open models)",
        "key_setting": "HF_TOKEN",
        "address_setting": "HF_BASE_URL",
        "default_url": "https://router.huggingface.co/v1",
        # The router's model list answers without a token, so it cannot prove a token works;
        # this account endpoint refuses a missing or wrong token (HTTP 401).
        "key_check_url": "https://huggingface.co/api/whoami-v2",
        "suggested_model": "openai/gpt-oss-120b",
        "other_models": "Qwen/Qwen3.5-9B, deepseek-ai/DeepSeek-V4.1-Flash; add :fastest or :cheapest to pick the host",
        "key_page": "https://huggingface.co/settings/tokens",
        "models_page": "https://huggingface.co/inference/models",
        "note": "Free accounts have no monthly credits: Hugging Face needs PRO or bought credits. "
                "The token needs the 'Make calls to Inference Providers' permission.",
    },
    "ollama": {
        "label": "Ollama (free, on your machine)",
        "key_setting": None,
        "address_setting": "OLLAMA_BASE_URL",
        "default_url": "http://host.docker.internal:11434/v1",  # from inside Docker; localhost outside
        "suggested_model": None,  # only you know which models are pulled
        "other_models": "any model you have pulled, e.g. with `ollama pull <model>`",
        "key_page": None,
        "models_page": "https://ollama.com/library",
        "note": "Start Ollama with a context of at least 16384 tokens (OLLAMA_CONTEXT_LENGTH=16384) "
                "and set OLLAMA_CONTEXT_TOKENS to the same number.",
    },
    "openai_compatible": {
        "label": "Another OpenAI-compatible server (LM Studio, vLLM, llama.cpp, MLX, ...)",
        "key_setting": "LLM_API_KEY",
        "address_setting": "LLM_BASE_URL",
        "default_url": None,
        "suggested_model": None,
        "other_models": "the model name exactly as your server lists it at /v1/models",
        "key_page": None,
        "models_page": None,
    },
}
