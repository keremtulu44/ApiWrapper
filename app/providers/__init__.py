"""Bedava LLM sağlayıcı filosu."""

from __future__ import annotations

from app.core.config import Settings
from app.providers.base import BaseProvider
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter

#: Sağlayıcı başına **sert** çıktı tavanı (resmî doküman, 2026-12-01).
#:
#: `FLEET_MAX_OUTPUT_TOKENS` ortak zarftır; ancak sağlayıcı bundan küçük bir
#: tavan uygularsa istek 400/422 ile reddedilir (NVIDIA NIM `max_tokens`
#: 1..4096, varsayılan 1024). Bu yüzden gerçek tavan ikisinin **küçüğüdür**.
#: Kaynaklar ve doğrulama tarihleri: `docs/MODELS.md`.
PROVIDER_OUTPUT_CEILING: dict[str, int] = {
    "groq": 65_536,  # gpt-oss-120b: 131.072 bağlam / 65.536 tamamlama
    "nvidia": 4_096,  # llama-3.3-70b-instruct: max_tokens 1..4096
    "cloudflare": 131_072,  # glm-4.7-flash: 131.072 bağlam
    "gemini": 65_536,  # gemini-3.8-flash / 2.5-flash: 65.536 çıktı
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


def build_fleet_router(settings: Settings) -> FleetRouter | None:
    """Ortam ayarlarından sağlayıcıların ikişer hesap yuvasını kur."""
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
    return FleetRouter(
        configured,
        effective_order,
        rpm_per_slot=settings.fleet_rpm_per_slot,
        rpm_limits=rpm_limits,
    )


def fleet_model_slots(fleet: FleetRouter | None) -> list[tuple[str, str, str]]:
    """Filo yuvalarını `(yuva_adı, gerçek_model, sahip_aile)` üçlüleri olarak döner.

    Model kayıt defteri bu listeyle **gerçek** sağlayıcı modellerini vitrine ve
    çözümlemeye ekler: istemci `model="meta/llama-3.3-70b-instruct"` diyerek tam
    olarak o modeli (ve onun hesap yuvalarını) seçebilir, `model="groq"` diyerek
    o ailenin tüm hesaplarında dengelenebilir. Aynı model iki yuvada tanımlıysa
    kayıt defteri ikisini tek girişte birleştirir.
    """
    if fleet is None:
        return []
    slots: list[tuple[str, str, str]] = []
    for provider in fleet.providers:
        model = str(getattr(provider, "model", "") or "").strip()
        name = str(getattr(provider, "name", "") or "").strip()
        if not model or not name:
            continue
        slots.append((name, model, name.rsplit("-", 1)[0]))
    return slots


__all__ = [
    "FleetRouter",
    "OpenAICompatProvider",
    "build_fleet_router",
    "fleet_model_slots",
]
