"""Seçilebilir sağlayıcı modelleri: çoğunu kullanıcı metin isteğiyle doğruladı.

`gemini-helium` ve `gemini-4-hydrogen` 2026-12-23'te sağlayıcı belgesinden eklendi;
canlı doğrulamaları deploy sonrası `/testapi` ile yapılır.

Kimlikler sağlayıcı öneki taşır; aynı modelin farklı API'lerde çakışması önlenir.
Katalog yetenek veya kota garantisi değildir. Özel amaçlı ses/güvenlik modelleri
ve yalnızca reasoning çıktısı görülen modeller genel sohbet listesine alınmaz.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class CatalogModel:
    provider: str
    model: str
    tier: str

    @property
    def id(self) -> str:
        return f"{self.provider}/{self.model}"


MODELS = (
    CatalogModel("groq", "openai/gpt-oss-120b", "strong"),
    CatalogModel("groq", "openai/gpt-oss-20b", "fast"),
    CatalogModel("groq", "qwen/qwen3.8-27b", "fast"),
    CatalogModel("nvidia", "nvidia/nemotron-3-ultra-550b-a55b", "strong"),
    CatalogModel("nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b", "fast"),
    CatalogModel("nvidia", "nvidia/nemotron-3.5-bolt-e4b", "fast"),
    CatalogModel("nvidia", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning", "strong"),
    CatalogModel("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b", "strong"),
    CatalogModel("nvidia", "poolside/laguna-xs-2.1", "fast"),
    CatalogModel("nvidia", "thinkingmachines/inkling-2-small", "fast"),
    CatalogModel("gemini", "gemini-helium", "strong"),
    CatalogModel("gemini", "gemini-4-hydrogen", "strong"),
    CatalogModel("gemini", "gemini-3.5-flash-lite", "fast"),
    CatalogModel("gemini", "gemini-3-flash-preview", "strong"),
    CatalogModel("gemini", "gemini-flash-lite-latest", "fast"),
    CatalogModel("gemini", "gemini-3.5-flash", "strong"),
    CatalogModel("gemini", "gemini-3.6-flash", "strong"),
    CatalogModel("gemini", "gemma-4-31b-it", "strong"),
    CatalogModel("cloudflare", "@cf/zai-org/glm-4.7-flash", "strong"),
    CatalogModel("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast", "strong"),
    CatalogModel("cloudflare", "@cf/meta/llama-4-scout-17b-16e-instruct", "strong"),
    CatalogModel("cloudflare", "@cf/mistralai/mistral-small-3.1-24b-instruct", "fast"),
    CatalogModel("cloudflare", "@cf/openai/gpt-oss-120b", "strong"),
    CatalogModel("cloudflare", "@cf/openai/gpt-oss-20b", "fast"),
    CatalogModel("cloudflare", "@cf/qwen/qwen2.5-coder-32b-instruct", "strong"),
    CatalogModel("cloudflare", "@cf/qwen/qwen3.8-27b", "fast"),
    CatalogModel("cloudflare", "@cf/aisingapore/gemma-sea-lion-v4-27b-it", "fast"),
    CatalogModel("cloudflare", "@cf/ibm-granite/granite-4.0-h-micro", "fast"),
)
BY_ID = {item.id: item for item in MODELS}
