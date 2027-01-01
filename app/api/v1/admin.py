"""Yönetim uç noktaları: ücretsiz sağlayıcı filosunun durumu, canlı testi ve
gizli değer içermeyen etkin yapılandırma özeti."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request

from app.core.config import Settings, unknown_slot_names
from app.core.errors import InvalidRequestError
from app.core.security import api_key_dependency
from app.providers import (
    FLEET_PROVIDER_KEYS,
    FLEET_SLOTS,
    build_fleet_router,
    output_cap,
    provider_daily_cap,
    provider_rpm_limit,
    slot_base_url,
    slot_is_usable,
)
from app.providers.base import ProviderError, is_busy_error
from app.providers.catalog import tier_counts
from app.providers.openai_compat import OpenAICompatProvider
from app.schemas.openai import ChatCompletionRequest, ChatMessage
from app.schemas.upstream import EventType

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(api_key_dependency)])

#: Canlı probe'un gezdiği yuvalar: `FLEET_SLOTS` ile **aynı** kaynak, elle sayılmaz.
#: (`/testapi` ve `scripts/verify_fleet.py` bu listeyi kullanır.)
_ALL_LLM_PROVIDER_SLOTS: tuple[str, ...] = tuple(spec.name for spec in FLEET_SLOTS)

#: Geçici-yük (Z.ai 1305) yanıtında panel için bekle-ve-tekrar aralığı.
BUSY_RETRY_WAIT_SECONDS = 1.5


def _unprobed_slots(settings: Settings, probed: set[str]) -> list[dict[str, Any]]:
    """Yuva listesi ile gerçekten deneneleri ayırıp **neden** yok olduğunu yazar.

    Sessiz eksik satır paneli yanıltıyordu: 14 satır geldi, `zai-2`/`requesty-2`/
    `pollinations-1` hiç görünmedi ve "bozuk mu, yok mu" ayrımı yapılamadı.
    """
    rows: list[dict[str, Any]] = []
    for spec in FLEET_SLOTS:
        if spec.name in probed:
            continue
        configured = bool(str(getattr(settings, spec.key_field, "") or "").strip())
        if not configured and spec.anonymous and not settings.fleet_allow_anonymous_slots:
            reason = (
                "anahtarsız trafik kapalı — FLEET_ALLOW_ANONYMOUS_SLOTS=true ile açılır"
            )
        elif not configured:
            reason = f"{spec.key_field.upper()} tanımlı değil"
        elif spec.name not in settings.provider_order:
            reason = "PROVIDER_ORDER listesinde değil (yalnız probe edildi)"
        else:
            reason = "yuva kurulamadı (hesap kimliği/URL eksik olabilir)"
        rows.append(
            {
                "kind": "llm",
                "name": spec.name,
                "model": None,
                "routed": spec.name in settings.provider_order,
                "ok": False,
                "probed": False,
                "reachable": False,
                "status_code": None,
                "error_type": "not_probed",
                "retryable": False,
                "detail": reason,
            }
        )
    return rows


def _error_fields(exc: BaseException, detail: str) -> dict[str, Any]:
    """Panel satırına hata sınıflandırması: iş kodu + geçicilik + okunabilir detay.

    Sağlayıcının **iş kodu** HTTP durumundan çok şey anlatır: `1305` = uç meşgul
    (geçici, anahtar sağlam), `1302` = hesap eşzamanlılığı, `1308` = dönemsel tavan.
    Kod yoktu; panel üçünü de "API bozuk" diye gösteriyordu.
    """
    code = str(getattr(exc, "upstream_code", "") or "") or None
    busy = is_busy_error(exc)
    if busy:
        detail = f"upstream busy (code {code or 'overloaded'}), key is fine: {detail}"
    return {
        "error_type": "upstream_busy" if busy else type(exc).__name__,
        "upstream_code": code,
        "retryable": busy,
        "detail": detail,
    }


def _slot_state(settings: Settings) -> dict[str, tuple[bool, str | None]]:
    """Yuva adı → (yapılandırıldı mı, etkin model). Anahtar değeri döndürmez.

    Tek kaynak `FLEET_SLOTS` olduğu için yeni sağlayıcı eklemek burada iki sözlük
    kopyasını elle güncellemeyi gerektirmez; davranış `build_fleet_router` ile
    birebir aynı kapılardan geçer.
    """
    state: dict[str, tuple[bool, str | None]] = {}
    for spec in FLEET_SLOTS:
        raw_key = str(getattr(settings, spec.key_field, "") or "").strip()
        model = ""
        for field in spec.models:
            value = str(getattr(settings, field, "") or "").strip()
            if value:
                model = value
                break
        account = (
            str(getattr(settings, spec.account_field, "") or "").strip()
            if spec.account_field
            else ""
        )
        base_url = slot_base_url(settings, spec)
        provider = OpenAICompatProvider(
            name=spec.name,
            base_url=base_url,
            api_key=raw_key,
            model=model,
            allow_anonymous=spec.anonymous,
        )
        configured = bool(
            slot_is_usable(settings, spec)
            and provider.configured
            and (not spec.account_field or account)
            and not provider.base_url.rstrip("/").endswith("/accounts//ai/v1")
        )
        state[spec.name] = (configured, model or None)
    return state


def _configured_slots(settings: Settings) -> dict[str, int]:
    """Sağlayıcı başına **yapılandırılmış yuva** sayısı (anahtar gösterilmez)."""
    flags = _slot_state(settings)
    counts = dict.fromkeys(FLEET_PROVIDER_KEYS, 0)
    for spec in FLEET_SLOTS:
        if flags[spec.name][0]:
            counts[spec.provider] += 1
    return counts


@router.get("/providers", summary="Free fleet provider status")
async def provider_status(request: Request) -> dict[str, Any]:
    """Anahtarları göstermeden filo sırası, sağlık ve sayaçları döndürür."""
    settings = request.app.state.settings
    fleet = getattr(request.app.state, "fleet", None)
    web_search = getattr(request.app.state, "web_search", None)
    ask_budget = getattr(request.app.state, "ask_budget", None)
    active = {item["name"]: item for item in (fleet.snapshot() if fleet else [])}
    slot_state = _slot_state(settings)
    configured = {name: flags[0] for name, flags in slot_state.items()}
    models_by_slot = {name: flags[1] for name, flags in slot_state.items()}
    providers: list[dict[str, Any]] = []
    order = list(settings.provider_order)
    for slot_name in _ALL_LLM_PROVIDER_SLOTS:
        if configured.get(slot_name) and slot_name not in order:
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

            probe_timeout = max(0.5, float(settings.fleet_probe_timeout_seconds))
            busy_tries = settings.busy_retry()
            while True:
                try:
                    answer, finish_reasons = await asyncio.wait_for(
                        collect_text(), timeout=probe_timeout
                    )
                    break
                except ProviderError as exc:
                    # 1305 = modelin genel yükü, anahtarımızın kotası değil. Bir kez
                    # kısa bekleyip aynı yuvayı denemek paneli "ölü API"den ayırır.
                    if busy_tries <= 0 or not is_busy_error(exc):
                        raise
                    busy_tries -= 1
                    await asyncio.sleep(BUSY_RETRY_WAIT_SECONDS)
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
        except (TimeoutError, asyncio.TimeoutError):
            # Zaman aşımı = **ulaşılamıyor** değil, **geç** cevap veriyor. Ayırmak
            # şart: aksi halde yavaş ama sağlıklı bir yuva ölü görünüyor.
            results.append(
                {
                    "kind": "llm",
                    "name": provider.name,
                    "model": getattr(provider, "model", None),
                    "routed": provider.name in active_names,
                    "ok": False,
                    "reachable": True,
                    "status_code": None,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                    "error_type": "probe_timeout",
                    "detail": (
                        f"No answer within {settings.fleet_probe_timeout_seconds:.0f}s; "
                        "raise FLEET_PROBE_TIMEOUT_SECONDS for slow reasoning models."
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
                    **_error_fields(exc, detail),
                }
            )

    if probe_fleet is not None:
        await probe_fleet.shutdown()

    # `name` verilmişse kullanıcı tek yuvayı istedi; diğerlerini "yapılandırılmamış"
    # diye listelemek gürültü olur.
    if name is None and group in {"all", "llm"}:
        probed_names = {str(getattr(p, "name", "")) for p in llm_providers}
        results.extend(_unprobed_slots(settings, probed_names))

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
        except (TimeoutError, asyncio.TimeoutError):
            results.append(
                {
                    "kind": "web",
                    "name": provider.name,
                    "ok": False,
                    "reachable": True,
                    "status_code": None,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                    "error_type": "probe_timeout",
                    "detail": "Search did not answer within 8s.",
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
                    **_error_fields(exc, detail),
                }
            )

    return {
        "group": group,
        "name": name.strip().lower() if name else None,
        # `probed: false` satırları kotaya sayılmaz; panel "test edilmedi" olarak
        # gösterir. Özet üçü ayrı ayrı vermeli, yoksa oran yanlış okunur.
        "tested": sum(1 for item in results if item.get("probed", True)),
        "passed": sum(bool(item["ok"]) for item in results),
        "failed": sum(
            not bool(item["ok"]) for item in results if item.get("probed", True)
        ),
        "skipped": sum(1 for item in results if not item.get("probed", True)),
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
            # Tüm değerler `FLEET_SLOTS`/katalogdan türetilir: elle sayılmaz,
            # yeni sağlayıcı eklenince kendiliğinden görünür olur.
            "rpm_per_slot": {
                provider: provider_rpm_limit(settings, provider)
                for provider in FLEET_PROVIDER_KEYS
            },
            "max_output_tokens": settings.fleet_max_output_tokens,
            # Geçici uç yükü (Z.ai 1305) davranışı ve yuva bazlı eşzamanlılık:
            # panelde görünmezse "aynı modeli neden iki kez denedin" sorusu
            # yanıtsız kalıyordu.
            "busy_retry": settings.busy_retry(),
            "slot_concurrency": settings.slot_concurrency(),
            "provider_order_ignored": unknown_slot_names(settings.provider_order),
            # Sağlayıcı tavanı ortak zarftan küçükse gerçek değer buradadır
            # (NVIDIA NIM: 4096). Kaynak: docs/MODELS.md
            "output_cap": {
                provider: output_cap(settings, provider)
                for provider in FLEET_PROVIDER_KEYS
            },
            "daily_cap": {
                provider: provider_daily_cap(settings, provider)
                for provider in FLEET_PROVIDER_KEYS
            },
            "configured_slots": _configured_slots(settings),
            "anonymous_slots_allowed": settings.fleet_allow_anonymous_slots,
            "catalog": tier_counts(),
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
