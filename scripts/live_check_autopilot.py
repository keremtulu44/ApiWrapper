#!/usr/bin/env python3
"""Canlı Otopilot doğrulama betiği (Max'sız yerel mod).

Ayağa kalkmış bir ApiWrapper örneğine **gerçek HTTP** ile bağlanıp şunları
doğrular:

1. `/readyz` durumu (bilgi amaçlı; sağlayıcı anahtarı olmayan ortamda 503 normal),
2. Açık API şemasında (`/openapi.json`) otopilot isteğinde **Max alanı kalmadığı**
   (`max_mode`, `max_base_url`, `max_api_key`, `max_endpoint_mode`),
3. Bildirim profili ucu (`/v1/autopilot/notifications`),
4. (isteğe bağlı) gerçek bir koşu: `decision_mode=local` ile açıldığı, ağ hatasında
   `failed` değil `stopped` + `/devam` olduğu.

Kullanım::

    python scripts/live_check_autopilot.py \
        --base-url http://127.0.0.1:8099 --api-key sk-... \
        --agent-curl-file agent_curl.txt --start-run

Çıkış kodu: tüm kontroller geçtiyse 0, aksi hâlde 1.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_LEGACY_FIELDS = ("max_mode", "max_base_url", "max_api_key", "max_endpoint_mode")


def _call(
    base_url: str,
    path: str,
    *,
    api_key: str = "",
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(f"{base_url.rstrip('/')}{path}", data=data, method=method)
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:  # 4xx/5xx gövdesi de raporlanır
        try:
            payload = json.loads(exc.read() or b"{}")
        except json.JSONDecodeError:
            payload = {}
        return exc.code, payload


def _report(results: list[tuple[bool, str, str]]) -> int:
    for ok, title, detail in results:
        print(f"{'✅' if ok else '❌'} {title}" + (f"\n   {detail}" if detail else ""))
    failed = [r for r in results if not r[0]]
    print(f"\nSonuç: {len(results) - len(failed)}/{len(results)} kontrol geçti.")
    return 0 if not failed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--api-key", default="", help="API_KEYS anahtarı")
    parser.add_argument(
        "--agent-curl-file",
        default="",
        help="Agent Mode cURL dosyası (verilirse koşu başlatma testi de yapılır)",
    )
    parser.add_argument(
        "--start-run",
        action="store_true",
        help="Gerçek bir koşu açıp yerel mod + dayanıklılık davranışını doğrula",
    )
    parser.add_argument("--wait-seconds", type=float, default=8.0)
    args = parser.parse_args(argv)

    results: list[tuple[bool, str, str]] = []

    status, ready = _call(args.base_url, "/readyz")
    results.append(
        (
            status in {200, 503},
            f"/readyz yanıt veriyor (HTTP {status})",
            json.dumps(ready, ensure_ascii=False)[:200],
        )
    )

    status, spec = _call(args.base_url, "/openapi.json")
    schema = (
        spec.get("components", {}).get("schemas", {}).get("StartAutopilotRequest", {})
        if status == 200
        else {}
    )
    fields = set(schema.get("properties", {}))
    leftovers = [name for name in _LEGACY_FIELDS if name in fields]
    results.append(
        (
            status == 200 and not leftovers,
            "Otopilot isteğinde Max alanı yok",
            f"kalan alanlar: {leftovers}" if leftovers else f"{len(fields)} alan",
        )
    )

    status, profile = _call(
        args.base_url, "/v1/autopilot/notifications", api_key=args.api_key
    )
    results.append(
        (
            status == 200,
            f"Bildirim profili ucu (HTTP {status})",
            json.dumps(profile, ensure_ascii=False)[:200],
        )
    )

    curl_text = ""
    if args.agent_curl_file:
        curl_text = Path(args.agent_curl_file).read_text(encoding="utf-8-sig").strip()

    if args.start_run and curl_text:
        status, started = _call(
            args.base_url,
            "/v1/autopilot/runs",
            api_key=args.api_key,
            method="POST",
            body={
                "project_idea": "Canlı doğrulama: Max'sız koşu",
                "agent_curl": curl_text,
                "duration_hours": 2,
            },
        )
        run_id = str(started.get("run_id") or "")
        results.append(
            (status == 200 and bool(run_id), f"Koşu açıldı (HTTP {status})", run_id)
        )
        if run_id:
            time.sleep(max(0.0, args.wait_seconds))
            _, detail = _call(
                args.base_url, f"/v1/autopilot/runs/{run_id}", api_key=args.api_key
            )
            mode = detail.get("decision_mode")
            results.append(
                (
                    mode == "local",
                    "Koşu yerel karar motorunda",
                    f"decision_mode={mode} · durum={detail.get('status')}",
                )
            )
            status_now = str(detail.get("status") or "")
            results.append(
                (
                    status_now != "failed",
                    "Basit hata koşuyu 'failed' yapmıyor",
                    f"durum={status_now} · neden={detail.get('stop_reason') or '-'}",
                )
            )
            _call(
                args.base_url,
                f"/v1/autopilot/runs/{run_id}/stop?force=true",
                api_key=args.api_key,
                method="POST",
            )

    return _report(results)


if __name__ == "__main__":
    sys.exit(main())
