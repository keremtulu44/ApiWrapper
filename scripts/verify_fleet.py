#!/usr/bin/env python3
"""Yapılandırılmış ücretsiz LLM, web arama ve Whisper yuvalarını canlı doğrula.

Secret yazdırmaz. Kullanım: Render Shell veya aynı env'lere sahip yerel kabukta
`python scripts/verify_fleet.py`. Her yuva **doğrudan** denenir (bir sağlayıcının
failover ile cevap vermesi başarı sayılmaz) ve her çağrı az miktarda gerçek kota
tüketir.

Seçenekler:

    --status   Ağa çıkmadan filo durumunu yazdır (cooldown, günlük tavan/kalan).
    --json     Makine okunur JSON çıktı (CI ve Telegram `/testapi` için).
    --group    llm | web | all  (varsayılan: all)
    --name     Tek yuva (örn. groq-1, exa-2).
    --route    Ayrıca router'ın gerçek yolunu dene (`model=fleet`).
    --all      PROVIDER_ORDER'da olmasa bile tüm yuvaları dene (kota harcar).
    --catalog  Yuva başına **katalogdaki her modeli** dene (kota harcar!).
    --vision   Küçük bir görselle multimodal yuvaların görsel yolunu dene.

Çıkış kodu: 0 = hepsi sağlıklı, 1 = en az bir yuva başarısız, 2 = yapılandırma yok.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

# Allow the documented `python scripts/verify_fleet.py` invocation directly
# from a source checkout, without requiring an editable package install.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import Settings, all_slot_names  # noqa: E402
from app.providers import build_fleet_router  # noqa: E402
from app.providers.catalog import VISION_SLOTS, models_for  # noqa: E402
from app.schemas.openai import ChatCompletionRequest, ChatMessage  # noqa: E402
from app.schemas.upstream import EventType  # noqa: E402
from app.services.web_search import build_web_search_router  # noqa: E402

#: İnsan çıktısında deneme türünün etiketi.
_KIND_LABEL = {"catalog": "katalog", "vision": "görsel", "llm": "LLM", "web": "arama"}

#: 1x1 şeffaf PNG — görsel yolu kanıtlamak için en küçük geçerli yük.
_PIXEL_PNG = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)


def _request(*, with_image: bool = False) -> ChatCompletionRequest:
    content: str | list[dict[str, Any]] = "Reply with exactly: OK"
    if with_image:
        content = [
            {"type": "text", "text": "Reply with exactly: OK"},
            {"type": "image_url", "image_url": {"url": _PIXEL_PNG}},
        ]
    return ChatCompletionRequest(
        model="fleet",
        messages=[ChatMessage(role="user", content=content)],
        stream=True,
        max_tokens=1024,  # düşünen modeller küçük tavanda boş cevap döner
        temperature=0,
    )


def _status_rows(router: Any) -> list[dict[str, Any]]:
    """Ağa çıkmadan yuva durumu: cooldown + günlük tavan/kalan."""
    rows: list[dict[str, Any]] = []
    for item in router.snapshot():
        rows.append(
            {
                "name": item.get("name"),
                "model": item.get("model"),
                "available": item.get("available"),
                "cooldown_remaining_seconds": item.get("cooldown_remaining_seconds"),
                "rpm_limit": item.get("rpm_limit"),
                "daily_used": item.get("daily_used"),
                "daily_cap": item.get("daily_cap"),
                "daily_remaining": item.get("daily_remaining"),
                "daily_exhausted": item.get("daily_exhausted"),
                "last_error": item.get("last_error"),
            }
        )
    return rows


async def _probe_llm(router: Any, selected: list[str]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for provider in router.providers:
        if selected and provider.name not in selected:
            continue
        text: list[str] = []
        model_name = getattr(provider, "model", "?")
        entry: dict[str, Any] = {"kind": "llm", "name": provider.name, "model": model_name}
        try:
            async for event in provider.stream(_request()):
                if event.type is EventType.TEXT:
                    text.append(event.text)
            answer = "".join(text).strip().replace("\n", " ")[:80]
            if not answer:
                entry.update(ok=False, error="empty_response")
            else:
                entry.update(ok=True, detail=answer)
        except Exception as exc:  # operatör aracı: bütün yuvaları denemeye devam et
            status = getattr(exc, "status_code", None)
            entry.update(
                ok=False,
                error_type=type(exc).__name__,
                status_code=status,
                detail=str(exc)[:180],
            )
        results.append(entry)
    return results


async def _probe_catalog(router: Any, selected: list[str]) -> list[dict[str, Any]]:
    """Yuva başına katalogdaki **tüm** modelleri dener (kota harcar).

    Amaç: `/testapi` yalnız varsayılan adı doğrular; bu mod kapatılmış/yeniden
    adlandırılmış model kimliğini (404/410) ayıklar.
    """
    results: list[dict[str, Any]] = []
    for provider in router.providers:
        kind = provider.name.rsplit("-", 1)[0]
        if selected and provider.name not in selected:
            continue
        for entry in models_for(kind):
            item: dict[str, Any] = {
                "kind": "catalog",
                "name": provider.name,
                "model": entry.model,
                "tier": entry.tier,
                "vision": entry.vision,
            }
            try:
                text: list[str] = []
                async for event in provider.stream_model(_request(), entry.model):
                    if event.type is EventType.TEXT:
                        text.append(event.text)
                answer = "".join(text).strip().replace("\n", " ")[:60]
                item.update(ok=bool(answer), detail=answer or "empty_response")
            except Exception as exc:
                item.update(
                    ok=False,
                    error_type=type(exc).__name__,
                    status_code=getattr(exc, "status_code", None),
                    detail=str(exc)[:180],
                )
            results.append(item)
    return results


async def _probe_vision(router: Any, selected: list[str]) -> list[dict[str, Any]]:
    """Görsel girdiyi yalnız **doğrulanmış** multimodal yuvalarda dener."""
    results: list[dict[str, Any]] = []
    for provider in router.providers:
        if provider.name not in VISION_SLOTS:
            continue
        if selected and provider.name not in selected:
            continue
        entry: dict[str, Any] = {"kind": "vision", "name": provider.name,
                                 "model": getattr(provider, "model", "?")}
        try:
            text: list[str] = []
            async for event in provider.stream(_request(with_image=True)):
                if event.type is EventType.TEXT:
                    text.append(event.text)
            answer = "".join(text).strip().replace("\n", " ")[:60]
            entry.update(ok=bool(answer), detail=answer or "empty_response")
        except Exception as exc:
            entry.update(
                ok=False,
                error_type=type(exc).__name__,
                status_code=getattr(exc, "status_code", None),
                detail=str(exc)[:180],
            )
        results.append(entry)
    return results


async def _probe_web(web_router: Any, selected: list[str]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for provider in web_router.providers:
        if selected and provider.name not in selected:
            continue
        entry: dict[str, Any] = {"kind": "web", "name": provider.name}
        try:
            found = await provider.search("Python FastAPI")
            entry.update(ok=True, results=len(found))
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            entry.update(
                ok=False,
                error_type=type(exc).__name__,
                status_code=status,
                detail=str(exc)[:180],
            )
        results.append(entry)
    return results


async def _probe_route(router: Any) -> dict[str, Any]:
    """Router'ın **gerçek** yolunu dene: yuvalar sağlam ama yönlendirme bozuk olabilir."""
    text: list[str] = []
    started = asyncio.get_running_loop().time()
    try:
        async for event in router.stream(_request()):
            if event.type is EventType.TEXT and event.text:
                text.append(event.text)
        answer = "".join(text).strip().replace("\n", " ")[:80]
        elapsed = (asyncio.get_running_loop().time() - started) * 1000
        return {
            "ok": bool(answer),
            "detail": answer or "empty_response",
            "elapsed_ms": round(elapsed),
        }
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        return {
            "ok": False,
            "error_type": type(exc).__name__,
            "status_code": status,
            "detail": str(exc)[:180],
        }


def _print_human(results: list[dict[str, Any]], status_rows: list[dict[str, Any]],
                  route: dict[str, Any] | None) -> None:
    if status_rows:
        print("DURUM (ağa çıkmadan)")
        for row in status_rows:
            cap = row.get("daily_cap")
            quota = (
                f"günlük {row.get('daily_used')}/{cap}"
                if cap
                else f"günlük {row.get('daily_used')} (tavan yok)"
            )
            print(
                f"  {row.get('name')}: {'hazır' if row.get('available') else 'kapalı'}"
                f" · cooldown {row.get('cooldown_remaining_seconds')} sn"
                f" · rpm {row.get('rpm_limit')} · {quota}"
            )
        print()
    for entry in results:
        label = f"{entry.get('name')}"
        if entry.get("ok"):
            extra = entry.get("detail") or f"{entry.get('results')} sonuç"
            kind = _KIND_LABEL.get(str(entry.get("kind") or ""), "")
            print(f"OK   {label} [{kind}] ({entry.get('model') or '-'}): {extra}")
        else:
            status = entry.get("status_code")
            hint = f" HTTP {status}" if status else ""
            kind = _KIND_LABEL.get(str(entry.get("kind") or ""), "")
            print(
                f"HATA {label} [{kind}] ({entry.get('model') or '-'}): "
                f"{entry.get('error_type') or entry.get('error')}{hint}"
                f" — {entry.get('detail', '')}",
                file=sys.stderr,
            )
    if route is not None:
        state = "OK  " if route.get("ok") else "HATA"
        print(
            f"{state} yönlendirme (model=fleet -> router.stream): "
            f"{route.get('detail')} [{route.get('elapsed_ms', '-')} ms]"
        )


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--status", action="store_true", help="yalnız filo durumu")
    parser.add_argument("--json", action="store_true", help="JSON çıktı")
    parser.add_argument("--group", choices=("llm", "web", "all"), default="all")
    parser.add_argument("--name", action="append", default=[], help="tek yuva (tekrarlanabilir)")
    parser.add_argument("--route", action="store_true", help="router yolunu da dene")
    parser.add_argument("--all", action="store_true",
                        help="PROVIDER_ORDER dışındaki yuvaları da dene")
    parser.add_argument("--catalog", action="store_true",
                        help="her yuvada katalogdaki tüm modelleri dene (kota harcar)")
    parser.add_argument("--vision", action="store_true",
                        help="doğrulanmış multimodal yuvalarda görsel girdiyi dene")
    args = parser.parse_args(argv)

    settings = Settings()
    if args.all:
        # `PROVIDER_ORDER` bir izin listesidir; denetimde tüm yuvalar sıraya girer.
        order = list(settings.provider_order) + [
            name for name in all_slot_names() if name not in settings.provider_order
        ]
        settings = settings.model_copy(update={"provider_order": order,
                                               "fleet_enabled": True})
    router = build_fleet_router(settings, state_dir=settings.state_dir)
    if router is None or not router.providers:
        payload = {"ok": False, "error": "no_llm_provider_configured"}
        print(json.dumps(payload) if args.json else "HATA: yapılandırılmış LLM provider yok",
              file=sys.stderr if not args.json else sys.stdout)
        return 2

    selected = [name.strip().lower() for name in args.name if name.strip()]
    status_rows = _status_rows(router) if (args.status or not selected) else []
    results: list[dict[str, Any]] = []
    route_result: dict[str, Any] | None = None
    failed = 0
    try:
        if not args.status:
            if args.group in ("all", "llm"):
                llm = await _probe_llm(router, selected)
                results.extend(llm)
                failed += sum(1 for item in llm if not item.get("ok"))
            if args.group in ("all", "web"):
                web_router = build_web_search_router(settings)
                if web_router.enabled:
                    try:
                        web = await _probe_web(web_router, selected)
                        results.extend(web)
                        failed += sum(1 for item in web if not item.get("ok"))
                    finally:
                        await web_router.shutdown()
                elif not selected:
                    results.append(
                        {"kind": "web", "name": "web", "ok": True,
                         "detail": "yapılandırılmadı (EXA/TAVILY/SERPER anahtarı yok)"}
                    )
            if args.catalog:
                catalog = await _probe_catalog(router, selected)
                results.extend(catalog)
                failed += sum(1 for item in catalog if not item.get("ok"))
            if args.vision:
                vision = await _probe_vision(router, selected)
                results.extend(vision)
                failed += sum(1 for item in vision if not item.get("ok"))
            if args.route:
                route_result = await _probe_route(router)
                if not route_result.get("ok"):
                    failed += 1
    finally:
        whisper_slots = sum(
            [
                bool(settings.groq_api_key.strip()),
                bool(settings.groq_api_key_2.strip()),
            ]
        )
        await router.shutdown()

    if args.json:
        print(
            json.dumps(
                {
                    "ok": failed == 0,
                    "failed": failed,
                    "whisper_slots": whisper_slots,
                    "status": status_rows,
                    "results": results,
                    "route": route_result,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        _print_human(results, status_rows, route_result)
        print(f"BILGI whisper (/v1/audio/transcriptions): {whisper_slots} Groq yuvası hazır")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
