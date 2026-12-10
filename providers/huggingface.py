"""huggingface: open models (Qwen, DeepSeek, Llama, gpt-oss, ...) through Hugging Face's
router, which speaks the OpenAI way and sends each request to one of many hosts.

  MODEL=huggingface:<org/model>   e.g. huggingface:openai/gpt-oss-120b
                                  add :fastest, :cheapest or a host name to choose the host,
                                  e.g. huggingface:openai/gpt-oss-120b:cheapest
  HF_TOKEN                        required; a token with "Make calls to Inference Providers"
  HF_BASE_URL                     optional; default https://router.huggingface.co/v1
  HF_MAX_TOKENS                   optional; the longest reply, default 8000
  HF_CONTEXT_TOKENS, HF_CHARS_PER_TOKEN, HF_JSON_MODE   optional

Free Hugging Face accounts have no monthly credits; PRO accounts get some. Without credits
every call is refused, and PatchPilot says so instead of retrying.
"""

from collections.abc import Mapping

import httpx

from providers import catalog, openai_style
from providers.base import Failure, ProviderError

INFO = catalog.PROVIDERS["huggingface"]


class HuggingFaceProvider(openai_style.OpenAIStyleProvider):
    async def list_models(self, http: httpx.AsyncClient) -> list[str] | None:
        """The router's model list is public, so a wrong token would pass it: with the default
        address, the token is first checked at Hugging Face's account endpoint."""
        if self.base_url == INFO["default_url"]:
            try:
                response = await http.get(INFO["key_check_url"], headers=self._headers())
            except httpx.TransportError as err:
                raise ProviderError(Failure.UNAVAILABLE, f"network problem ({type(err).__name__})") from None
            if response.status_code in (401, 403):
                raise ProviderError(Failure.BAD_KEY, f"huggingface refused the key (HTTP {response.status_code}); "
                                    f"check {self.key_setting}")
        return await super().list_models(http)

    def lookup_name(self) -> str:
        # "org/model:fastest" or "org/model:novita" is listed as "org/model".
        return self.model.split(":", 1)[0]


def build(model: str, model_setting: str, env: Mapping[str, str]) -> openai_style.OpenAIStyleProvider:
    return openai_style.build(
        env,
        name="huggingface",
        model=model,
        model_setting=model_setting,
        prefix="HF",
        key_required=True,
        key_setting="HF_TOKEN",
        default_url=INFO["default_url"],
        default_max=8_000,
        cls=HuggingFaceProvider,
        no_credit_hint="Free accounts have no monthly credits: buy credits or use PRO "
                       "(https://huggingface.co/docs/inference-providers/pricing).",
    )
