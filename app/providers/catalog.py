"""Seçilebilir sağlayıcı modelleri ve **tek yetenek kaynağı**.

Sınıflandırma üç eksende tutulur — istemci ve yönlendirici aynı tabloyu okur:

* `tier`: `fast` (hız/düşük maliyet) veya `strong` (güç/derin akıl yürütme).
* `vision`: model **görsel girdi** alabiliyor mu (sağlayıcı dokümanından).
* `provider`: hangi sağlayıcının çağrı kimliği olduğu (`{provider}/{model}`).

`gemini-helium` ve `gemini-4-hydrogen` 2026-12-23'te sağlayıcı belgesinden eklendi;
canlı doğrulamaları deploy sonrası `/testapi` ile yapılır.

Kimlikler sağlayıcı öneki taşır; aynı modelin farklı API'lerde çakışması önlenir.
Katalog yetenek veya kota garantisi değildir. Özel amaçlı ses/güvenlik modelleri
ve yalnızca reasoning çıktısı görülen modeller genel sohbet listesine alınmaz.
"""

from __future__ import annotations

from dataclasses import dataclass

TIER_FAST = "fast"
TIER_STRONG = "strong"


@dataclass(frozen=True)
class CatalogModel:
    provider: str
    model: str
    tier: str
    #: Görsel girdi (ekran görüntüsü/fotoğraf) kabul eden model.
    vision: bool = False
    #: Kod/teknik görevlerde öncelik verilecek mi (`model="code"` sıralaması).
    code: bool = False

    @property
    def id(self) -> str:
        return f"{self.provider}/{self.model}"

    @property
    def capabilities(self) -> tuple[str, ...]:
        tags = [self.tier]
        if self.vision:
            tags.append("vision")
        if self.code:
            tags.append("code")
        return tuple(tags)


MODELS = (
    CatalogModel("groq", "openai/gpt-oss-120b", TIER_STRONG, code=True),
    CatalogModel("groq", "openai/gpt-oss-20b", TIER_FAST),
    CatalogModel("groq", "qwen/qwen3.8-27b", TIER_FAST, code=True),
    CatalogModel("nvidia", "nvidia/nemotron-3-ultra-550b-a55b", TIER_STRONG),
    CatalogModel("nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b", TIER_FAST),
    CatalogModel("nvidia", "nvidia/nemotron-3.5-bolt-e4b", TIER_FAST),
    CatalogModel(
        "nvidia", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning", TIER_STRONG, vision=True
    ),
    CatalogModel(
        "nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b", TIER_STRONG, vision=True, code=True
    ),
    CatalogModel("nvidia", "poolside/laguna-xs-2.1", TIER_FAST, code=True),
    CatalogModel("nvidia", "thinkingmachines/inkling-2-small", TIER_FAST),
    CatalogModel("gemini", "gemini-helium", TIER_STRONG, vision=True),
    # `gemini-4-hydrogen` katalogdan çıkarıldı (2027-01-01 `/testapi`): 60 sn içinde
    # hiç görünür metin üretmedi → `probe_timeout`. Kart durduk yere `/v1/models`da
    # "seçilebilir" gözüküyordu; `gemini-helium` aynı işi 11 sn'de yapıyor.
    CatalogModel("gemini", "gemini-3.5-flash-lite", TIER_FAST, vision=True),
    CatalogModel("gemini", "gemini-3-flash-preview", TIER_STRONG, vision=True),
    CatalogModel("gemini", "gemini-flash-lite-latest", TIER_FAST, vision=True),
    CatalogModel("gemini", "gemini-3.5-flash", TIER_STRONG, vision=True),
    CatalogModel("gemini", "gemini-3.6-flash", TIER_STRONG, vision=True),
    CatalogModel("gemini", "gemma-4-31b-it", TIER_STRONG, vision=True),
    CatalogModel("cloudflare", "@cf/zai-org/glm-4.7-flash", TIER_STRONG),
    CatalogModel("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast", TIER_STRONG),
    CatalogModel("cloudflare", "@cf/meta/llama-4-scout-17b-16e-instruct", TIER_STRONG),
    CatalogModel("cloudflare", "@cf/mistralai/mistral-small-3.1-24b-instruct", TIER_FAST),
    CatalogModel("cloudflare", "@cf/openai/gpt-oss-120b", TIER_STRONG, code=True),
    CatalogModel("cloudflare", "@cf/openai/gpt-oss-20b", TIER_FAST),
    CatalogModel("cloudflare", "@cf/qwen/qwen2.5-coder-32b-instruct", TIER_STRONG, code=True),
    CatalogModel("cloudflare", "@cf/qwen/qwen3.8-27b", TIER_FAST, code=True),
    CatalogModel("cloudflare", "@cf/aisingapore/gemma-sea-lion-v4-27b-it", TIER_FAST),
    CatalogModel("cloudflare", "@cf/ibm-granite/granite-4.0-h-micro", TIER_FAST),
    # ---- 2027-01 genişlemesi: kartsız/ücretsiz katmanlar (`/testapi` 2027-01-01) ----
    # Doğrulandı: requesty-1, cohere-1, kilo-1, cloudflare-2, groq-2, nvidia-2,
    # gemini-2, exa. Z.ai `glm-4.7-flash` ilk istekte 429/1305 (uç yükü) verdi;
    # kart duruyor ama slot varsayılanı `glm-4.5-flash` (bkz. config.py).
    CatalogModel("zai", "glm-4.7-flash", TIER_FAST, code=True),
    CatalogModel("zai", "glm-4.5-flash", TIER_FAST),
    CatalogModel("zai", "glm-4.6v-flash", TIER_STRONG, vision=True),
    CatalogModel("requesty", "google/gemma-4-31b-it", TIER_STRONG, vision=True),
    CatalogModel("requesty", "nvidia/nemotron-3.5-lightning-30b-a3b", TIER_FAST, code=True),
    CatalogModel("requesty", "nvidia/nemotron-3-ultra-550b-a55b", TIER_STRONG),
    CatalogModel(
        "requesty", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning", TIER_STRONG, vision=True
    ),
    CatalogModel("cohere", "command-a-03-2025", TIER_STRONG),
    CatalogModel("cohere", "command-r7b-12-2024", TIER_FAST),
    CatalogModel("cohere", "command-a-vision-07-2025", TIER_STRONG, vision=True),
    CatalogModel("kilo", "nvidia/nemotron-3.5-super-vl:free", TIER_STRONG, vision=True),
    CatalogModel("kilo", "nvidia/nemotron-3-ultra-550b-a55b:free", TIER_STRONG),
    CatalogModel("kilo", "kilo-auto/free", TIER_FAST),
    CatalogModel("pollinations", "openai", TIER_FAST),
)
BY_ID = {item.id: item for item in MODELS}

#: **Canlı doğrulanmış** görsel yuvalar. Katalogda `vision=True` olmak yetenek
#: iddiasıdır; görsel trafiği yalnız burada adı geçen yuvalara gönderilir. Yeni
#: satır, `/testapi` fotoğraf denemesi başarılı olduktan sonra eklenir.
#: Görüntü girdisiyle güvenle denenabilecek yuvalar.
#:
#: Buradaki liste katalog `vision=True` kartlarından **dardır**: bir yuvanın
#: katalogda görsel modeli olması, o yuvanın görüntü isteğini gerçekten
#: karşıladığını kanıtlamaz (`/testapi` ve `verify_fleet.py` yalnız metin ister).
#: Yeni yuva eklemek için ölçüt: `python scripts/verify_fleet.py --vision` çıktısında
#: o yuvanın gerçekten görüntüden metin ürettiği görülmeli.
#: Adaylar (katalogda görsel, henüz canlı kanıtlanmadı): `nvidia-1`, `zai-2`,
#: `requesty-1`, `kilo-1`.
VISION_SLOTS: frozenset[str] = frozenset(
    {"gemini-1", "gemini-2", "openrouter-1", "openrouter-2"}
)


def models_for(provider: str) -> tuple[CatalogModel, ...]:
    """Bir sağlayıcının katalog modelleri (katalog sırasıyla)."""
    key = provider.strip().lower()
    return tuple(item for item in MODELS if item.provider == key)


def providers_with_vision() -> frozenset[str]:
    """Kataloğunda en az bir görsel model bulunan sağlayıcı anahtarları."""
    return frozenset(item.provider for item in MODELS if item.vision)


def tier_counts() -> dict[str, int]:
    """Panel/rapor için sınıf dağılımı (`fast`/`strong`)."""
    counts = {TIER_FAST: 0, TIER_STRONG: 0}
    for item in MODELS:
        counts[item.tier] = counts.get(item.tier, 0) + 1
    return counts


__all__ = [
    "BY_ID",
    "MODELS",
    "TIER_FAST",
    "TIER_STRONG",
    "VISION_SLOTS",
    "CatalogModel",
    "models_for",
    "providers_with_vision",
    "tier_counts",
]
