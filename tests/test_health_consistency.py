"""Üç sistem uç noktasının (`/health`, `/readyz`, sohbet) aynı şeyi söylemesi.

`docs/SORUN_TESPIT_2026_12_02.md` **S-05** bulgusunun kilit testleri. Ölçülen
eski davranış: filo hiç yapılandırılmamışken — tek bir tamamlama isteği bile
`503` verirken — `/health` `"status": "ok"` dönüyordu. Panolar yeşil kalıyor,
çağrı sahibi hata alıyordu; yani sistemin *kendini raporlaması* gerçeği
söylemiyordu.

Yeni sözleşme:
- `/health` filo durumunu (`fleet.slot_names`, `fleet.can_answer`) ve
  `/readyz` ile **aynı** eksik listesini (`readiness.issues`) yayınlar; eksik
  varsa `status: "degraded"` ve `can_answer: false`.
- Hedef site yolu açıkken (`TARGET_AGENT_ONLY=false`) filo boş olsa bile
  `can_answer: true` — çünkü istekler hedef siteden cevaplanır.
- Hiçbir durumda anahtar/adres gibi gizli değer sızdırılmaz.
- `/health` teşhis ucudur: HTTP kodu her zaman `200`'dir (alarm `/readyz`).
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator

from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import TEST_API_KEY, make_settings

AUTH = {"authorization": f"Bearer {TEST_API_KEY}"}
MSG = {"role": "user", "content": "selam"}


@contextlib.contextmanager
def _client(**overrides) -> Iterator[TestClient]:
    """Verilen ayarlarla kurulan uygulamanın test istemcisini üretir."""
    settings = make_settings(
        models_file="config/models.yaml",
        request_queue_enabled=False,
        api_keys=["gercek-anahtar", TEST_API_KEY],
        **overrides,
    )
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        yield client


def test_health_admits_it_cannot_answer_when_the_fleet_is_empty() -> None:
    """Boş filo + kapalı hedef site: üç uç nokta da "cevap veremem" der."""
    with _client(target_agent_only=True, fleet_enabled=True) as client:
        health = client.get("/health")
        readyz = client.get("/readyz")
        chat = client.post(
            "/v1/chat/completions", headers=AUTH, json={"model": "fleet", "messages": [MSG]}
        )

    assert health.status_code == 200, "/health bir teşhis ucudur, alarm üretmez"
    body = health.json()
    assert body["status"] == "degraded"
    assert body["can_answer"] is False
    assert body["fleet"]["can_answer"] is False
    assert body["fleet"]["slots"] == 0
    assert body["readiness"]["ready"] is False
    # Aynı eksik kodu hem /health hem /readyz'de: iki ayrı doğruluk kaynağı yok.
    assert "fleet_provider_missing" in body["readiness"]["issues"]
    assert readyz.status_code == 503
    assert "fleet_provider_missing" in readyz.json()["issues"]
    assert chat.status_code == 503


def test_health_stays_ok_when_the_target_site_can_answer() -> None:
    """`TARGET_AGENT_ONLY=false` iken filo boş olsa da istekler cevaplanır."""
    with _client(target_agent_only=False, fleet_enabled=False) as client:
        body = client.get("/health").json()

    assert body["can_answer"] is True
    assert body["fleet"]["slots"] == 0
    assert body["status"] == "ok"


def test_health_reports_the_real_fleet_slots() -> None:
    """Tek hesabı yapılandırılmış filo `/health`'te gerçek yuvasıyla görünür."""
    with _client(
        target_agent_only=True, fleet_enabled=True, groq_api_key_2="gk2", groq_model_2="gm2"
    ) as client:
        body = client.get("/health").json()
        readyz = client.get("/readyz")

    assert body["status"] == "ok"
    assert body["can_answer"] is True
    assert body["fleet"]["enabled"] is True
    assert body["fleet"]["slot_names"] == ["groq-2"]
    assert body["fleet"]["slots"] == 1
    assert body["readiness"]["ready"] is True
    assert readyz.status_code == 200


def test_health_reports_a_disabled_fleet_as_degraded() -> None:
    """`FLEET_ENABLED=false` + kapalı hedef site: cevap yolu yoktur."""
    with _client(target_agent_only=True, fleet_enabled=False, groq_api_key="gk") as client:
        body = client.get("/health").json()

    assert body["status"] == "degraded"
    assert body["can_answer"] is False
    assert "fleet_disabled" in body["readiness"]["issues"]


def test_health_never_leaks_secrets() -> None:
    """Kimlik doğrulamasız uç nokta: anahtarlar gövdede yer alamaz."""
    secrets = {"groq_api_key": "SIZMA-GROQ", "gemini_api_key": "SIZMA-GEMINI"}
    with _client(
        target_agent_only=True,
        fleet_enabled=True,
        groq_model="gm",
        health_expose_upstream=True,
        **secrets,
    ) as client:
        raw = client.get("/health").text

    for value in secrets.values():
        assert value not in raw
    # Yuva adları paylaşılır ama anahtarın kendisi asla.
    assert "groq-1" in json.loads(raw)["fleet"]["slot_names"]


def test_readyz_and_health_agree_across_configurations() -> None:
    """Aynı yapılandırmada iki uç nokta çelişmemeli (matris halinde)."""
    cases = [
        {"target_agent_only": True, "fleet_enabled": True},
        {"target_agent_only": True, "fleet_enabled": False},
        {
            "target_agent_only": True,
            "fleet_enabled": True,
            "groq_api_key": "gk",
            "groq_model": "gm",
        },
        {"target_agent_only": False, "fleet_enabled": True},
        {"target_agent_only": False, "fleet_enabled": False},
        {
            "target_agent_only": False,
            "fleet_enabled": False,
            "target_domain": "example.com",
        },
    ]
    for overrides in cases:
        with _client(**overrides) as client:
            health = client.get("/health").json()
            readyz = client.get("/readyz")

        # Readiness eksikleri iki uçta birebir aynı listeyi taşır.
        assert health["readiness"]["issues"] == (readyz.json().get("issues") or []), overrides
        assert health["readiness"]["ready"] == (readyz.status_code == 200), overrides
