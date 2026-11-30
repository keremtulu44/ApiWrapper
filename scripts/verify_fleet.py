#!/usr/bin/env python3
"""Yapılandırılmış ücretsiz provider yuvalarını küçük canlı istekle doğrula.

Secret yazdırmaz. Kullanım: Render Shell veya aynı env'lere sahip yerel kabukta
`python scripts/verify_fleet.py`. Her çağrı az miktarda gerçek kota tüketir.
"""

from __future__ import annotations

import asyncio
import sys

from app.core.config import Settings
from app.providers import build_fleet_router
from app.schemas.openai import ChatCompletionRequest, ChatMessage
from app.schemas.upstream import EventType


async def main() -> int:
    settings = Settings()
    router = build_fleet_router(settings)
    if router is None or not router.providers:
        print("HATA: yapılandırılmış provider yok", file=sys.stderr)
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
            try:
                async for event in provider.stream(request):
                    if event.type is EventType.TEXT:
                        text.append(event.text)
                answer = "".join(text).strip().replace("\n", " ")[:80]
                if not answer:
                    raise RuntimeError("boş yanıt")
                print(f"OK   {provider.name}: {answer}")
            except Exception as exc:  # operatör aracı: bütün yuvaları denemeye devam et
                failed += 1
                status = getattr(exc, "status_code", None)
                print(
                    f"HATA {provider.name}: {type(exc).__name__}"
                    + (f" HTTP {status}" if status else ""),
                    file=sys.stderr,
                )
    finally:
        await router.shutdown()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
