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
from app.services.account import AccountPool
from app.services.model_registry import ModelRegistry
from app.upstream.breaker import BreakerState

router = APIRouter(tags=["system"])

_STARTED_AT = time.time()


def _fleet_summary(fleet: Any) -> dict[str, Any]:
    """Filonun *gerçek* durumunu özetler: kaç yuva var, cevap verebilir mi?

    `/health` eskiden yalnız devre kesiciye bakıyordu; filo hiç
    yapılandırılmamışken (tek bir istek bile cevaplanamazken) `"ok"` diyordu.
    Bu, "kesinlikle cevaplamak" hedefinin izlenebilirliğini bozan bir yalan
    durumuydu: pano yeşil, sohbet `503`. Artık aynı uyarı hem `readiness`
    hem `fleet` bloğunda görünür.

    Gizli değer sızdırmaz: yuva **adları** (ör. `groq-1`) paylaşılır, anahtarlar
    paylaşılmaz. Bu uç nokta kimlik doğrulamasızdır.
    """
    if fleet is None:
        return {"enabled": False, "slots": 0, "slot_names": [], "can_answer": False}
    names = [str(getattr(provider, "name", "")) for provider in getattr(fleet, "providers", [])]
    names = [name for name in names if name]
    return {
        "enabled": bool(getattr(fleet, "enabled", False)),
        "slots": len(names),
        "slot_names": names,
        # Cevap yolu: hedef site kapalıyken yalnız filo cevap verebilir.
        "can_answer": bool(getattr(fleet, "enabled", False)) and len(names) > 0,
    }


@router.get("/health", summary="Detailed runtime health")
async def health(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    registry: ModelRegistry = Depends(get_registry),
) -> dict[str, Any]:
    """Ayrıntılı çalışma durumu (kimlik doğrulamasız, her zaman `200`).

    Durum sözlüğü:
    - `ok` — devre kesici kapalı ve dağıtım eksiksiz: istekler cevaplanır.
    - `degraded` — cevap verilebiliyor ama bir şey eksik/bozuk: ya devre
      kesici `OPEN`, ya `readiness.issues` dolu, ya da hedef site kapalıyken
      filonun cevap verecek yuvası yok (`fleet.can_answer=false`).

    Liveness için `/healthz`, readiness için `/readyz` kullanılır; bu uç nokta
    ikisinin birleşik **teşhis** görünümüdür ve HTTP kodu ile alarm üretmez.
    """
    upstream = request.app.state.upstream
    breaker_state = BreakerState(upstream.breaker.state).name
    sessions = await request.app.state.sessions.size()
    issues = _deployment_issues(settings, registry, request.app.state.accounts)
    fleet = _fleet_summary(getattr(request.app.state, "fleet", None))
    breaker_open = breaker_state == "OPEN"
    # Hedef site yolu açıkken (`TARGET_AGENT_ONLY=false`) filo boş olsa bile
    # istekler cevaplanır; bu yüzden "cevap verebilir mi" sorusu iki yolu da
    # kapsar. Hedef adresi bozuksa bu zaten `issues` içinde görünür.
    can_answer = bool(fleet["can_answer"] or not settings.target_agent_only)
    return {
        "can_answer": can_answer,
        "status": "ok" if not (breaker_open or issues or not can_answer) else "degraded",
        "version": settings.app_version,
        "uptime_seconds": round(time.time() - _STARTED_AT, 2),
        "upstream": {
            # Uç nokta kimlik doğrulamasız: sağlayıcı adresi varsayılan olarak
            # gizlenir. Teşhis için operatör HEALTH_EXPOSE_UPSTREAM=true der.
            **(
                {"base_url": settings.base_url}
                if settings.health_expose_upstream
                else {"configured": bool(settings.target_domain.strip())}
            ),
            "circuit_breaker": breaker_state,
            "http2": settings.upstream_http2,
            # Sürüm damgası kanaryası: değer gizlenir, yalnızca durum paylaşılır.
            "deployment_stamp": upstream.deployment.snapshot(settings.base_url),
        },
        "fleet": fleet,
        # `/readyz` ile aynı hesap: pano "ok" derken sohbetin 503 vermesi
        # mümkün olmasın diye eksikler burada da görünür.
        "readiness": {"ready": not issues, "issues": issues},
        "models": len(registry),
        "sessions_cached": sessions,
        "recaptcha_provider": settings.recaptcha_provider,
    }


def _deployment_issues(
    settings: Settings, registry: ModelRegistry, accounts: AccountPool
) -> list[str]:
    """Canlı upstream'e çıkmadan kontrol edilebilen dağıtım eksiklerini döndür.

    Burada cookie/token geçerliliği veya upstream erişimi denenmez. Aksi halde
    geçici bir upstream arızası Render healthcheck'i üzerinden restart döngüsü
    oluşturabilir. Dönen kodlar gizli değer içermez ve istemciye gösterilebilir.
    """
    issues: list[str] = []
    target_disabled = settings.target_agent_only
    if target_disabled:
        configured_fleet = any(
            (
                bool(
                    (settings.groq_api_key.strip() or settings.groq_api_key_2.strip())
                    and settings.groq_model.strip()
                ),
                bool(
                    (settings.nvidia_api_key.strip() or settings.nvidia_api_key_2.strip())
                    and settings.nvidia_model.strip()
                ),
                bool(
                    settings.cloudflare_model.strip()
                    and (
                        (
                            settings.cloudflare_api_key.strip()
                            and settings.cloudflare_account_id.strip()
                        )
                        or (
                            settings.cloudflare_api_key_2.strip()
                            and settings.cloudflare_account_id_2.strip()
                        )
                    )
                ),
                bool(
                    (settings.gemini_api_key.strip() or settings.gemini_api_key_2.strip())
                    and settings.gemini_model.strip()
                ),
                bool(
                    (
                        settings.openrouter_api_key.strip()
                        or settings.openrouter_api_key_2.strip()
                    )
                    and settings.openrouter_model.strip()
                ),
            )
        )
        if not settings.fleet_enabled:
            issues.append("fleet_disabled")
        if not configured_fleet:
            issues.append("fleet_provider_missing")
    else:
        target = settings.target_domain.strip().lower()
        hostname = target.split(":", 1)[0]
        if hostname in {"", "localhost", "127.0.0.1", "::1", "[::1]"} or target in {
            "example.com",
            "example-llm.com",
        }:
            issues.append("target_domain_not_configured")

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

    # `AUTOPILOT_STATE_DIR` verilmiş ama yazılamıyorsa koşular her deploy'da
    # kaybolur; sessiz veri kaybı yerine açık kod döndürülür.
    state_dir = (getattr(settings, "autopilot_state_dir", "") or "").strip()
    if state_dir:
        from pathlib import Path

        path = Path(state_dir)
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".readyz-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
        except OSError:
            issues.append("autopilot_state_dir_not_writable")

    # Hedef site kapalıyken onun CAPTCHA yapılandırması readiness'i etkilemez.
    if not target_disabled:
        provider = settings.recaptcha_provider
        if provider == "browser" and not settings.recaptcha_site_key.strip():
            issues.append("recaptcha_site_key_missing")
        elif provider == "external" and not settings.recaptcha_external_url.strip():
            issues.append("recaptcha_external_url_missing")
        # Static kipte hesapların tamamı kendi token'ını taşıyorsa global değer gerekmez.
        elif provider == "static" and not settings.recaptcha_static_token.strip() and (
            accounts.size == 0
            or any(not account.has_own_captcha_token for account in accounts.accounts)
        ):
            issues.append("recaptcha_static_token_missing")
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
    issues = _deployment_issues(settings, registry, request.app.state.accounts)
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
