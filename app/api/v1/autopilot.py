"""İzole `/v1/autopilot` HTTP uçları (yalnız `API_KEYS` ile erişilebilir).

Mevcut `/v1/chat/completions`, `/v1/ask` ve `/v1/admin/*` akışlarına hiçbir
etkisi yoktur; yalnızca çağrıldığında `AutopilotManager` üzerinden Agent ↔ Max
proje döngüsünü başlatır ve durumunu raporlar. Ham cURL, çerez veya token
değerleri ne yanıtlara ne de loglara yazılır.
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from app.autopilot.agent_client import AgentSessionClient
from app.autopilot.curl_parse import (
    extract_max_slot_identities,
    inspect_agent_cookie_health,
    parse_agent_curl,
)
from app.autopilot.manager import AutopilotManager
from app.autopilot.orchestrator import (
    DEFAULT_AUTOPILOT_MAX_TURNS,
    MAX_AUTOPILOT_TURNS_HARD_CAP,
    MAX_CONFIGURED_AUTOPILOT_TURNS,
    TURN_GAP_MAX_SECONDS,
    TURN_GAP_MIN_SECONDS,
    SameAccountError,
)
from app.autopilot.upstream_slots import UpstreamSlotRuntimeManager
from app.core.config import MAX_ACCOUNT_SLOTS
from app.core.errors import InvalidRequestError, ModelNotFoundError
from app.core.logging import get_logger
from app.core.security import api_key_dependency
from app.upstream.client import error_excerpt
from app.upstream.exceptions import (
    RecaptchaRejected,
    UpstreamAuthRejected,
    UpstreamHTTPError,
    UpstreamNetworkError,
    UpstreamQuotaExceeded,
    UpstreamRefreshRequired,
    UpstreamTimeout,
)

router = APIRouter(tags=["autopilot"], dependencies=[Depends(api_key_dependency)])

logger = get_logger(__name__)


def _same_account_guard_disabled(settings: object | None) -> bool:
    """Deney anahtarı (`ALLOW_SAME_ACCOUNT_AGENT_MAX`) açık mı?"""
    return bool(getattr(settings, "allow_same_account_agent_max", False))

_SYNTHETIC_TEST_TLDS: tuple[str, ...] = (
    ".example",
    ".example.com",
    ".example.org",
    ".example.net",
    ".test",
    ".invalid",
    ".localhost",
)


def _is_synthetic_test_domain(host: str) -> bool:
    lowered = (host or "").strip().lower().split(":", 1)[0]
    if lowered in {"localhost", "127.0.0.1", "::1", "target.example"}:
        return True
    return lowered.endswith(_SYNTHETIC_TEST_TLDS)


def _get_manager(request: Request) -> AutopilotManager:
    manager: AutopilotManager | None = getattr(request.app.state, "autopilot_manager", None)
    if manager is None:
        # Kalıcılık klasörü `Settings`'ten gelir (`AUTOPILOT_STATE_DIR`); boşsa
        # koşular yalnız bellekte tutulur (eski davranış korunur).
        settings = getattr(request.app.state, "settings", None)
        state_dir = getattr(settings, "autopilot_state_dir", "") or None
        manager = AutopilotManager(state_dir=state_dir)
        request.app.state.autopilot_manager = manager
    return manager


def _get_slot_manager(request: Request) -> UpstreamSlotRuntimeManager:
    settings = getattr(request.app.state, "settings", None)
    if settings is not None and settings.target_agent_only:
        raise InvalidRequestError(
            "Hedef-site hesap yuvaları kaldırıldı; ücretsiz provider filosunu kullanın."
        )
    slot_mgr: UpstreamSlotRuntimeManager | None = getattr(
        request.app.state, "slot_manager", None
    )
    if slot_mgr is None:
        raise InvalidRequestError("Upstream slot yöneticisi hazır değil.")
    return slot_mgr


class InspectAgentCurlRequest(BaseModel):
    agent_curl: str = Field(..., min_length=10)
    chat_id: str | None = None
    verify_live: bool = False


class UpdateUpstreamSlotRequest(BaseModel):
    upstream_curl: str = Field(..., min_length=20)


class ClearAutopilotRunsRequest(BaseModel):
    include_active: bool = True
    run_id: str | None = None


class StopAllAutopilotRunsRequest(BaseModel):
    force: bool = True


class ExtendAutopilotRequest(BaseModel):
    """Bitmemiş bir koşuya eklenecek tur sayısı (koşu kapanmadan sürer)."""

    extra_turns: int = Field(default=4, ge=1, le=24)


class ResumeAutopilotRequest(BaseModel):
    agent_curl: str = Field(..., min_length=20)
    respect_night_window: bool | None = None
    #: Üst sınır bütçeye göre hesaplanır (24 saat → 240, 168 saat → 576);
    #: burada yalnız kaçak döngü freninin sert üst sınırı uygulanır.
    max_turns: int | None = Field(
        default=None, ge=1, le=MAX_AUTOPILOT_TURNS_HARD_CAP
    )
    agent_turn_timeout: float | None = Field(default=None, ge=0.0)


class StartAutopilotRequest(BaseModel):
    project_idea: str = Field(..., min_length=5, max_length=20000)
    agent_curl: str = Field(..., min_length=20)
    chat_id: str | None = None
    max_turns: int = Field(
        default=DEFAULT_AUTOPILOT_MAX_TURNS,
        ge=1,
        le=MAX_CONFIGURED_AUTOPILOT_TURNS,
    )
    auto_turns: bool = True
    duration_hours: float = Field(default=24.0, ge=1.0, le=168.0)
    scheduled_start_at: datetime | None = None
    evolution_mode: Literal["coherent", "conservative"] = "coherent"
    #: Gece penceresi artık **opt-in**: varsayılan "hemen ilerle". 22:00-07:00
    #: arasında beklemek sürekliliğin en büyük düşmanıydı (gündüz başlatılan iş
    #: akşama kadar hiç ilerlemiyordu).
    respect_night_window: bool = False
    night_start_hour: int = Field(default=22, ge=0, le=23)
    night_end_hour: int = Field(default=7, ge=0, le=23)
    #: Tur aralığı artık küçük: nazik aralık tele giden yolda (REQUEST_GAP_*)
    #: uygulanıyor, ikisi birlikte tur başına ~45 sn saf bekleme üretiyordu.
    gap_min_seconds: float = Field(default=TURN_GAP_MIN_SECONDS, ge=0.0, le=120.0)
    gap_max_seconds: float = Field(default=TURN_GAP_MAX_SECONDS, ge=0.0, le=180.0)
    agent_turn_timeout: float | None = Field(default=None, ge=0.0)
    # NOT: Karar motoru seçimi artık istemci yüzeyinde **yok**. Max olayı
    # kaldırıldı; koşu her zaman yerel motorla açılır. Eski modlar yalnız sunucu
    # tarafında `AUTOPILOT_DECISION_MODE` ile (deney amaçlı) seçilebilir.


@router.post("/autopilot/inspect-curl")
async def inspect_agent_curl_endpoint(
    body: InspectAgentCurlRequest,
    request: Request,
) -> dict[str, Any]:
    """Agent Mode cURL'ünü ve istenirse canlı oturum sağlığını doğrular (secret sızdırmaz)."""
    try:
        cfg = parse_agent_curl(body.agent_curl, chat_id_override=body.chat_id)
    except ValueError as exc:
        raise InvalidRequestError(str(exc), param="agent_curl") from exc

    agent_sub = cfg.account_identity()
    cookie_health = inspect_agent_cookie_health(cfg.cookie, cfg.access_token)
    settings = getattr(request.app.state, "settings", None)
    slot_subs = (
        extract_max_slot_identities(settings) if settings is not None else {}
    )
    conflict_slots = (
        sorted(slot for slot, sub in slot_subs.items() if sub == agent_sub)
        if agent_sub
        else []
    )
    same_conflict = bool(conflict_slots)
    # Deney anahtarı açıksa çakışma ENGEL değil UYARI'dır: `conflict_slots`
    # gerçeği söylemeye devam eder, `same_account_conflict` yalnız etkin engeli
    # bildirir (bot buna bakıp reddeder).
    guard_disabled = _same_account_guard_disabled(settings)
    if same_conflict and guard_disabled:
        logger.warning(
            "autopilot_inspect_same_account_guard_disabled",
            conflict_slots=conflict_slots,
        )
    effective_conflict = same_conflict and not guard_disabled
    inspect_warnings = list(cfg.warnings)
    if same_conflict and guard_disabled:
        inspect_warnings.append(
            "Aynı-hesap koruması kapalı (ALLOW_SAME_ACCOUNT_AGENT_MAX=true): "
            f"bu Agent cURL'ü Max yuvasıyla ({', '.join(str(s) for s in conflict_slots)}) "
            "aynı Google hesabına ait; iki oturum birbirini düşürebilir."
        )

    result: dict[str, Any] = {
        "valid": True,
        "target_domain": cfg.target_domain,
        "chat_id": cfg.chat_id,
        "trigger_address": cfg.effective_trigger_address,
        "source_endpoint_kind": cfg.source_endpoint_kind,
        "has_cookie": bool(cfg.cookie),
        "has_recaptcha_token": bool(cfg.recaptcha_token),
        "has_cx": bool(cfg.cx),
        "has_last_user_message_id": bool(cfg.last_user_message_id),
        "has_account_identity": bool(agent_sub),
        "same_account_conflict": effective_conflict,
        "conflict_slots": conflict_slots,
        "same_account_guard_disabled": guard_disabled,
        "cookie_diagnostics": cookie_health,
        "live_checked": False,
        "live_ok": None,
        "warnings": inspect_warnings,
    }

    if (
        body.verify_live
        and not effective_conflict
        and not _is_synthetic_test_domain(cfg.target_domain)
    ):
        try:
            async with AgentSessionClient(
                cfg,
                connect_timeout=10.0,
                read_timeout=15.0,
            ) as probe_client:
                before_names = {
                    (c.domain, c.name): c.value for c in probe_client.client.cookies.jar
                }
                state = await probe_client.fetch_state(recover_run=False)
                after_names = {
                    (c.domain, c.name): c.value for c in probe_client.client.cookies.jar
                }
                rotated = bool(after_names and after_names != before_names)
                result.update(
                    {
                        "live_checked": True,
                        "live_ok": True,
                        "live_message_count": len(state.messages),
                        "live_has_pending_turn": state.has_pending_turn,
                        "cookie_rotated_on_probe": rotated,
                    }
                )
        except (
            UpstreamAuthRejected,
            RecaptchaRejected,
            UpstreamQuotaExceeded,
            UpstreamRefreshRequired,
            UpstreamHTTPError,
        ) as exc:
            err_name = (
                "UpstreamAuthRejected"
                if exc.status_code == 401 and type(exc) is UpstreamHTTPError
                else type(exc).__name__
            )
            result.update(
                {
                    "live_checked": True,
                    "live_ok": False,
                    "live_status_code": exc.status_code,
                    "live_error_type": err_name,
                    "live_error_detail": error_excerpt(str(exc), limit=220),
                }
            )
        except (UpstreamTimeout, UpstreamNetworkError) as exc:
            result.update(
                {
                    "live_checked": True,
                    "live_ok": None,
                    "live_error_type": type(exc).__name__,
                    "live_error_detail": error_excerpt(str(exc), limit=180),
                }
            )

    return result


#: Canlı yoklamada Agent sohbetine gönderilen ileti. Kısa ve tek kelimelik
#: cevap ister: kota maliyeti en düşükte tutulur, sohbet geçmişine tek satır eklenir.
AGENT_PROBE_TEXT = "Bana sadece 'tamam' yaz. Başka hiçbir şey yazma, açıklama ekleme."

#: Yoklama yanıtından döndürülen alıntı uzunluğu (yanıtın tamamı değil).
AGENT_PROBE_EXCERPT_CHARS = 300


class AgentProbeRequest(BaseModel):
    """Agent sohbetine gerçek bir ileti gönderip cevabın geldiğini doğrular."""

    agent_curl: str = Field(..., min_length=10)
    chat_id: str | None = None
    #: Cevap için en çok beklenecek süre (sn). Aşılırsa ileti gönderilmiş sayılır
    #: ama sonuç `timeout` döner (kota yine harcanmış olabilir).
    timeout_seconds: float = Field(default=180.0, ge=30.0, le=300.0)


@router.post("/autopilot/agent-probe")
async def probe_agent_chat(
    body: AgentProbeRequest, request: Request
) -> dict[str, Any]:
    """Agent sohbetine yoklama iletisi gönderir, cevabın geldiğini kanıtlar.

    `inspect-curl` yalnız oturumu *okuyarak* yoklar; bu uç gerçekten *yazıp*
    cevabı bekler. Sohbet meşgulse (süren tur varsa) kuyruğa girmez, `busy`
    döner; aynı-hesap çakışması varsa `conflict` döner. İleti gönderildiği
    için sohbet geçmişine bir satır eklenir ve kota harcanır.
    """
    try:
        cfg = parse_agent_curl(body.agent_curl, chat_id_override=body.chat_id)
    except ValueError as exc:
        raise InvalidRequestError(str(exc), param="agent_curl") from exc

    if _is_synthetic_test_domain(cfg.target_domain):
        raise InvalidRequestError(
            "Synthetic test domains cannot be probed live.", param="agent_curl"
        )

    settings = getattr(request.app.state, "settings", None)
    slot_subs = extract_max_slot_identities(settings) if settings is not None else {}
    agent_sub = cfg.account_identity()
    conflict_slots = (
        sorted(slot for slot, sub in slot_subs.items() if sub == agent_sub)
        if agent_sub
        else []
    )
    if conflict_slots and not _same_account_guard_disabled(settings):
        return {
            "ok": False,
            "reason": "conflict",
            "conflict_slots": conflict_slots,
            "chat_id": cfg.chat_id,
            "detail": (
                "Agent cURL'ü bir Max yuvasıyla aynı hesaba ait; "
                "oturumları düşürmemek için yoklama gönderilmedi."
            ),
        }
    if conflict_slots:
        logger.warning(
            "autopilot_probe_same_account_guard_disabled",
            conflict_slots=conflict_slots,
            chat_id=cfg.chat_id,
        )

    started = time.monotonic()
    try:
        async with AgentSessionClient(
            cfg, connect_timeout=10.0, read_timeout=15.0
        ) as probe_client:
            pre_state = await probe_client.fetch_state(recover_run=False)
            if pre_state.has_pending_turn:
                return {
                    "ok": False,
                    "reason": "busy",
                    "chat_id": cfg.chat_id,
                    "detail": (
                        "Sohbette süren bir tur var; yoklama kuyruğa girmedi. "
                        "Tur bitince tekrar deneyin."
                    ),
                }
            reply = await asyncio.wait_for(
                probe_client.send_and_wait(AGENT_PROBE_TEXT),
                timeout=float(body.timeout_seconds),
            )
    except (asyncio.TimeoutError, TimeoutError):
        return {
            "ok": False,
            "reason": "timeout",
            "chat_id": cfg.chat_id,
            "elapsed_seconds": round(time.monotonic() - started, 1),
            "detail": (
                f"Cevap {body.timeout_seconds:.0f} sn içinde gelmedi. İleti "
                "gönderilmiş olabilir; sohbeti tarayıcıdan kontrol edin."
            ),
        }
    except (
        UpstreamAuthRejected,
        RecaptchaRejected,
        UpstreamQuotaExceeded,
        UpstreamRefreshRequired,
        UpstreamHTTPError,
    ) as exc:
        return {
            "ok": False,
            "reason": "rejected",
            "chat_id": cfg.chat_id,
            "status_code": exc.status_code,
            "error_type": type(exc).__name__,
            "detail": error_excerpt(str(exc), limit=220),
        }
    except (UpstreamTimeout, UpstreamNetworkError) as exc:
        return {
            "ok": False,
            "reason": "network",
            "chat_id": cfg.chat_id,
            "error_type": type(exc).__name__,
            "detail": error_excerpt(str(exc), limit=180),
        }

    text = (reply.text or "").strip()
    return {
        "ok": True,
        "reason": "answered",
        "chat_id": cfg.chat_id,
        "reply_excerpt": text[:AGENT_PROBE_EXCERPT_CHARS],
        "reply_chars": len(text),
        "elapsed_seconds": round(time.monotonic() - started, 1),
    }


def _autopilot_tuning(settings: Any) -> dict[str, float]:
    """Ortamdan gelen otopilot gürültü/sabır ayarlarını manager'a taşır.

    `Settings` yoksa (test/CLI) boş sözlük döner ve orchestrator kendi
    varsayılanlarını kullanır.
    """
    if settings is None:
        return {}
    out: dict[str, float] = {}
    for key in (
        "autopilot_telegram_update_gap_seconds",
        "autopilot_telegram_milestone_gap_seconds",
        "autopilot_max_bridge_patience_seconds",
        "autopilot_agent_patience_seconds",
    ):
        value = getattr(settings, key, None)
        if value is not None:
            out[key.removeprefix("autopilot_")] = float(value)
    return out


def _decision_mode(settings: Any) -> Literal["local", "in_process", "external_http"]:
    """Koşunun karar motorunu çözer (varsayılan: `local`).

    Max olayı kaldırıldığı için istemci hiçbir şey göndermezse bile koşu
    **yerel motorla** yürür: dış LLM/köprü çağrısı yapılmaz, 429/boş yanıt
    gibi basit sorunlar koşuyu durduramaz.
    """
    value = str(getattr(settings, "autopilot_decision_mode", "local") or "local")
    if value in ("local", "in_process", "external_http"):
        return cast(Literal["local", "in_process", "external_http"], value)
    return "local"


class NotificationProfileRequest(BaseModel):
    """Otopilot Telegram bildirim profili (`/sessiz`, `/sesli`, `/bildirim`)."""

    mode: Literal["full", "quiet", "off"] = "quiet"
    #: Profilin kaç dakika süreceği; boş/0 = süresiz.
    minutes: float | None = Field(default=None, ge=0.0, le=24 * 60.0)


def _alerter(request: Request) -> Any:
    return getattr(request.app.state, "alerter", None)


@router.get("/autopilot/notifications")
async def get_notification_profile(request: Request) -> dict[str, Any]:
    """Otopilot bildirim profilini döndürür (Telegram `/bildirim`)."""
    alerter = _alerter(request)
    if alerter is None or not getattr(alerter, "enabled", False):
        return {"available": False, "mode": "full", "muted_labels": []}
    status = alerter.notification_status()
    return {"available": True, **status}


@router.post("/autopilot/notifications")
async def set_notification_profile(
    body: NotificationProfileRequest,
    request: Request,
) -> dict[str, Any]:
    """Otopilot bildirimlerini susturur/açar; böylece Telegram "premium" bir
    bildirim profiline kavuşur.

    Profiller:

    * ``full`` — her şey gelir (varsayılan).
    * ``quiet`` — yalnız **ilerleme** satırları susar; plan, kabul,
      duraklatma, hata ve teslim raporu gelmeye devam eder.
    * ``off`` — otopilotla ilgili hiçbir Telegram mesajı gelmez.

    ``minutes`` verilirse süre sonunda profil kendiliğinden ``full`` olur.
    """
    alerter = _alerter(request)
    if alerter is None or not getattr(alerter, "enabled", False):
        raise InvalidRequestError(
            "Telegram bildirimleri bu kurulumda kapalı (TELEGRAM_ALERTS_ENABLED / token)."
        )
    seconds = body.minutes * 60 if body.minutes else None
    status = alerter.set_notification_mode(body.mode, seconds=seconds)
    logger.info(
        "autopilot_notification_profile",
        mode=body.mode,
        minutes=body.minutes,
    )
    return {"available": True, **status}


@router.post("/autopilot/runs")
async def start_autopilot_run(
    body: StartAutopilotRequest,
    request: Request,
) -> dict[str, Any]:
    """Yeni bir kendi kendine yürüyen `max` ↔ Agent Mode proje koşusu başlatır."""
    manager = _get_manager(request)
    completion_service = getattr(request.app.state, "completion_service", None)
    alerter = getattr(request.app.state, "alerter", None)
    settings = getattr(request.app.state, "settings", None)
    decision_mode = _decision_mode(settings)

    try:
        state = manager.start_run(
            project_idea=body.project_idea,
            agent_curl=body.agent_curl,
            chat_id_override=body.chat_id,
            max_turns=body.max_turns,
            auto_turns=body.auto_turns,
            work_duration_seconds=body.duration_hours * 3600,
            scheduled_start_at=body.scheduled_start_at,
            evolution_mode=body.evolution_mode,
            respect_night_window=body.respect_night_window,
            night_start_hour=body.night_start_hour,
            night_end_hour=body.night_end_hour,
            gap_min_seconds=body.gap_min_seconds,
            gap_max_seconds=body.gap_max_seconds,
            agent_turn_timeout=body.agent_turn_timeout,
            max_mode=decision_mode,
            in_process_service=completion_service,
            # Yalnız sunucu tarafı deney modu (`AUTOPILOT_DECISION_MODE=external_http`)
            # için: dış köprü ayarları ortamdan okunur, istemci yüzeyinde yoktur.
            external_max_url=os.environ.get("MAX_BASE_URL", ""),
            external_max_api_key=os.environ.get("MAX_API_KEY", ""),
            external_endpoint_mode=(
                "ask" if os.environ.get("MAX_ENDPOINT_MODE", "chat") == "ask" else "chat"
            ),
            alerter=alerter,
            allow_same_account_agent_max=_same_account_guard_disabled(
                getattr(request.app.state, "settings", None)
            ),
            **_autopilot_tuning(getattr(request.app.state, "settings", None)),
        )
    except SameAccountError as exc:
        raise InvalidRequestError(str(exc), param="agent_curl") from exc
    except ValueError as exc:
        raise InvalidRequestError(str(exc)) from exc

    return {
        "run_id": state.run_id,
        "chat_id": state.chat_id,
        "target_domain": state.target_domain,
        "agent_url": state.agent_url,
        "status": state.status,
        "max_turns": state.max_turns,
        "auto_turns": state.auto_turns,
        "respect_night_window": state.respect_night_window,
        "duration_hours": (
            state.work_duration_seconds / 3600
            if state.work_duration_seconds is not None
            else None
        ),
        "scheduled_start_at": state.scheduled_start_at,
        "deadline_at": state.deadline_at,
        "evolution_mode": state.evolution_mode,
        "active_goal": state.active_goal,
        "goal_cycle": state.goal_cycle,
        "started_at": state.started_at,
    }


def _present_run_state(state: Any) -> dict[str, Any]:
    """Durum dosyasına türetilmiş süre alanlarını (gizli değer eklemeden) katar."""
    data = state.to_dict()
    data["duration_hours"] = (
        state.work_duration_seconds / 3600
        if state.work_duration_seconds is not None
        else None
    )
    return data


@router.get("/autopilot/runs")
async def list_autopilot_runs(request: Request) -> dict[str, Any]:
    """Başlatılmış otopilot koşularının özet listesini döndürür."""
    manager = _get_manager(request)
    return {
        "active_count": manager.active_count(),
        "runs": manager.list_runs(),
    }


@router.post("/autopilot/runs/stop-all")
async def stop_all_autopilot_runs(
    request: Request,
    body: StopAllAutopilotRunsRequest | None = None,
) -> dict[str, Any]:
    """Aktif veya gece sırasındaki tüm otopilot koşularını topluca durdurur."""
    manager = _get_manager(request)
    force = True if body is None else body.force
    return await manager.stop_all_runs(force=force)


@router.post("/autopilot/runs/clear")
async def clear_autopilot_runs(
    request: Request,
    body: ClearAutopilotRunsRequest | None = None,
) -> dict[str, Any]:
    """Çalışan/bekleyen/bitmiş otopilot işlemlerini güvenli biçimde durdurup temizler."""
    manager = _get_manager(request)
    include_active = True if body is None else body.include_active
    run_id = None if body is None else body.run_id
    try:
        return await manager.clear_runs(include_active=include_active, run_id=run_id)
    except ValueError as exc:
        raise InvalidRequestError(str(exc), param="run_id") from exc


@router.get("/autopilot/runs/{run_id}")
async def get_autopilot_run(run_id: str, request: Request) -> dict[str, Any]:
    """Tek bir otopilot koşusunun hafıza defterini ve tüm tur kayıtlarını döndürür."""
    manager = _get_manager(request)
    managed = manager.get(run_id)
    if managed is not None:
        data = _present_run_state(managed.orchestrator.state)
        data["last_note"] = managed.last_note
        data["restored_from_disk"] = False
        return data
    archived = manager.get_state(run_id)
    if archived is None:
        raise ModelNotFoundError(f"Autopilot run '{run_id}' bulunamadı.", param="run_id")
    data = _present_run_state(archived)
    data["last_note"] = "Diskten geri yüklendi (süreç yeniden başladı); /devam ile sürdürün."
    data["restored_from_disk"] = True
    return data


@router.post("/autopilot/runs/{run_id}/stop")
async def stop_autopilot_run(
    run_id: str,
    request: Request,
    force: bool = Query(default=False),
) -> dict[str, Any]:
    """Çalışan bir otopilot koşusuna güvenli veya `force=true` ile anında durdurma gönderir."""
    manager = _get_manager(request)
    state = manager.stop_run(run_id, force=force)
    if state is None:
        raise ModelNotFoundError(f"Autopilot run '{run_id}' bulunamadı.", param="run_id")
    return {
        "run_id": state.run_id,
        "status": state.status,
        "stop_requested": True,
        "forced": force,
    }


@router.post("/autopilot/runs/{run_id}/extend")
async def extend_autopilot_run(
    run_id: str,
    request: Request,
    body: ExtendAutopilotRequest | None = None,
) -> dict[str, Any]:
    """Tur tavanını uzatır; `max_turns_reached` artık koşunun ölümü değil.

    Aynı Agent sohbeti (aynı dosyalar, aynı sunucular) korunur; yalnız izin
    verilen tur sayısı artar. Varsayılan uzatma 4 turdur.
    """
    manager = _get_manager(request)
    extra = 4 if body is None else body.extra_turns
    try:
        state = manager.extend_run_turns(run_id, extra)
    except ValueError as exc:
        raise InvalidRequestError(str(exc), param="run_id") from exc
    if state is None:
        raise ModelNotFoundError(f"Autopilot run '{run_id}' bulunamadı.", param="run_id")
    return {
        "run_id": state.run_id,
        "status": state.status,
        "max_turns": state.max_turns,
        "turn_extensions": state.turn_extensions,
    }


@router.post("/autopilot/runs/{run_id}/start-now")
async def start_autopilot_run_now(run_id: str, request: Request) -> dict[str, Any]:
    """Gece penceresini bekleyen bir koşuyu 22:00'yi beklemeden derhal başlatır."""
    manager = _get_manager(request)
    state = manager.start_now(run_id)
    if state is None:
        raise ModelNotFoundError(f"Autopilot run '{run_id}' bulunamadı.", param="run_id")
    return {
        "run_id": state.run_id,
        "status": state.status,
        "bypassed_night_window": True,
    }


@router.post("/autopilot/runs/{run_id}/resume")
async def resume_autopilot_run(
    run_id: str,
    body: ResumeAutopilotRequest,
    request: Request,
) -> dict[str, Any]:
    """Yarıda kalmış bir otopilot koşusunu taze Agent cURL'üyle kaldığı yerden sürdürür."""
    manager = _get_manager(request)
    completion_service = getattr(request.app.state, "completion_service", None)
    alerter = getattr(request.app.state, "alerter", None)
    try:
        state = manager.resume_run(
            run_id,
            agent_curl=body.agent_curl,
            respect_night_window=body.respect_night_window,
            max_turns=body.max_turns,
            agent_turn_timeout=body.agent_turn_timeout,
            in_process_service=completion_service,
            alerter=alerter,
            max_mode=_decision_mode(getattr(request.app.state, "settings", None)),
            allow_same_account_agent_max=_same_account_guard_disabled(
                getattr(request.app.state, "settings", None)
            ),
            **_autopilot_tuning(getattr(request.app.state, "settings", None)),
        )
    except SameAccountError as exc:
        raise InvalidRequestError(str(exc), param="agent_curl") from exc
    except ValueError as exc:
        raise InvalidRequestError(str(exc), param="agent_curl") from exc

    if state is None:
        raise ModelNotFoundError(f"Autopilot run '{run_id}' bulunamadı.", param="run_id")

    return {
        "resumed": True,
        "run_id": state.run_id,
        "chat_id": state.chat_id,
        "agent_url": state.agent_url,
        "status": state.status,
        "current_turn": state.current_turn,
        "turn_count": len(state.turns),
        "max_turns": state.max_turns,
        "respect_night_window": state.respect_night_window,
    }


@router.get("/autopilot/upstream-slots")
async def get_upstream_slots_status(request: Request) -> dict[str, Any]:
    """Canlı `max` hesap yuvalarının (Yuva 1 & Yuva 2) secret-free durumunu döndürür."""
    slot_mgr = _get_slot_manager(request)
    autopilot_mgr: AutopilotManager | None = getattr(
        request.app.state, "autopilot_manager", None
    )
    snap = slot_mgr.status_snapshot()
    snap["active_autopilot_runs"] = (
        autopilot_mgr.active_count() if autopilot_mgr is not None else 0
    )
    return snap


@router.post("/autopilot/upstream-slots/{slot}/close")
async def close_upstream_slot(slot: int, request: Request) -> dict[str, Any]:
    """Bir `max` yuvasını (2, 3, 4) bağlantısı ve keepalive'ıyla kökten bırakır.

    Gece Agent Mode'a hazırlığın genel hâli: hangi hesap serbest bırakılacaksa
    yuvası buradan kapatılır. 1. yuva bırakılamaz (ana hesap).
    """
    slot_mgr = _get_slot_manager(request)
    try:
        return await slot_mgr.release_slot(slot)
    except ValueError as exc:
        raise InvalidRequestError(str(exc), param="slot") from exc


@router.post("/autopilot/upstream-slots/2/close")
async def close_upstream_slot_2(request: Request) -> dict[str, Any]:
    """2. `max` hesabının (`upstream_curl2`) bağlantısını ve kaydını kökten kapatır."""
    slot_mgr = _get_slot_manager(request)
    return await slot_mgr.close_slot_2()


class SetSlotRoleRequest(BaseModel):
    """Yuvanın rolü. Hesap **kapatılmaz**; yalnız görevi değişir."""

    role: Literal["max", "spare", "agent", "yedek", "ajan"] = "max"


@router.post("/autopilot/upstream-slots/{slot}/role")
async def set_upstream_slot_role(
    slot: int, body: SetSlotRoleRequest, request: Request
) -> dict[str, Any]:
    """Bir yuvaya rol verir: `max` (gündüz trafiği), `spare` (sıcak yedek),
    `agent` (Agent projesi hesabı).

    Hesap açık kalır: cURL/çerez/token silinmez, yuva yerinde durur. `agent`
    rolündeki yuva gündüz `max` isteği almaz ve keepalive yapılmaz; `spare`
    trafik almaz ama açık ve sıcak bekler.
    """
    slot_mgr = _get_slot_manager(request)
    try:
        return await slot_mgr.set_role(slot, body.role)
    except ValueError as exc:
        raise InvalidRequestError(str(exc), param="role") from exc


class SwapUpstreamSlotsRequest(BaseModel):
    """İki Max yuvasının rollerini takas eder (3 hesaplı rotasyon)."""

    slot_a: int = Field(..., ge=1, le=MAX_ACCOUNT_SLOTS)
    slot_b: int = Field(..., ge=1, le=MAX_ACCOUNT_SLOTS)


@router.post("/autopilot/upstream-slots/swap")
async def swap_upstream_slots(
    body: SwapUpstreamSlotsRequest,
    request: Request,
) -> dict[str, Any]:
    """İki yuvanın **yerini** değiştirir; hesaplar yer değiştirir, trafik şekli değişmez.

    Üç hesapta rotasyonun çekirdeği: hiçbir hesap sürekli aynı rolde kalmayıp
    Max-1 / Max-2 / yedek / Agent rolleri dönüşümlü olur. Takas atomiktir; aynı
    Google hesabı iki yuvada görünmez.
    """
    slot_mgr = _get_slot_manager(request)
    autopilot_mgr: AutopilotManager | None = getattr(
        request.app.state, "autopilot_manager", None
    )
    try:
        return await slot_mgr.swap_roles(
            body.slot_a, body.slot_b, autopilot_manager=autopilot_mgr
        )
    except ValueError as exc:
        raise InvalidRequestError(str(exc), param="slot") from exc


@router.post("/autopilot/upstream-slots/{slot}")
async def update_upstream_slot(
    slot: int,
    body: UpdateUpstreamSlotRequest,
    request: Request,
) -> dict[str, Any]:
    """Bir `max` yuvasının (`upstream_curl` / `upstream_curl_N`) cURL'ünü canlı günceller.

    3 ve 4 numaralı yuvalar desteklidir; üç hesap rotasyonunda yedek/Agent
    hesabını Max hattına almak için kullanılır.
    """
    if not 1 <= slot <= MAX_ACCOUNT_SLOTS:
        raise InvalidRequestError(
            f"Yuva 1..{MAX_ACCOUNT_SLOTS} arasında olmalıdır.", param="slot"
        )
    slot_mgr = _get_slot_manager(request)
    autopilot_mgr: AutopilotManager | None = getattr(
        request.app.state, "autopilot_manager", None
    )
    try:
        return await slot_mgr.update_slot(
            slot,
            body.upstream_curl,
            autopilot_manager=autopilot_mgr,
        )
    except ValueError as exc:
        raise InvalidRequestError(str(exc), param="upstream_curl") from exc

