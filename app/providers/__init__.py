"""Bedava LLM sağlayıcı filosu."""

from __future__ import annotations

from app.core.config import Settings
from app.providers.base import BaseProvider
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter


def _cloudflare_url(settings: Settings, account_id: str) -> str:
    return settings.cloudflare_base_url.replace("{account_id}", account_id.strip())


def build_fleet_router(settings: Settings) -> FleetRouter | None:
    """Ortam ayarlarından dört sağlayıcının ikişer hesap yuvasını kur."""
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
            max_output_tokens=settings.fleet_max_output_tokens,
        ),
        OpenAICompatProvider(
            name="groq-2",
            base_url=settings.groq_base_url,
            api_key=settings.groq_api_key_2,
            model=settings.groq_model,
            timeout=timeout,
            max_output_tokens=settings.fleet_max_output_tokens,
        ),
        OpenAICompatProvider(
            name="nvidia-1",
            base_url=settings.nvidia_base_url,
            api_key=settings.nvidia_api_key,
            model=settings.nvidia_model,
            timeout=timeout,
            max_output_tokens=settings.fleet_max_output_tokens,
        ),
        OpenAICompatProvider(
            name="nvidia-2",
            base_url=settings.nvidia_base_url,
            api_key=settings.nvidia_api_key_2,
            model=settings.nvidia_model,
            timeout=timeout,
            max_output_tokens=settings.fleet_max_output_tokens,
        ),
        OpenAICompatProvider(
            name="cloudflare-1",
            base_url=_cloudflare_url(settings, settings.cloudflare_account_id),
            api_key=settings.cloudflare_api_key,
            model=settings.cloudflare_model,
            timeout=timeout,
            max_output_tokens=settings.fleet_max_output_tokens,
        ),
        OpenAICompatProvider(
            name="cloudflare-2",
            base_url=_cloudflare_url(settings, settings.cloudflare_account_id_2),
            api_key=settings.cloudflare_api_key_2,
            model=settings.cloudflare_model,
            timeout=timeout,
            max_output_tokens=settings.fleet_max_output_tokens,
        ),
        OpenAICompatProvider(
            name="gemini-1",
            base_url=settings.gemini_base_url,
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            timeout=timeout,
            max_output_tokens=settings.fleet_max_output_tokens,
        ),
        OpenAICompatProvider(
            name="gemini-2",
            base_url=settings.gemini_base_url,
            api_key=settings.gemini_api_key_2,
            model=settings.gemini_model,
            timeout=timeout,
            max_output_tokens=settings.fleet_max_output_tokens,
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
    rpm_limits = {
        **{f"groq-{slot}": settings.groq_rpm_per_slot for slot in (1, 2)},
        **{f"nvidia-{slot}": settings.nvidia_rpm_per_slot for slot in (1, 2)},
        **{
            f"cloudflare-{slot}": settings.cloudflare_rpm_per_slot
            for slot in (1, 2)
        },
        **{f"gemini-{slot}": settings.gemini_rpm_per_slot for slot in (1, 2)},
    }
    return FleetRouter(
        configured,
        settings.provider_order,
        rpm_per_slot=settings.fleet_rpm_per_slot,
        rpm_limits=rpm_limits,
    )


__all__ = ["FleetRouter", "OpenAICompatProvider", "build_fleet_router"]
