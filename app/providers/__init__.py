"""Bedava LLM sağlayıcı filosu."""

from __future__ import annotations

from app.core.config import Settings
from app.providers.base import BaseProvider
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter


def build_fleet_router(settings: Settings) -> FleetRouter | None:
    """Ortam ayarlarından çekirdek-3 sağlayıcıyı kur; filo kapalıysa ``None``."""
    if not settings.fleet_enabled:
        return None

    cloudflare_url = settings.cloudflare_base_url
    if "{account_id}" in cloudflare_url:
        cloudflare_url = cloudflare_url.replace("{account_id}", settings.cloudflare_account_id)

    candidates = [
        OpenAICompatProvider(
            name="groq",
            base_url=settings.groq_base_url,
            api_key=settings.groq_api_key,
            model=settings.groq_model,
            timeout=settings.fleet_timeout_seconds,
        ),
        OpenAICompatProvider(
            name="nvidia",
            base_url=settings.nvidia_base_url,
            api_key=settings.nvidia_api_key,
            model=settings.nvidia_model,
            timeout=settings.fleet_timeout_seconds,
        ),
        OpenAICompatProvider(
            name="cloudflare",
            base_url=cloudflare_url,
            api_key=settings.cloudflare_api_key,
            model=settings.cloudflare_model,
            timeout=settings.fleet_timeout_seconds,
        ),
    ]
    configured: list[BaseProvider] = [
        provider
        for provider in candidates
        if provider.configured
        and (provider.name != "cloudflare" or bool(settings.cloudflare_account_id.strip()))
    ]
    return FleetRouter(configured, settings.provider_order)


__all__ = ["FleetRouter", "OpenAICompatProvider", "build_fleet_router"]
