"""Bedava LLM sağlayıcı filosu.

Yuvaların tek tanımı `FLEET_SLOTS`tur: yeni bir sağlayıcı eklemek = `Settings`
içine alanlar + buraya bir satır. Dakikalık tavan, günlük tavan ve çıktı tavanı
**sağlayıcı anahtarından** türetilir; böylece üç ayrı sözlük zamanla birbirinden
kopamaz (`docs/MODELS.md` §5).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import httpx

from app.core.config import Settings, all_slot_names, unknown_slot_names
from app.core.logging import get_logger
from app.providers.base import BaseProvider
from app.providers.daily_quota import DailyQuotaLedger, slot_fingerprint
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter

_logger = get_logger(__name__)

#: Sağlayıcı başına **sert** çıktı tavanı (resmî doküman, 2026-12-01; Groq 2026-12-23;
#: yeni sağlayıcılar 2027-01-01, `docs/FREE_FLEET_ARASTIRMA_2027_01_01.md`).
#:
#: `FLEET_MAX_OUTPUT_TOKENS` ortak zarftır; ancak sağlayıcı bundan küçük bir
#: tavan uygularsa istek 400/422 ile reddedilir (NVIDIA NIM `max_tokens`
#: 1..4096, varsayılan 1024). Bu yüzden gerçek tavan ikisinin **küçüğüdür**.
#: Kaynaklar ve doğrulama tarihleri: `docs/MODELS.md`.
PROVIDER_OUTPUT_CEILING: dict[str, int] = {
    # Groq ücretsiz katmanı dakikada 8.000 token verir ve **istenen** çıktıyı da
    # sayar: 8.192 istemek tek başına HTTP 413 döndürür. Kalan pay prompt içindir.
    "groq": 4_096,
    "nvidia": 4_096,  # Muhafazakâr NIM çıktı tavanı; model/hesap limitini aşmamak için
    "cloudflare": 131_072,  # glm-4.7-flash: 131.072 bağlam
    "gemini": 65_536,  # Gemini Flash-Lite ailesi: sağlayıcı tavanı
    "openrouter": 32_768,  # OpenRouter :free modeller için güvenli tavan
    "zai": 16_384,  # GLM flash ailesi; ortak zarf zaten 8.192
    "requesty": 4_096,  # üst akış NIM modelleri: 4.096 çıktı
    "cohere": 4_096,  # Command A: 4.096 çıktı
    "kilo": 4_096,  # :free ayna modeller NIM tavanında
    "pollinations": 1_536,  # Classic uç 1.500 token yanıt verir; üstü 413
}


@dataclass(frozen=True)
class FleetSlotSpec:
    """Bir filo yuvasının yapılandırma eşlemesi (anahtar değeri içermez).

    `models` tuple'ının ilk öğesi birinci yuvanın modelidir; ikinci öğe verilirse
    ikinci yuva kendi modelini kullanır, boşsa birinci yuvaya düşer.
    """

    name: str
    provider: str
    key_field: str
    models: tuple[str, ...]
    account_field: str | None = None
    url_field: str = ""
    anonymous: bool = False
    #: `PROVIDER_ORDER` bir **izin listesidir**: listelenmeyen yuva yönlendirilmez.
    #: Bu bayrak yalnız istisnalar için sessizce ekler (openrouter, varsayılan
    #: listede tutulmayan eski bir genişleme).
    auto_attach: bool = False

    @property
    def url_attr(self) -> str:
        return self.url_field or f"{self.provider}_base_url"


#: Sıra = `provider_order` varsayılanının mantığı: ana filo önde, kartsız
#: yedekler arkada. Anahtarsız yuvalar `FLEET_ALLOW_ANONYMOUS_SLOTS` ile açılır.
FLEET_SLOTS: tuple[FleetSlotSpec, ...] = (
    FleetSlotSpec("groq-1", "groq", "groq_api_key", ("groq_model",)),
    FleetSlotSpec("groq-2", "groq", "groq_api_key_2", ("groq_model", "groq_model_2")),
    FleetSlotSpec("nvidia-1", "nvidia", "nvidia_api_key", ("nvidia_model",)),
    FleetSlotSpec(
        "nvidia-2", "nvidia", "nvidia_api_key_2", ("nvidia_model", "nvidia_model_2")
    ),
    FleetSlotSpec(
        "cloudflare-1",
        "cloudflare",
        "cloudflare_api_key",
        ("cloudflare_model",),
        account_field="cloudflare_account_id",
    ),
    FleetSlotSpec(
        "cloudflare-2",
        "cloudflare",
        "cloudflare_api_key_2",
        ("cloudflare_model", "cloudflare_model_2"),
        account_field="cloudflare_account_id_2",
    ),
    FleetSlotSpec("gemini-1", "gemini", "gemini_api_key", ("gemini_model",)),
    FleetSlotSpec(
        "gemini-2", "gemini", "gemini_api_key_2", ("gemini_model", "gemini_model_2")
    ),
    FleetSlotSpec(
        "openrouter-1", "openrouter", "openrouter_api_key", ("openrouter_model",),
        auto_attach=True,
    ),
    FleetSlotSpec(
        "openrouter-2",
        "openrouter",
        "openrouter_api_key_2",
        ("openrouter_model", "openrouter_model_2"),
        auto_attach=True,
    ),
    FleetSlotSpec("zai-1", "zai", "zai_api_key", ("zai_model",)),
    FleetSlotSpec("zai-2", "zai", "zai_api_key_2", ("zai_model", "zai_model_2")),
    FleetSlotSpec("requesty-1", "requesty", "requesty_api_key", ("requesty_model",)),
    FleetSlotSpec(
        "requesty-2",
        "requesty",
        "requesty_api_key_2",
        ("requesty_model", "requesty_model_2"),
    ),
    FleetSlotSpec("cohere-1", "cohere", "cohere_api_key", ("cohere_model",)),
    FleetSlotSpec("kilo-1", "kilo", "kilo_api_key", ("kilo_model",), anonymous=True),
    FleetSlotSpec(
        "pollinations-1",
        "pollinations",
        "pollinations_api_key",
        ("pollinations_model",),
        anonymous=True,
    ),
)

#: Yuva adı → tanım (`/v1/models` ve yönetim panelleri aynı tabloyu okur).
SLOT_BY_NAME: dict[str, FleetSlotSpec] = {spec.name: spec for spec in FLEET_SLOTS}

#: Sağlayıcı anahtarları, yuva sırasıyla tekilleştirilmiş (`zai`, `requesty`, ...).
FLEET_PROVIDER_KEYS: tuple[str, ...] = tuple(dict.fromkeys(spec.provider for spec in FLEET_SLOTS))


def output_cap(settings: Settings, provider: str) -> int:
    """Sağlayıcı için geçerli çıktı tavanı: ortak zarf ile sağlayıcı tavanının küçüğü."""
    shared = max(1, int(settings.fleet_max_output_tokens))
    ceiling = PROVIDER_OUTPUT_CEILING.get(provider.strip().lower())
    return shared if ceiling is None else max(1, min(shared, ceiling))


def _cloudflare_url(settings: Settings, account_id: str) -> str:
    return settings.cloudflare_base_url.replace("{account_id}", account_id.strip())


def _slot_model(primary: str, secondary: str = "") -> str:
    """2. yuvada ayrı model tanımlıysa onu, yoksa 1. yuvanın modelini kullan."""
    return secondary.strip() or primary.strip()


def provider_daily_cap(settings: Settings, provider: str) -> int:
    """Sağlayıcı için **yuva** başına günlük istek tavanı (0 = tavan yok).

    Neuron ile ölçülen Cloudflare ve günlük tavanı yayımlanmayan NVIDIA/Z.ai/Kilo
    varsayılan olarak 0'dır; bu sağlayıcılar yalnız dakikalık pencere ve cooldown
    ile korunur. Kaynaklar ve doğrulama tarihi: `docs/MODELS.md` §5.
    """
    value = getattr(settings, f"{provider.strip().lower()}_daily_per_slot", 0)
    return max(0, int(value or 0))


def provider_rpm_limit(settings: Settings, provider: str) -> int:
    """Yuva başına dakikalık tavan: sağlayıcı sayımı yoksa ortak değer."""
    value = getattr(settings, f"{provider.strip().lower()}_rpm_per_slot", None)
    if value is None:
        return max(1, int(settings.fleet_rpm_per_slot))
    return max(1, int(value))


def slot_is_usable(settings: Settings, spec: FleetSlotSpec) -> bool:
    """Anahtarsız yuva ya kartsız mod açıkken ya da gerçek bir anahtar varsa vardır."""
    if not spec.anonymous:
        return True
    if bool(getattr(settings, "fleet_allow_anonymous_slots", False)):
        return True
    return bool(str(getattr(settings, spec.key_field, "") or "").strip())


def build_shared_http_pool(settings: Settings) -> httpx.AsyncClient | None:
    """Tüm yuvaların paylaştığı HTTP bağlantı havuzu.

    Kazanç: TLS el sıkışması tekrarı azalır, zaman aşımı tek yerden yönetilir ve
    kapanış tek noktadan yapılır. Zaman aşımı **istek başına** verildiği için
    yuvalar farklı `timeout` ile aynı havuzu kullanabilir.
    """
    connections = max(1, int(settings.fleet_max_connections))
    keepalive = max(0, min(int(settings.fleet_max_keepalive_connections), connections))
    limits = httpx.Limits(
        max_connections=connections,
        max_keepalive_connections=keepalive,
    )
    return httpx.AsyncClient(
        limits=limits,
        timeout=httpx.Timeout(settings.fleet_timeout_seconds),
        follow_redirects=False,
    )


def slot_base_url(settings: Settings, spec: FleetSlotSpec) -> str:
    if spec.account_field is not None:
        return _cloudflare_url(settings, str(getattr(settings, spec.account_field, "")))
    return str(getattr(settings, spec.url_attr, ""))


def _slot_api_key(settings: Settings, spec: FleetSlotSpec) -> str:
    return str(getattr(settings, spec.key_field, "") or "").strip()


def build_fleet_router(
    settings: Settings,
    *,
    state_dir: str | None = None,
    with_pool: bool = True,
) -> FleetRouter | None:
    """Ortam ayarlarından sağlayıcıların hesap yuvalarını kur.

    `with_pool=False` yalnız yapılandırma denetimi için (ör. `/readyz`): yuvalar
    kurulur ama bağlantı havuzu açılmaz, dolayısıyla kapatılacak kaynak yoktur.

    `state_dir` verilirse (uygulamada `STATE_DIR`) günlük kota sayaçları oradaki
    `fleet_quota.json` dosyasına yazılır; Render free uykusundan sonra da günlük
    tavan korunur. Verilmezse sayaçlar yalnız bellekte tutulur (testler, araçlar).
    """
    if not settings.fleet_enabled:
        return None

    timeout = settings.fleet_timeout_seconds
    candidates: list[OpenAICompatProvider] = []
    for spec in FLEET_SLOTS:
        if not slot_is_usable(settings, spec):
            continue
        model = _slot_model(
            *(str(getattr(settings, field, "") or "") for field in spec.models)
        )
        candidates.append(
            OpenAICompatProvider(
                name=spec.name,
                base_url=slot_base_url(settings, spec),
                api_key=_slot_api_key(settings, spec),
                model=model,
                timeout=timeout,
                max_output_tokens=output_cap(settings, spec.provider),
                allow_anonymous=spec.anonymous,
            )
        )
    configured: list[BaseProvider] = [
        provider
        for provider in candidates
        if provider.configured
        and (
            not provider.name.startswith("cloudflare")
            or "{account_id}" not in provider.base_url
            and not provider.base_url.endswith("/accounts//ai/v1")
        )
    ]
    # `PROVIDER_ORDER` bir izin listesidir: panelde listelenmeyen yuva trafiği
    # almaz. İstisna `auto_attach` yuvalar (openrouter) — yapılandırıldıysalar
    # sessizce kuyruğun sonuna eklenir. `GET /admin/providers` aynı kuralı
    # uygular; `POST /admin/providers/test` ise **tüm** yuvaları dener.
    configured_names = {provider.name for provider in configured}
    effective_order = list(settings.provider_order)
    # Sırada hiçbir yuvaya karşılık gelmeyen adlar: imla hatası ya 2026-12 öncesi
    # çıplak sağlayıcı adı. Bunlar `FleetRouter`da sessizce eleniyordu; şimdi en
    # azından logda görünüyor (`by_name` süzgeciyle aynı sonucu üretir).
    ignored = unknown_slot_names(effective_order)
    if ignored:
        _logger.warning(
            "fleet_provider_order_ignored",
            ignored=ignored,
            valid=", ".join(all_slot_names()),
            hint="PROVIDER_ORDER yalnız yuva adı kabul eder: groq-1, zai-2, ...",
        )
    for spec in FLEET_SLOTS:
        if spec.auto_attach and spec.name in configured_names and spec.name not in effective_order:
            effective_order.append(spec.name)
    rpm_limits = {
        spec.name: provider_rpm_limit(settings, spec.provider)
        for spec in FLEET_SLOTS
        if spec.name in {provider.name for provider in configured}
    }
    # Günlük tavan **anahtar** başına uygulanır (iki yuva aynı anahtarı
    # paylaşabilir); sözlük anahtarı parmak izidir, yuva adı değil.
    daily_caps: dict[str, int] = {}
    for provider in configured:
        # Parmak izi sağlayıcı bazlı olabilir (anahtarsız yuva): tek kaynak
        # `slot_fingerprint`, router ile aynı hesabı kullanır.
        fingerprint = slot_fingerprint(provider)
        cap = provider_daily_cap(settings, provider.name.rsplit("-", 1)[0])
        if cap > 0:
            daily_caps[fingerprint] = max(cap, daily_caps.get(fingerprint, 0))
    state_path = Path(state_dir.strip()) if state_dir and state_dir.strip() else None
    ledger = DailyQuotaLedger(
        caps=daily_caps,
        state_file=(state_path / "fleet_quota.json") if state_path else None,
    )
    # Havuzu ancak en az bir yuva varsa kur ve yuvalara bağla: yuva yokken
    # (paneller, `--status`, testler) boşuna bağlantı havuzu açılmasın.
    # Yuva yoksa router yine döner (`enabled` False): çağıranlar "filo kapalı"
    # ile "ayar yok" durumunu aynı şekilde raporlar.
    client = build_shared_http_pool(settings) if (configured and with_pool) else None
    if client is not None:
        for slot in configured:
            if isinstance(slot, OpenAICompatProvider):
                slot.attach_client(client)
    router = FleetRouter(
        configured,
        effective_order,
        rpm_per_slot=settings.fleet_rpm_per_slot,
        rpm_limits=rpm_limits,
        daily_caps=daily_caps,
        quota_ledger=ledger,
        concurrency_per_slot=settings.fleet_concurrency_per_slot,
        # Yuva bazlı istisna: Z.ai bedava flash modeli ~1 eşzamanlı istek alıyor
        # (`FLEET_SLOT_CONCURRENCY`), ortak tavan onu ezmiyor.
        concurrency_limits=settings.slot_concurrency(),
        shared_client=client,
        max_attempts_per_request=settings.fleet_max_attempts_per_request,
        busy_retry_max=settings.busy_retry(),
    )
    return router


__all__ = [
    "FLEET_PROVIDER_KEYS",
    "FLEET_SLOTS",
    "PROVIDER_OUTPUT_CEILING",
    "SLOT_BY_NAME",
    "FleetRouter",
    "FleetSlotSpec",
    "OpenAICompatProvider",
    "build_fleet_router",
    "build_shared_http_pool",
    "output_cap",
    "provider_daily_cap",
    "slot_base_url",
    "provider_rpm_limit",
    "slot_is_usable",
]
