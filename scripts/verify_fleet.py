#!/usr/bin/env python3
"""Yapılandırılmış ücretsiz LLM, web arama ve Whisper yuvalarını canlı doğrula.

Secret yazdırmaz. Kullanım: Render Shell veya aynı env'lere sahip yerel kabukta
`python scripts/verify_fleet.py`. Her çağrı az miktarda gerçek kota tüketir.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# Allow the documented `python scripts/verify_fleet.py` invocation directly
# from a source checkout, without requiring an editable package install.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.config import Settings  # noqa: E402
from app.providers import build_fleet_router  # noqa: E402
from app.schemas.openai import ChatCompletionRequest, ChatMessage  # noqa: E402
from app.schemas.upstream import EventType  # noqa: E402
from app.services.web_search import build_web_search_router  # noqa: E402


async def main() -> int:
    settings = Settings()
    router = build_fleet_router(settings)
    if router is None or not router.providers:
        print("HATA: yapılandırılmış LLM provider yok", file=sys.stderr)
        return 2

    request = ChatCompletionRequest(
        model="fleet",
        messages=[ChatMessage(role="user", content="Reply with exactly: OK")],
        stream=True,
        max_tokens=8,
        temperature=0,
    )
    failed = 0
    try:
        for provider in router.providers:
            text: list[str] = []
            model_name = getattr(provider, "model", "?")
            try:
                async for event in provider.stream(request):
                    if event.type is EventType.TEXT:
                        text.append(event.text)
                answer = "".join(text).strip().replace("\n", " ")[:80]
                if not answer:
                    raise RuntimeError("boş yanıt")
                print(f"OK   {provider.name} ({model_name}): {answer}")
            except Exception as exc:  # operatör aracı: bütün yuvaları denemeye devam et
                failed += 1
                status = getattr(exc, "status_code", None)
                print(
                    f"HATA {provider.name} ({model_name}): {type(exc).__name__}"
                    + (f" HTTP {status}" if status else "")
                    + f" — {str(exc)[:180]}",
                    file=sys.stderr,
                )
    finally:
        await router.shutdown()

    web_router = build_web_search_router(settings)
    if web_router.enabled:
        try:
            for search_provider in web_router.providers:
                try:
                    results = await search_provider.search("Python FastAPI")
                    print(f"OK   web:{search_provider.name}: {len(results)} sonuç")
                except Exception as exc:
                    failed += 1
                    status = getattr(exc, "status_code", None)
                    print(
                        f"HATA web:{search_provider.name}: {type(exc).__name__}"
                        + (f" HTTP {status}" if status else "")
                        + f" — {str(exc)[:180]}",
                        file=sys.stderr,
                    )
        finally:
            await web_router.shutdown()
    else:
        print("BILGI web arama: yapılandırılmadı (EXA/TAVILY/SERPER anahtarı yok)")

    whisper_slots = sum(
        [
            bool(settings.groq_api_key.strip()),
            bool(settings.groq_api_key_2.strip()),
        ]
    )
    print(f"BILGI whisper (/v1/audio/transcriptions): {whisper_slots} Groq yuvası hazır")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
