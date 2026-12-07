"""Yönetim uç noktaları: oturum/captcha/devre kesici kontrolü."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request

from app.api.deps import get_recaptcha, get_sessions, get_upstream
from app.core.errors import InvalidRequestError
from app.core.logging import mask_value
from app.core.metrics import metrics
from app.core.security import api_key_dependency
from app.providers import build_fleet_router, output_cap
from app.schemas.openai import ChatCompletionRequest, ChatMessage
from app.schemas.upstream import EventType
from app.services.account import AccountPool
from app.services.recaptcha.base import RecaptchaProvider
from app.services.session_manager import SessionManager
from app.upstream.auth import (
    DEFAULT_COOKIE_HINTS,
    NEVER_TOKEN_COOKIES,
    extract_access_token,
    extract_refresh_token,
    looks_like_jwt,
    parse_cookie_header,
    token_seconds_remaining,
)
from app.upstream.breaker import BreakerState
from app.upstream.client import UpstreamClient
from app.upstream.headers import build_authorization

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(api_key_dependency)])

_ALL_LLM_PROVIDER_SLOTS = (
    "groq-1",
    "groq-2",
    "nvidia-1",
    "nvidia-2",
    "cloudflare-1",
    "cloudflare-2",
    "gemini-1",
    "gemini-2",
    "openrouter-1",
    "openrouter-2",
)


def get_accounts(request: Request) -> AccountPool:
    return request.app.state.accounts


@router.get("/accounts", summary="Upstream account pool status")
async def account_status(
    request: Request, accounts: AccountPool = Depends(get_accounts)
) -> dict[str, Any]:
    """Havuzdaki hesapların kota/dinlenme durumunu **gizli değer ifşa etmeden** gösterir.

    Upstream'in gerçek kota sayısını bilmediğimiz için buradaki `learned_limit`
    kilitlenmelerden öğrenilen tavandır; `messages_in_window` ise bizim saydığımız
    kayan pencere değeridir.
    """
    snapshot = accounts.snapshot()
    return {
        "configured_accounts": len([a for a in snapshot if a["configured"]]),
        "quota_window_seconds": request.app.state.settings.account_quota_window_seconds,
        "cooldown_seconds": request.app.state.settings.account_cooldown_seconds,
        "initial_budget": request.app.state.settings.account_msg_budget,
        "max_switches_per_request": request.app.state.settings.account_max_switches,
        "switches_total": metrics.counter_total("apiwrapper_account_switches_total"),
        # Hesap rotasyonunun o anki kuralı (kapalıysa `enabled: false`).
        "rotation": _rotation_view(request),
        "accounts": snapshot,
    }


def _rotation_view(request: Request) -> dict[str, Any]:
    """Rotasyon motorunun gizli değer içermeyen görünümü."""
    rotator = getattr(getattr(request.app.state, "lanes", None), "rotation", None)
    if rotator is None:
        return {"enabled": False}
    view = rotator.describe()
    last = getattr(request.app.state.lanes, "last_decision", {}) or {}
    view["last_decision"] = last
    return view


@router.get("/rotation", summary="Account rotation rule and last decision")
async def rotation_status(request: Request) -> dict[str, Any]:
    """Rotasyonun hangi kuralı uyguladığını ve son kararını gösterir.

    "Hangi hesap cevapladı?" sorusunun denetim noktası: `last_decision.rule`
    (`round_robin` / `sticky` / `pinned` …) ve seçilen yuva. Secret içermez.
    """
    return _rotation_view(request)


@router.post("/accounts/{slot}/reset", summary="Clear an account's cooldown")
async def reset_account_cooldown(
    slot: int, accounts: AccountPool = Depends(get_accounts)
) -> dict[str, Any]:
    """Bir hesabın dinlenme süresini sıfırlar (örn. kilit erken açıldıysa)."""
    account = accounts.get(slot)
    if account is None:
        raise InvalidRequestError(
            f"No account in slot {slot}.", param="slot"
        )
    accounts.clear_cooldown(slot)
    return {"slot": slot, "name": account.label, "cooldown_remaining_seconds": 0.0}


@router.post("/accounts/{slot}/resume", summary="Put a sidelined account back to work")
async def resume_account(
    slot: int, request: Request, accounts: AccountPool = Depends(get_accounts)
) -> dict[str, Any]:
    """Arıza kaydı yüzünden iş almayan hesabı elle yeniden devreye alır.

    Hesabın arıza kaydını ve kota dinlenmesini kaldırır; bir sonraki istek ona da
    gidebilir. Hesap gerçekten çalışmıyorsa ilk istekte yeniden devreden çıkar.
    Normalde gerekmez (hesabı kendi keepalive denemesi geri getirir); keepalive
    kapalıyken ya da beklemek istenmediğinde kullanılır.
    """
    lane = request.app.state.lanes.get(slot)
    if lane is None:
        raise InvalidRequestError(f"No account in slot {slot}.", param="slot")
    was_failing = lane.health.failing
    code = lane.health.code or None
    lane.health.reset()
    accounts.clear_cooldown(slot)
    return {
        "slot": slot,
        "name": lane.label,
        "was_failing": was_failing,
        "cleared_code": code,
        "usable": request.app.state.lanes.usable(lane),
    }


@router.post(
    "/upstream/login",
    summary="Kalıcı tarayıcı oturumunu tazele",
)
async def refresh_upstream_login(request: Request) -> dict[str, Any]:
    """Sunucudaki kalıcı tarayıcı oturumunu yeniler ve çerezi ayarlara yazar.

    CAPTCHA'ya **dokunmaz**: `recaptcha_provider` ve `recaptcha_static_token`
    olduğu gibi kalır. Yalnızca `upstream_cookie` / `upstream_access_token` /
    `upstream_refresh_token` alanları güncellenir.

    `UPSTREAM_LOGIN_ENABLED=false` ise ya da e-posta/şifre eksikse 400 döner.
    """
    from app.upstream.browser_login import login_configured, missing_login_config

    settings = request.app.state.settings
    keeper = getattr(request.app.state, "session_keeper", None)

    if not settings.upstream_login_enabled:
        raise InvalidRequestError(
            "Kalıcı tarayıcı girişi kapalı. UPSTREAM_LOGIN_ENABLED=true yapın.",
            param="UPSTREAM_LOGIN_ENABLED",
        )
    missing = missing_login_config(settings)
    if missing:
        raise InvalidRequestError(
            "Giriş yapılandırması eksik: " + ", ".join(missing),
            param=missing[0],
        )
    if keeper is None or not login_configured(settings):
        raise InvalidRequestError(
            "Tarayıcı giriş görevi bu süreçte başlatılmadı; servisi yeniden başlatın.",
            param="UPSTREAM_LOGIN_ENABLED",
        )

    status = await keeper.refresh(reason="manual")
    return {
        "status": status.as_dict() if hasattr(status, "as_dict") else status.__dict__,
        "stats": keeper.stats,
        "note": (
            "Çerez güncellendi; CAPTCHA ayarları değişmedi. Yeni çerez yalnızca "
            "bellekte ve yerel durum dosyasında tutulur."
        ),
    }


@router.post("/sessions/clear", summary="Clear cached upstream sessions")
async def clear_sessions(sessions: SessionManager = Depends(get_sessions)) -> dict[str, Any]:
    before = await sessions.size()
    await sessions.clear()
    return {"cleared": before}


@router.post("/recaptcha/invalidate", summary="Force a new reCAPTCHA token")
async def invalidate_recaptcha(
    recaptcha: RecaptchaProvider = Depends(get_recaptcha),
) -> dict[str, Any]:
    recaptcha.invalidate()
    return {"status": "invalidated", "provider": recaptcha.name}


@router.post("/breaker/reset", summary="Reset the upstream circuit breaker")
async def reset_breaker(upstream: UpstreamClient = Depends(get_upstream)) -> dict[str, Any]:
    upstream.breaker.reset()
    return {"status": "closed"}


@router.get("/queue", summary="Request queue, upstream health and /v1/ask settings")
async def queue_status(request: Request) -> dict[str, Any]:
    """Sıranın, bilinen upstream durumunun ve `/v1/ask` ayarlarının anlık görünümü.

    "Dış sistem neden `problem` alıyor?" sorusunun ilk bakılacağı yer:
    `upstream_health.failing` doğruysa arıza biliniyordur ve
    `hold_remaining_seconds` dolana dek `/v1/ask` istekleri upstream'e
    gönderilmeden `problem` diye cevaplanır.
    """
    settings = request.app.state.settings
    lanes = request.app.state.lanes
    alerter = getattr(request.app.state, "alerter", None)
    alerts: dict[str, Any] = {"enabled": alerter is not None}
    if alerter is not None:
        state = alerter.policy.state
        alerts.update(
            active_code=state.active_key,
            failures=state.failures,
            ask_problems=state.ask_problems,
            sent_total=state.total_alerts,
        )
        # Çok hesaplı kurulumda her hesabın kendi arıza kaydı vardır.
        per_account = {
            scope: {
                "active_code": policy.state.active_key,
                "failures": policy.state.failures,
                "ask_problems": policy.state.ask_problems,
                "sent_total": policy.state.total_alerts,
            }
            for scope, policy in alerter.scopes.items()
            if scope
        }
        if per_account:
            alerts["accounts"] = per_account
    return {
        # İlk hesabın sırası ve durumu (tek hesapta: tek sıra, upstream'in durumu).
        "queue": request.app.state.queue.snapshot(),
        "upstream_health": request.app.state.upstream_health.snapshot(),
        # Hesap başına hat: sıra, durum, aldığı iş sayısı. `usable` yanlışsa o
        # hesap şu an yeni iş almıyor (arızalı ya da kota dinlenmesinde).
        "accounts": {
            "count": len(lanes),
            "failover": settings.account_failover,
            "lanes": lanes.snapshot(),
        },
        "ask": {
            "first_wait_seconds": settings.ask_first_wait_seconds,
            "wait_interval_seconds": settings.ask_wait_interval_seconds,
            "request_timeout_seconds": settings.ask_request_timeout_seconds,
            "max_queue_wait_seconds": settings.ask_max_queue_wait_seconds,
            "problem_hold_seconds": settings.ask_problem_hold_seconds,
            "default_model": settings.ask_default_model or None,
            # Yalnız sayı: anahtarların kendisi hiçbir uçta gösterilmez.
            "scoped_keys": len(settings.ask_api_keys),
            # Süren `/v1/ask` işleri + gönderilmekte olan bildirimler.
            "background_tasks": len(request.app.state.tasks),
        },
        "keepalive": {
            "interval_seconds": settings.upstream_keepalive_interval_seconds,
            "skip_when_active": settings.upstream_keepalive_skip_when_active,
        },
        "alerts": alerts,
    }


@router.get("/providers", summary="Free fleet provider status")
async def provider_status(request: Request) -> dict[str, Any]:
    """Anahtarları göstermeden filo sırası, sağlık ve sayaçları döndürür."""
    settings = request.app.state.settings
    fleet = getattr(request.app.state, "fleet", None)
    web_search = getattr(request.app.state, "web_search", None)
    ask_budget = getattr(request.app.state, "ask_budget", None)
    active = {item["name"]: item for item in (fleet.snapshot() if fleet else [])}
    configured = {
        "groq-1": bool(settings.groq_api_key and settings.groq_model),
        "groq-2": bool(
            settings.groq_api_key_2
            and (settings.groq_model_2.strip() or settings.groq_model)
        ),
        "nvidia-1": bool(settings.nvidia_api_key and settings.nvidia_model),
        "nvidia-2": bool(
            settings.nvidia_api_key_2
            and (settings.nvidia_model_2.strip() or settings.nvidia_model)
        ),
        "cloudflare-1": bool(
            settings.cloudflare_api_key
            and settings.cloudflare_account_id
            and settings.cloudflare_model
        ),
        "cloudflare-2": bool(
            settings.cloudflare_api_key_2
            and settings.cloudflare_account_id_2
            and (settings.cloudflare_model_2.strip() or settings.cloudflare_model)
        ),
        "gemini-1": bool(settings.gemini_api_key and settings.gemini_model),
        "gemini-2": bool(
            settings.gemini_api_key_2
            and (settings.gemini_model_2.strip() or settings.gemini_model)
        ),
        "openrouter-1": bool(
            settings.openrouter_api_key and settings.openrouter_model
        ),
        "openrouter-2": bool(
            settings.openrouter_api_key_2
            and (settings.openrouter_model_2.strip() or settings.openrouter_model)
        ),
    }
    models_by_slot = {
        "groq-1": settings.groq_model or None,
        "groq-2": (settings.groq_model_2.strip() or settings.groq_model) or None,
        "nvidia-1": settings.nvidia_model or None,
        "nvidia-2": (settings.nvidia_model_2.strip() or settings.nvidia_model) or None,
        "cloudflare-1": settings.cloudflare_model or None,
        "cloudflare-2": (
            settings.cloudflare_model_2.strip() or settings.cloudflare_model
        )
        or None,
        "gemini-1": settings.gemini_model or None,
        "gemini-2": (settings.gemini_model_2.strip() or settings.gemini_model) or None,
        "openrouter-1": settings.openrouter_model or None,
        "openrouter-2": (
            settings.openrouter_model_2.strip() or settings.openrouter_model
        )
        or None,
    }
    providers: list[dict[str, Any]] = []
    order = list(settings.provider_order)
    for slot_name in ("openrouter-1", "openrouter-2"):
        if configured[slot_name] and slot_name not in order:
            order.append(slot_name)
    for name in order:
        if name not in configured or any(item["name"] == name for item in providers):
            continue
        providers.append(
            active.get(
                name,
                {
                    "name": name,
                    "model": models_by_slot.get(name),
                    "configured": configured[name],
                    "available": False,
                    "reason": "not_configured",
                },
            )
        )
    return {
        "enabled": settings.fleet_enabled,
        "target_fallback": False,
        "strategy": "round_robin_with_cooldown",
        "providers": providers,
        "web_search": {
            "enabled": bool(web_search and web_search.enabled),
            "providers": web_search.snapshot() if web_search else [],
        },
        "ask_budget": ask_budget.snapshot() if ask_budget else None,
    }


@router.post("/providers/test", summary="Probe configured provider slots")
async def test_provider_slots(
    request: Request,
    group: Literal["all", "llm", "web"] = "all",
    name: str | None = None,
) -> dict[str, Any]:
    """Run small, direct health probes against configured slots, one at a time.

    Each result belongs to the named slot; a failed slot cannot pass because a
    different provider answered. No key is returned. Each probe is a real request
    and may consume quota.
    """
    settings = request.app.state.settings
    active_fleet = getattr(request.app.state, "fleet", None)
    active_names = {p.name for p in getattr(active_fleet, "providers", []) or []}
    web_search = getattr(request.app.state, "web_search", None)
    web_providers = list(getattr(web_search, "providers", []) or [])

    # Probe every key-backed LLM slot, even if an explicit PROVIDER_ORDER omitted
    # it from normal traffic. Keep the live router untouched and report whether
    # each tested slot currently participates in routing.
    probe_fleet = None
    llm_providers = []
    if group != "web":
        probe_order = list(settings.provider_order)
        for slot in _ALL_LLM_PROVIDER_SLOTS:
            if slot not in probe_order:
                probe_order.append(slot)
        probe_settings = settings.model_copy(
            update={"fleet_enabled": True, "provider_order": probe_order}
        )
        probe_fleet = build_fleet_router(probe_settings)
        llm_providers = list(getattr(probe_fleet, "providers", []) or [])

    if group == "llm":
        web_providers = []
    elif group == "web":
        llm_providers = []
    if name:
        clean_name = name.strip().lower()
        llm_providers = [p for p in llm_providers if p.name == clean_name]
        web_providers = [p for p in web_providers if p.name == clean_name]
        if not llm_providers and not web_providers:
            if probe_fleet is not None:
                await probe_fleet.shutdown()
            raise InvalidRequestError(
                f"Provider slot '{clean_name}' is not configured for group '{group}'.",
                param="name",
            )

    results: list[dict[str, Any]] = []
    probe_request = ChatCompletionRequest(
        model="fleet",
        messages=[ChatMessage(role="user", content="Reply with exactly: OK")],
        stream=True,
        # Reasoning models may spend several tokens internally; 8 tokens can end
        # before any user-visible text appears and falsely label a live model down.
        max_tokens=128,
        temperature=0,
    )

    for provider in llm_providers:
        started = time.monotonic()
        try:
            async def collect_text(provider=provider) -> tuple[str, list[str]]:
                chunks: list[str] = []
                finish_reasons: list[str] = []
                async for event in provider.stream(probe_request):
                    if event.type is EventType.TEXT and event.text:
                        chunks.append(event.text)
                    elif event.type is EventType.FINISH and event.finish_reason:
                        finish_reasons.append(event.finish_reason)
                answer = "".join(chunks).strip().replace("\n", " ")[:80]
                return answer, finish_reasons

            answer, finish_reasons = await asyncio.wait_for(collect_text(), timeout=12.0)
            if answer:
                results.append(
                    {
                        "kind": "llm",
                        "name": provider.name,
                        "model": getattr(provider, "model", None),
                        "routed": provider.name in active_names,
                        "ok": True,
                        "reachable": True,
                        "status_code": 200,
                        "elapsed_ms": round((time.monotonic() - started) * 1000),
                        "detail": answer,
                    }
                )
            else:
                finish = finish_reasons[-1] if finish_reasons else "unknown"
                results.append(
                    {
                        "kind": "llm",
                        "name": provider.name,
                        "model": getattr(provider, "model", None),
                        "routed": provider.name in active_names,
                        "ok": False,
                        "reachable": True,
                        "status_code": 200,
                        "elapsed_ms": round((time.monotonic() - started) * 1000),
                        "error_type": "empty_response",
                        "finish_reason": finish,
                        "detail": (
                            "HTTP 200, but no visible assistant text; "
                            "could be a reasoning-token cap or stream-format issue."
                        ),
                    }
                )
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            detail = " ".join(str(exc).split())[:180] or type(exc).__name__
            secret = str(getattr(provider, "api_key", "") or "")
            if secret:
                detail = detail.replace(secret, "[redacted]")
            results.append(
                {
                    "kind": "llm",
                    "name": provider.name,
                    "model": getattr(provider, "model", None),
                    "routed": provider.name in active_names,
                    "ok": False,
                    "reachable": False,
                    "status_code": status_code,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                    "error_type": type(exc).__name__,
                    "detail": detail,
                }
            )

    if probe_fleet is not None:
        await probe_fleet.shutdown()

    for provider in web_providers:
        started = time.monotonic()
        try:
            found = await asyncio.wait_for(provider.search("Python FastAPI"), timeout=8.0)
            results.append(
                {
                    "kind": "web",
                    "name": provider.name,
                    "ok": True,
                    "reachable": True,
                    "status_code": 200,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                    "result_count": len(found),
                }
            )
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            detail = " ".join(str(exc).split())[:180] or type(exc).__name__
            secret = str(getattr(provider, "api_key", "") or "")
            if secret:
                detail = detail.replace(secret, "[redacted]")
            results.append(
                {
                    "kind": "web",
                    "name": provider.name,
                    "ok": False,
                    "reachable": False,
                    "status_code": status_code,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                    "error_type": type(exc).__name__,
                    "detail": detail,
                }
            )

    return {
        "group": group,
        "name": name.strip().lower() if name else None,
        "tested": len(results),
        "passed": sum(bool(item["ok"]) for item in results),
        "failed": sum(not bool(item["ok"]) for item in results),
        "reachable": sum(bool(item.get("reachable")) for item in results),
        "results": results,
        "note": "One direct request per configured slot; provider quota may be consumed.",
    }


@router.get("/config", summary="Effective non-sensitive configuration")
async def effective_config(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    upstream: UpstreamClient = request.app.state.upstream
    return {
        "base_url": settings.base_url,
        "stream_path": settings.upstream_stream_path,
        "http2": settings.upstream_http2,
        "proxy_configured": bool(settings.upstream_proxy),
        "cookie_configured": bool(settings.upstream_cookie),
        "recaptcha_provider": settings.recaptcha_provider,
        "unsupported_params_policy": settings.unsupported_params,
        "stateless_sessions": settings.session_stateless,
        "fleet": {
            "enabled": settings.fleet_enabled,
            "target_agent_only": settings.target_agent_only,
            "target_fallback": False if settings.target_agent_only else None,
            "order": list(settings.provider_order),
            "rpm_per_slot": {
                "groq": settings.groq_rpm_per_slot,
                "nvidia": settings.nvidia_rpm_per_slot,
                "cloudflare": settings.cloudflare_rpm_per_slot,
                "gemini": settings.gemini_rpm_per_slot,
                "openrouter": settings.openrouter_rpm_per_slot,
            },
            "max_output_tokens": settings.fleet_max_output_tokens,
            # Sağlayıcı tavanı ortak zarftan küçükse gerçek değer buradadır
            # (NVIDIA NIM: 4096). Kaynak: docs/MODELS.md
            "output_cap": {
                "groq": output_cap(settings, "groq"),
                "nvidia": output_cap(settings, "nvidia"),
                "cloudflare": output_cap(settings, "cloudflare"),
                "gemini": output_cap(settings, "gemini"),
                "openrouter": output_cap(settings, "openrouter"),
            },
            "configured_slots": {
                "groq": int(bool(settings.groq_api_key and settings.groq_model))
                + int(
                    bool(
                        settings.groq_api_key_2
                        and (settings.groq_model_2.strip() or settings.groq_model)
                    )
                ),
                "nvidia": int(bool(settings.nvidia_api_key and settings.nvidia_model))
                + int(
                    bool(
                        settings.nvidia_api_key_2
                        and (settings.nvidia_model_2.strip() or settings.nvidia_model)
                    )
                ),
                "cloudflare": int(
                    bool(
                        settings.cloudflare_api_key
                        and settings.cloudflare_account_id
                        and settings.cloudflare_model
                    )
                )
                + int(
                    bool(
                        settings.cloudflare_api_key_2
                        and settings.cloudflare_account_id_2
                        and (
                            settings.cloudflare_model_2.strip()
                            or settings.cloudflare_model
                        )
                    )
                ),
                "gemini": int(bool(settings.gemini_api_key and settings.gemini_model))
                + int(
                    bool(
                        settings.gemini_api_key_2
                        and (settings.gemini_model_2.strip() or settings.gemini_model)
                    )
                ),
                "openrouter": int(
                    bool(settings.openrouter_api_key and settings.openrouter_model)
                )
                + int(
                    bool(
                        settings.openrouter_api_key_2
                        and (
                            settings.openrouter_model_2.strip()
                            or settings.openrouter_model
                        )
                    )
                ),
            },
        },
        "quota": {
            "markers": list(settings.upstream_limit_markers),
            "text_scan_chars": settings.quota_text_scan_chars,
            "detected_total": metrics.counter_total(
                "apiwrapper_upstream_quota_errors_total"
            ),
        },
        "session": {
            "reuse": settings.session_reuse,
            "stateless": settings.session_stateless,
            "rotate_after_messages": settings.session_rotate_after_messages,
            "rotate_after_seconds": settings.session_rotate_after_seconds,
            "ttl_seconds": settings.session_ttl,
            "cached": await request.app.state.sessions.size(),
            "rotations_total": metrics.counter_total("apiwrapper_sessions_rotated_total"),
        },
        "rate_limit": {
            "enabled": settings.rate_limit_enabled,
            "rpm": settings.rate_limit_rpm,
            "burst": settings.rate_limit_burst,
        },
        "retry": {
            "max_attempts": settings.retry_max_attempts,
            "base_delay": settings.retry_base_delay,
            "max_delay": settings.retry_max_delay,
        },
        "circuit_breaker": {
            "enabled": settings.breaker_enabled,
            "state": BreakerState(upstream.breaker.state).name,
            "failure_threshold": settings.breaker_failure_threshold,
            "reset_timeout": settings.breaker_reset_timeout,
        },
        "limits": {
            "max_body_bytes": settings.max_body_bytes,
            "max_messages": settings.max_messages,
            "max_prompt_chars": settings.max_prompt_chars,
            "max_concurrent_upstream": settings.max_concurrent_upstream,
        },
    }


@router.get("/auth", summary="Diagnose upstream credential extraction")
async def auth_diagnostics(
    request: Request,
    slot: int | None = None,
    accounts: AccountPool = Depends(get_accounts),
) -> dict[str, Any]:
    """Seçilen hesabın token ayıklamasını **gizli değerleri açmadan** gösterir.

    401 sorunlarını teşhis etmek için: token bulundu mu, hangi çerezler mevcut,
    JWT mi, ne zaman doluyor? İkinci+ hesap için ``?slot=2`` kullanılabilir.
    """
    settings = request.app.state.settings
    account = accounts.get(slot) if slot is not None else None
    if slot is not None and account is None:
        raise InvalidRequestError(f"No account in slot {slot}.", param="slot")
    if account is not None:
        settings = account.effective_settings(settings)
    cookies = parse_cookie_header(settings.upstream_cookie)
    token = extract_access_token(
        settings.upstream_cookie, cookie_names=settings.upstream_token_cookie_names
    ) if settings.upstream_auth_from_cookie else None
    effective = settings.upstream_access_token.strip() or token
    refresh_token = extract_refresh_token(
        settings.upstream_cookie, cookie_names=settings.upstream_token_cookie_names
    )
    header_value = build_authorization(settings)

    remaining = token_seconds_remaining(effective) if effective else None
    suffix = f"_{slot}" if slot is not None and slot > 1 else ""
    return {
        "slot": slot,
        "account": account.label if account is not None else None,
        "authorization_header_will_be_sent": bool(header_value),
        "auth_scheme": settings.upstream_auth_scheme,
        "source": (
            f"UPSTREAM_ACCESS_TOKEN{suffix}"
            if settings.upstream_access_token.strip()
            else ("cookie" if token else None)
        ),
        "extract_from_cookie_enabled": settings.upstream_auth_from_cookie,
        "refresh_token": {
            "found": bool(refresh_token),
            "masked": mask_value(refresh_token) if refresh_token else None,
            "length": len(refresh_token) if refresh_token else 0,
        },
        "configured_cookie_names": settings.upstream_token_cookie_names,
        "cookie_names_present": sorted(cookies),
        "cookie_count": len(cookies),
        "session_cookie_candidates": _session_cookie_candidates(cookies),
        "token": {
            "found": bool(effective),
            "masked": mask_value(effective) if effective else None,
            "length": len(effective) if effective else 0,
            "is_jwt": looks_like_jwt(effective) if effective else False,
            "expires_in_seconds": int(remaining) if remaining is not None else None,
            "expired": (remaining is not None and remaining <= 0),
        },
    }


def _session_cookie_candidates(cookies: dict[str, str]) -> list[dict[str, object]]:
    """Oturum çerezi olabilecek adayları, neden elendikleriyle birlikte listeler.

    Token bulunamadığında hangi çerezin incelendiğini ve hangi adımda elendiğini
    göstererek ``UPSTREAM_TOKEN_COOKIE_NAMES`` ayarını kolaylaştırır.
    """
    candidates: list[dict[str, object]] = []
    for name, value in sorted(cookies.items()):
        lowered = name.lower()
        if lowered in NEVER_TOKEN_COOKIES:
            continue
        matched_hint = next((h for h in DEFAULT_COOKIE_HINTS if h in lowered), None)
        decoded = extract_access_token(f"{name}={value}")
        if matched_hint is None and decoded is None:
            continue
        candidates.append(
            {
                "cookie": name,
                "matched_hint": matched_hint,
                "value_length": len(value),
                "token_extracted": decoded is not None,
                "reason": (
                    "token extracted"
                    if decoded
                    else "name matched but value did not decode to a JWT/JSON token"
                ),
            }
        )
    return candidates
