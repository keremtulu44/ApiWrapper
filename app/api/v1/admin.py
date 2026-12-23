"""Yönetim uç noktaları: ücretsiz sağlayıcı filosunun durumu, canlı testi ve
gizli değer içermeyen etkin yapılandırma özeti."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request

from app.core.errors import InvalidRequestError
from app.core.security import api_key_dependency
from app.providers import build_fleet_router, output_cap
from app.schemas.openai import ChatCompletionRequest, ChatMessage
from app.schemas.upstream import EventType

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
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run small, direct health probes against configured slots, one at a time.

    Each result belongs to the named slot; a failed slot cannot pass because a
    different provider answered. No key is returned. Each probe is a real request
    and may consume quota.

    `dry_run=true` yalnız **yapılandırmayı** döndürür: hangi yuva var, modeli ne,
    günlük tavanda mı, günlük sayaç ne durumda. Ağa çıkmaz, kota harcamaz.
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
        # `dry_run` yalnız yapılandırmayı listeler: bağlantı havuzu açmaya gerek yok.
        probe_fleet = build_fleet_router(probe_settings, with_pool=not dry_run)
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

    if dry_run:
        active_snapshot = {
            item["name"]: item
            for item in (active_fleet.snapshot() if active_fleet is not None else [])
        }
        planned: list[dict[str, Any]] = []
        for provider in llm_providers:
            state = active_snapshot.get(provider.name)
            planned.append(
                {
                    "kind": "llm",
                    "name": provider.name,
                    "model": getattr(provider, "model", None),
                    "output_cap": getattr(provider, "output_cap", None),
                    "routed": provider.name in active_names,
                    "daily_cap": (state or {}).get("daily_cap"),
                    "daily_used": (state or {}).get("daily_used"),
                    "daily_remaining": (state or {}).get("daily_remaining"),
                    "cooldown_remaining_seconds": (
                        state or {}
                    ).get("cooldown_remaining_seconds"),
                }
            )
        for provider in web_providers:
            planned.append(
                {
                    "kind": "web",
                    "name": provider.name,
                    "model": getattr(provider, "model", None),
                    "routed": True,
                }
            )
        if probe_fleet is not None:
            await probe_fleet.shutdown()
        return {"dry_run": True, "probed": False, "results": planned}

    results: list[dict[str, Any]] = []
    probe_request = ChatCompletionRequest(
        model="fleet",
        messages=[ChatMessage(role="user", content="Reply with exactly: OK")],
        stream=True,
        # Varsayılan modellerin çoğu cevaptan önce düşünür ve bu da çıktıdan sayılır;
        # küçük bir tavan görünür metin çıkmadan biter, canlı model bozuk görünür.
        max_tokens=1024,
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
    """Anahtar göstermeyen etkin yapılandırma özeti (dağıtım doğrulaması için)."""
    settings = request.app.state.settings
    return {
        "unsupported_params_policy": settings.unsupported_params,
        "fleet": {
            "enabled": settings.fleet_enabled,
            "order": list(settings.provider_order),
            "timeout_seconds": settings.fleet_timeout_seconds,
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
        "rate_limit": {
            "enabled": settings.rate_limit_enabled,
            "rpm": settings.rate_limit_rpm,
            "burst": settings.rate_limit_burst,
        },
        "limits": {
            "max_body_bytes": settings.max_body_bytes,
            "max_messages": settings.max_messages,
            "max_prompt_chars": settings.max_prompt_chars,
        },
    }
