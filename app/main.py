"""FastAPI uygulama fabrikası ve yaşam döngüsü yönetimi."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from app.api.v1 import admin, ask, audio, chat, health, models
from app.core.config import Settings, get_settings, ignored_model_env
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging, get_logger
from app.core.middleware import (
    AccessLogMiddleware,
    BodyLimitMiddleware,
    RateLimitMiddleware,
    RequestIDMiddleware,
)
from app.providers import build_fleet_router
from app.providers.catalog import MODELS
from app.providers.router import FleetRouter
from app.services.alerting import build_alerter
from app.services.ask_budget import AskBudgetTracker
from app.services.completion_service import CompletionService
from app.services.model_registry import ModelEntry, ModelRegistry
from app.services.web_search import build_web_search_router
from app.telegram.bot import TelegramSettings, run_from_settings
from app.utils.tasks import TaskRegistry

logger = get_logger(__name__)

DESCRIPTION = """
OpenAI uyumlu bir REST cephesi üzerinden ücretsiz LLM sağlayıcı filosuna erişim.

* `POST /v1/chat/completions` — streaming (SSE) ve non-streaming
* `POST /v1/completions` — eski metin tamamlama biçimi
* `POST /v1/ask` — otomatik sistemler için: `wait` / `done` / `problem` satırları
* `GET  /v1/models` — yapılandırılmış modeller
* `GET  /health`, `GET /metrics` — işletim uç noktaları
"""


def _load_registry(settings: Settings) -> ModelRegistry:
    """Model dosyasını yükler; yoksa güvenli bir varsayılana düşer."""
    path = Path(settings.models_file)
    try:
        return ModelRegistry.from_file(path)
    except (FileNotFoundError, ValueError) as exc:
        logger.warning("models_file_fallback", path=str(path), error=str(exc))
        return ModelRegistry(
            [
                ModelEntry(
                    id="default-model",
                    upstream_id="default-model",
                    description="Placeholder entry; configure config/models.yaml.",
                )
            ]
        )


def _embedded_telegram_settings(settings: Settings) -> TelegramSettings | None:
    """Token varsa botu Web Service içinde çalıştır; ayrı worker gerektirmez.

    Aynı serviste WRAPPER_BASE_URL ve WRAPPER_API_KEY tekrar istenmez. Bot,
    açıkça verilmediklerinde kendi uvicorn portunu ve API_KEYS ilk değerini
    kullanır. Ayrı Dockerfile.telegram worker'ında bu fallback'ler devre dışıdır.
    """
    try:
        telegram = TelegramSettings()
    except ValueError:
        logger.error("telegram_configuration_invalid")
        return None
    if not telegram.telegram_bot_token.strip():
        return None

    updates: dict[str, str] = {}
    if "wrapper_base_url" not in telegram.model_fields_set:
        updates["wrapper_base_url"] = f"http://127.0.0.1:{settings.port}"
    if not telegram.wrapper_api_key.strip():
        api_key = next((key.strip() for key in settings.api_keys if key.strip()), "")
        if api_key:
            updates["wrapper_api_key"] = api_key
    if updates:
        telegram = telegram.model_copy(update=updates)

    if missing := telegram.missing_secrets():
        logger.error("telegram_configuration_error", missing=missing)
        return None
    return telegram


async def _run_embedded_telegram(settings: TelegramSettings) -> None:
    try:
        await run_from_settings(settings)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # httpx hata metni Telegram token'lı URL taşıyabilir; yalnız türü logla.
        logger.error("telegram_bot_stopped_unexpectedly", error_type=type(exc).__name__)


async def _refresh_fleet_gauges(fleet: FleetRouter, interval: float = 15.0) -> None:
    """Cooldown/günlük kullanım göstergelerini periyodik tazeler."""
    while True:
        try:
            fleet.refresh_gauges()
            fleet.quota.maybe_save()
        except Exception as exc:  # pragma: no cover - gözlem görevi işi durdurmamalı
            logger.warning("fleet_gauge_refresh_failed", error_type=type(exc).__name__)
        await asyncio.sleep(interval)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Kaynakları başlatır ve düzgünce kapatır."""
    settings: Settings = app.state.settings

    if ignored := ignored_model_env():
        # Yalnız adlar loglanır. Model adları koddan gelir; panelde kalan eski
        # değer artık etkisizdir ama operatör silebilsin diye görünür olmalı.
        logger.warning("model_env_ignored", names=ignored)
    registry = _load_registry(settings)
    # `STATE_DIR` verilirse günlük sağlayıcı sayaçları süreç yeniden başlasa da sürer.
    fleet = build_fleet_router(settings, state_dir=settings.state_dir)
    if fleet is not None:
        active_kinds = {p.name.rsplit("-", 1)[0] for p in fleet.providers}
        for item in MODELS:
            if item.provider in active_kinds:
                registry.add(
                    ModelEntry(
                        id=item.id,
                        upstream_id=item.model,
                        owned_by=item.provider,
                        description=(
                            f"{item.tier} model"
                            + (" + vision;" if item.vision else ";")
                            + (" code-priority;" if item.code else "")
                            + " may fail over"
                        ),
                        tier=item.tier,
                        vision=item.vision,
                        code=item.code,
                    )
                )
    web_search = build_web_search_router(settings)
    state_dir = settings.state_dir.strip()
    ask_budget_file = (Path(state_dir) / "ask_budget.json") if state_dir else None
    ask_budget = AskBudgetTracker(
        daily_limit=max(0, int(settings.ask_daily_limit)),
        max_prompt_chars=max(0, int(settings.ask_max_prompt_chars)),
        state_file=ask_budget_file,
    )
    # Tek bildirimci: probe ve `/v1/ask` aynı arıza kaydını paylaşır ki aynı
    # arıza iki kaynaktan iki ayrı mesaj üretmesin.
    alerter = build_alerter(settings)
    tasks = TaskRegistry()
    # Ses çözümleme için tek istemci: her istekte yeni bağlantı havuzu açılmasın.
    audio_http_client = httpx.AsyncClient(timeout=httpx.Timeout(60.0))

    app.state.registry = registry
    app.state.fleet = fleet
    app.state.web_search = web_search
    app.state.ask_budget = ask_budget
    app.state.audio_http_client = audio_http_client
    app.state.alerter = alerter
    app.state.tasks = tasks
    app.state.completion_service = CompletionService(
        settings=settings,
        registry=registry,
        fleet=fleet,
        web_search=web_search,
    )

    # Filo göstergeleri (cooldown, günlük kullanım) yalnız panel bakılınca
    # güncellenmesin: küçük bir görev periyodik tazeler ve günlük sayaçları
    # diske yazar. Sayaçlar ayrıca kapanışta `fleet.shutdown()` ile yazılır.
    metrics_task: asyncio.Task[None] | None = None
    if fleet is not None:
        metrics_task = asyncio.create_task(_refresh_fleet_gauges(fleet), name="fleet-gauges")

    telegram_task: asyncio.Task[None] | None = None
    if telegram_settings := _embedded_telegram_settings(settings):
        telegram_task = asyncio.create_task(
            _run_embedded_telegram(telegram_settings), name="telegram-bot"
        )

    logger.info(
        "application_started",
        version=settings.app_version,
        models=len(registry),
        providers=[p.name for p in (fleet.providers if fleet else [])],
        web_search=bool(web_search and web_search.enabled),
    )
    try:
        yield
    finally:
        if metrics_task is not None:
            metrics_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await metrics_task
        if telegram_task is not None:
            telegram_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await telegram_task
        # Süren `/v1/ask` işleri ve gönderilmekte olan bildirimler.
        await tasks.shutdown()
        with contextlib.suppress(Exception):
            await audio_http_client.aclose()
        if fleet is not None:
            with contextlib.suppress(Exception):
                await fleet.shutdown()
        with contextlib.suppress(Exception):
            await web_search.shutdown()
        logger.info("application_stopped")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Uygulamayı oluşturur (testler kendi Settings'ini geçebilir)."""
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=DESCRIPTION,
        lifespan=lifespan,
        root_path=settings.root_path,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )
    app.state.settings = settings

    # Middleware sırası: son eklenen en dışta çalışır.
    app.add_middleware(RateLimitMiddleware, settings=settings)
    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=settings.cors_allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["x-request-id", "x-response-time-ms"],
    )
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(RequestIDMiddleware)

    register_exception_handlers(app)

    app.include_router(health.router)
    app.include_router(chat.router, prefix="/v1")
    app.include_router(audio.router, prefix="/v1")
    app.include_router(ask.router, prefix="/v1")
    app.include_router(models.router, prefix="/v1")
    app.include_router(admin.router, prefix="/v1")
    # OpenAI SDK `base_url` bazen `/v1` olmadan verilir; aksi halde /chat/completions 404 olur.
    app.include_router(chat.router, include_in_schema=False)
    app.include_router(audio.router, include_in_schema=False)
    app.include_router(ask.router, include_in_schema=False)
    app.include_router(models.router, include_in_schema=False)

    return app


app = create_app()


def main() -> None:  # pragma: no cover - CLI giriş noktası
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        log_config=None,  # structlog zaten yapılandırıldı
        access_log=False,
        reload=settings.debug,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
