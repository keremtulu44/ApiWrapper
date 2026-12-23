"""Bedava LLM sağlayıcı filosu."""

from __future__ import annotations

from pathlib import Path

import httpx

from app.core.config import Settings
from app.providers.base import BaseProvider
from app.providers.daily_quota import DailyQuotaLedger, key_fingerprint
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter

#: Sağlayıcı başına **sert** çıktı tavanı (resmî doküman, 2026-12-01; Groq 2026-12-23).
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
}


def output_cap(settings: Settings, provider: str) -> int:
    """Sağlayıcı için geçerli çıktı tavanı: ortak zarf ile sağlayıcı tavanının küçüğü."""
    shared = max(1, int(settings.fleet_max_output_tokens))
    ceiling = PROVIDER_OUTPUT_CEILING.get(provider.strip().lower())
    return shared if ceiling is None else max(1, min(shared, ceiling))


def _cloudflare_url(settings: Settings, account_id: str) -> str:
    return settings.cloudflare_base_url.replace("{account_id}", account_id.strip())


def _slot_model(primary: str, secondary: str) -> str:
    """2. yuvada ayrı model tanımlıysa onu, yoksa 1. yuvanın modelini kullan."""
    return secondary.strip() or primary.strip()


def provider_daily_cap(settings: Settings, provider: str) -> int:
    """Sağlayıcı için **yuva** başına günlük istek tavanı (0 = tavan yok).

    Neuron ile ölçülen Cloudflare ve günlük tavanı yayımlanmayan NVIDIA varsayılan
    olarak 0'dır; bu sağlayıcılar yalnız dakikalık pencere ve cooldown ile korunur.
    Kaynaklar ve doğrulama tarihi: `docs/MODELS.md` §5.
    """
    caps = {
        "groq": settings.groq_daily_per_slot,
        "nvidia": settings.nvidia_daily_per_slot,
        "cloudflare": settings.cloudflare_daily_per_slot,
        "gemini": settings.gemini_daily_per_slot,
        "openrouter": settings.openrouter_daily_per_slot,
    }
    return max(0, int(caps.get(provider.strip().lower(), 0)))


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


def build_fleet_router(
    settings: Settings,
    *,
    state_dir: str | None = None,
    with_pool: bool = True,
) -> FleetRouter | None:
    """Ortam ayarlarından sağlayıcıların ikişer hesap yuvasını kur.

    `with_pool=False` yalnız yapılandırma denetimi için (ör. `/readyz`): yuvalar
    kurulur ama bağlantı havuzu açılmaz, dolayısıyla kapatılacak kaynak yoktur.

    `state_dir` verilirse (uygulamada `STATE_DIR`) günlük kota sayaçları oradaki
    `fleet_quota.json` dosyasına yazılır; Render free uykusundan sonra da günlük
    tavan korunur. Verilmezse sayaçlar yalnız bellekte tutulur (testler, araçlar).
    """
    if not settings.fleet_enabled:
        return None

    timeout = settings.fleet_timeout_seconds
    candidates = [
        OpenAICompatProvider(
            name="groq-1",
            base_url=settings.groq_base_url,
            api_key=settings.groq_api_key,
            model=settings.groq_model,
            timeout=timeout,
            max_output_tokens=output_cap(settings, "groq"),
        ),
        OpenAICompatProvider(
            name="groq-2",
            base_url=settings.groq_base_url,
            api_key=settings.groq_api_key_2,
            model=_slot_model(settings.groq_model, settings.groq_model_2),
            timeout=timeout,
            max_output_tokens=output_cap(settings, "groq"),
        ),
        OpenAICompatProvider(
            name="nvidia-1",
            base_url=settings.nvidia_base_url,
            api_key=settings.nvidia_api_key,
            model=settings.nvidia_model,
            timeout=timeout,
            max_output_tokens=output_cap(settings, "nvidia"),
        ),
        OpenAICompatProvider(
            name="nvidia-2",
            base_url=settings.nvidia_base_url,
            api_key=settings.nvidia_api_key_2,
            model=_slot_model(settings.nvidia_model, settings.nvidia_model_2),
            timeout=timeout,
            max_output_tokens=output_cap(settings, "nvidia"),
        ),
        OpenAICompatProvider(
            name="cloudflare-1",
            base_url=_cloudflare_url(settings, settings.cloudflare_account_id),
            api_key=settings.cloudflare_api_key,
            model=settings.cloudflare_model,
            timeout=timeout,
            max_output_tokens=output_cap(settings, "cloudflare"),
        ),
        OpenAICompatProvider(
            name="cloudflare-2",
            base_url=_cloudflare_url(settings, settings.cloudflare_account_id_2),
            api_key=settings.cloudflare_api_key_2,
            model=_slot_model(settings.cloudflare_model, settings.cloudflare_model_2),
            timeout=timeout,
            max_output_tokens=output_cap(settings, "cloudflare"),
        ),
        OpenAICompatProvider(
            name="gemini-1",
            base_url=settings.gemini_base_url,
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            timeout=timeout,
            max_output_tokens=output_cap(settings, "gemini"),
        ),
        OpenAICompatProvider(
            name="gemini-2",
            base_url=settings.gemini_base_url,
            api_key=settings.gemini_api_key_2,
            model=_slot_model(settings.gemini_model, settings.gemini_model_2),
            timeout=timeout,
            max_output_tokens=output_cap(settings, "gemini"),
        ),
        OpenAICompatProvider(
            name="openrouter-1",
            base_url=settings.openrouter_base_url,
            api_key=settings.openrouter_api_key,
            model=settings.openrouter_model,
            timeout=timeout,
            max_output_tokens=output_cap(settings, "openrouter"),
        ),
        OpenAICompatProvider(
            name="openrouter-2",
            base_url=settings.openrouter_base_url,
            api_key=settings.openrouter_api_key_2,
            model=_slot_model(settings.openrouter_model, settings.openrouter_model_2),
            timeout=timeout,
            max_output_tokens=output_cap(settings, "openrouter"),
        ),
    ]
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
    effective_order = list(settings.provider_order)
    for provider in configured:
        if provider.name.startswith("openrouter-") and provider.name not in effective_order:
            effective_order.append(provider.name)
    rpm_limits = {
        **{f"groq-{slot}": settings.groq_rpm_per_slot for slot in (1, 2)},
        **{f"nvidia-{slot}": settings.nvidia_rpm_per_slot for slot in (1, 2)},
        **{
            f"cloudflare-{slot}": settings.cloudflare_rpm_per_slot
            for slot in (1, 2)
        },
        **{f"gemini-{slot}": settings.gemini_rpm_per_slot for slot in (1, 2)},
        **{f"openrouter-{slot}": settings.openrouter_rpm_per_slot for slot in (1, 2)},
    }
    # Günlük tavan **anahtar** başına uygulanır (iki yuva aynı anahtarı
    # paylaşabilir); sözlük anahtarı parmak izidir, yuva adı değil.
    daily_caps: dict[str, int] = {}
    for provider in configured:
        fingerprint = key_fingerprint(getattr(provider, "api_key", ""))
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
        shared_client=client,
        max_attempts_per_request=settings.fleet_max_attempts_per_request,
    )
    return router


__all__ = [
    "FleetRouter",
    "OpenAICompatProvider",
    "build_fleet_router",
    "build_shared_http_pool",
    "provider_daily_cap",
]
