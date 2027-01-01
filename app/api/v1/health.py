"""Sağlık kontrolü ve metrik uç noktaları (kimlik doğrulama gerektirmez)."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from app.api.deps import get_registry, get_settings_dep
from app.core.config import Settings
from app.core.errors import ModelNotFoundError
from app.core.metrics import metrics
from app.core.security import verify_api_key
from app.services.model_registry import ModelRegistry

router = APIRouter(tags=["system"])

_STARTED_AT = time.time()


@router.get("/health", summary="Detailed runtime health")
async def health(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    registry: ModelRegistry = Depends(get_registry),
) -> dict[str, Any]:
    fleet = getattr(request.app.state, "fleet", None)
    providers = fleet.snapshot() if fleet is not None else []
    available = sum(1 for item in providers if item.get("available"))
    return {
        "status": "ok" if (not providers or available) else "degraded",
        "version": settings.app_version,
        "uptime_seconds": round(time.time() - _STARTED_AT, 2),
        "fleet": {
            "enabled": bool(settings.fleet_enabled),
            "configured_providers": len(providers),
            "available_providers": available,
            "cooling_providers": sum(
                1 for item in providers if not item.get("available")
            ),
        },
        "models": len(registry),
    }


def _deployment_issues(settings: Settings, registry: ModelRegistry) -> list[str]:
    """Ağa çıkmadan kontrol edilebilen dağıtım eksiklerini döndür.

    Burada sağlayıcı erişimi denenmez. Aksi halde geçici bir sağlayıcı arızası
    Render healthcheck'i üzerinden restart döngüsü oluşturabilir. Dönen kodlar
    gizli değer içermez ve istemciye gösterilebilir.
    """
    issues: list[str] = []
    # Kurulum ile aynı filtreyi uygula: aktif sıra, ikinci yuva modeli ve
    # Cloudflare account ID dahil. Ağ çağrısı yapılmaz.
    from app.providers import build_fleet_router

    # Havuz açmadan kur: her `/readyz` çağrısı bağlantı havuzu sızdırmamalı.
    fleet = build_fleet_router(settings, with_pool=False)
    configured_fleet = bool(fleet is not None and fleet.enabled)
    if not settings.fleet_enabled:
        issues.append("fleet_disabled")
    if not configured_fleet:
        issues.append("fleet_provider_missing")
        # Anahtarlar duruyor ama sıra hiç yuva bırakmıyorsa sorun `PROVIDER_ORDER`
        # (emekli çıplak adlar ya da boş değer). Bu ayrım olmadan operatör yanlış
        # yere, yani sağlayıcı anahtarlarına bakıyordu.
        from app.providers import FLEET_SLOTS, slot_is_usable

        keyed = [spec.name for spec in FLEET_SLOTS if slot_is_usable(settings, spec)]
        if keyed and not set(keyed) & set(settings.provider_order):
            issues.append("fleet_provider_order_excludes_all")

    if settings.auth_disabled:
        issues.append("authentication_disabled")
    keys = [key.strip() for key in settings.api_keys if key.strip()]
    if not keys:
        issues.append("api_keys_missing")
    elif any(key == "sk-local-dev-key" for key in keys):
        issues.append("default_development_api_key")

    try:
        default_model = registry.resolve(None)
    except ModelNotFoundError:
        issues.append("default_model_missing")
    else:
        upstream_id = default_model.upstream_id.strip()
        if not upstream_id or upstream_id == "default-model" or upstream_id.startswith(
            "REPLACE_WITH_"
        ):
            issues.append("default_upstream_model_placeholder")

    # `STATE_DIR` verilmiş ama yazılamıyorsa günlük sayaçlar her deploy'da
    # sıfırlanır; sessiz veri kaybı yerine açık kod döndürülür.
    state_dir = (settings.state_dir or "").strip()
    if state_dir:
        from pathlib import Path

        path = Path(state_dir)
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".readyz-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
        except OSError:
            issues.append("state_dir_not_writable")
    return issues


@router.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    """Liveness: yalnızca HTTP prosesi cevap verebiliyor mu?"""
    return {"status": "ok"}


@router.get("/readyz", include_in_schema=False)
async def readyz(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    registry: ModelRegistry = Depends(get_registry),
) -> JSONResponse:
    """Readiness: statik dağıtım ayarları tamam mı; canlı upstream denenmez."""
    issues = _deployment_issues(settings, registry)
    if issues:
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "issues": issues},
        )
    return JSONResponse(status_code=200, content={"status": "ok"})


@router.get("/metrics", response_class=PlainTextResponse, summary="Prometheus metrics")
async def prometheus_metrics(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
) -> PlainTextResponse:
    if not settings.metrics_enabled:
        return PlainTextResponse("# metrics disabled\n", status_code=404)
    if settings.metrics_require_auth:
        # Prometheus scrape'i anahtar gönderebilir; herkese açık Render
        # adresinde metrikleri (model adları, hacim) korumak için.
        verify_api_key(request, settings)
    return PlainTextResponse(metrics.render(), media_type="text/plain; version=0.0.4")


@router.get("/", include_in_schema=False)
async def index(settings: Settings = Depends(get_settings_dep)) -> dict[str, Any]:
    return {
        "name": settings.app_name,
        "version": settings.app_version,
        "docs": "/docs",
        "endpoints": [
            "/v1/chat/completions",
            "/v1/completions",
            "/v1/audio/transcriptions",
            "/v1/ask",
            "/v1/models",
            "/health",
            "/readyz",
            "/metrics",
        ],
    }
