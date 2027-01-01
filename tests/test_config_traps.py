"""Ayar sözleşmeleri: belgelenen anlam ile kodun davranışı aynı kalmalı.

2027-01-01 kod avında bulunan beş gerçek hata buradaki testlerle kilitlendi.
Hepsinin ortak yanı: **sessiz** başarısızlık — panelde ya da logda izi yoktu,
bu yüzden "API bozuk" sanılıyordu.

1. `FLEET_MAX_ATTEMPTS_PER_REQUEST=0` belgede "0 = sınırsız" ama kod
   `budget == 0` ile hiç denemeden dönüyordu → her istek 503.
2. `PROVIDER_ORDER`daki çıplak/eski adlar (`groq`) `FleetRouter`da sessizce
   eleniyordu → hiç yuva kalmaz, filo ölür.
3. `PROVIDER_ORDER=` (boş) kod varsayılanına düşmeliydi; izinsiz liste olup
   aynı sessiz outage'i üretiyordu.
4. Mükerrer yuva adı sıraya iki kez giriyor: round-robin ağırlığı iki katı,
   panelde iki satır.
5. `FLEET_BUSY_RETRY=3` routera ulaşmadan 2'ye kırpılıyor; `/v1/models?code=`
   filtresi hiç yoktu (kartta alan var, sorgu yutuluyor, 41 kartın tamamı
   dönüyordu).
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import (
    DEFAULT_PROVIDER_ORDER,
    Settings,
    normalize_slot_name,
    unknown_slot_names,
)
from app.main import create_app
from app.providers import build_fleet_router
from app.providers.catalog import MODELS
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest
from tests.conftest import TEST_API_KEY, make_settings


def _request() -> ChatCompletionRequest:
    return ChatCompletionRequest(model="fleet", messages=[{"role": "user", "content": "hi"}])


def _provider(client: httpx.AsyncClient) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        name="groq-1",
        base_url="https://test.invalid",
        api_key="k",
        model="openai/gpt-oss-120b",
        client=client,
    )


def _ok_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]},
            )
        )
    )


# ---------------------------------------------------------------- 1. deneme tavanı
@pytest.mark.asyncio
@pytest.mark.parametrize("max_attempts", [0, 1, 6])
async def test_max_attempts_zero_means_unlimited(max_attempts: int) -> None:
    """`0 = sınırsız` sözleşmesi: sıfır "hiç deneme" olamaz (503 üretirdi)."""
    from app.providers.catalog import BY_ID

    async with _ok_client() as client:
        provider = _provider(client)
        router = FleetRouter([provider], [provider.name], max_attempts_per_request=max_attempts)
        generic = "".join(
            event.text
            for event in [e async for e in router.stream(_request())]
            if event.type.name == "TEXT"
        )
        selected = BY_ID["groq/openai/gpt-oss-120b"]
        catalog = "".join(
            event.text
            for event in [e async for e in router.stream(_request(), selected_model=selected)]
            if event.type.name == "TEXT"
        )
        await router.shutdown()
    assert generic == "OK"
    assert catalog == "OK"


# ---------------------------------------------------------------- 2-4. sıra
def test_legacy_provider_order_names_are_normalized() -> None:
    """2026-12 öncesi `PROVIDER_ORDER=groq,nvidia` filoyu öldürüyordu."""
    settings = Settings(
        _env_file=None,
        groq_api_key="g1",
        groq_api_key_2="g2",
        nvidia_api_key="n1",
        provider_order="groq,nvidia",
    )
    assert settings.provider_order == ["groq-1", "nvidia-1"]
    router = build_fleet_router(settings)
    assert [provider.name for provider in router.providers] == ["groq-1", "nvidia-1"]


def test_blank_provider_order_falls_back_to_code_default() -> None:
    """Panelde boş bırakılan `PROVIDER_ORDER` = ayarlanmamış, izin listesi boş değil."""
    expected = list(DEFAULT_PROVIDER_ORDER)
    assert Settings(_env_file=None, provider_order="").provider_order == expected
    assert Settings(_env_file=None, provider_order="  ,, ").provider_order == expected


def test_duplicate_slot_names_are_counted_once() -> None:
    settings = Settings(
        _env_file=None,
        groq_api_key="g1",
        groq_api_key_2="g2",
        provider_order="groq-1,groq-1,groq-2,groq-1",
    )
    assert settings.provider_order == ["groq-1", "groq-2"]
    router = build_fleet_router(settings)
    assert [provider.name for provider in router.providers] == ["groq-1", "groq-2"]
    assert len(router.snapshot()) == 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("groq", "groq-1"),
        ("GROQ 2", "groq-2"),
        ("groq-2", "groq-2"),
        # Karşılığı olmayan yazım aynen kalır → `unknown_slot_names` raporlar.
        ("zai-9", "zai-9"),
        ("taylo", "taylo"),
        ("exa-1", "exa-1"),  # web arama yuvası: LLM sırası değil, dokunma
    ],
)
def test_slot_name_normalization_boundaries(raw: str, expected: str) -> None:
    assert normalize_slot_name(raw) == expected


def test_unknown_names_are_reported_not_silently_dropped() -> None:
    order = Settings(_env_file=None, provider_order="groq-1,taylo").provider_order
    assert unknown_slot_names(order) == ["taylo"]


def test_readyz_names_the_order_as_the_problem() -> None:
    """Sıra tüm yuvaları düşürüyorsa health bunu `PROVIDER_ORDER`a bağlamalı."""
    settings = Settings(_env_file=None, groq_api_key="g1", provider_order="taylo,ismeth")
    with TestClient(create_app(settings)) as client:
        response = client.get("/readyz")
    assert response.status_code == 503
    assert "fleet_provider_order_excludes_all" in response.json()["issues"]


def test_valid_order_does_not_blame_provider_order() -> None:
    settings = Settings(_env_file=None, groq_api_key="g1", api_keys=["real-key"],
                        provider_order="groq-1")
    with TestClient(create_app(settings)) as client:
        issues = client.get("/readyz").json().get("issues") or []
    assert "fleet_provider_order_excludes_all" not in issues


# ---------------------------------------------------------------- 5. busy + code
def test_busy_retry_setting_reaches_the_router() -> None:
    """Config 0-3 diyor, router 2'ye kırpıyordu: sözleşme uyuşmazlığı."""
    settings = Settings(
        _env_file=None,
        fleet_enabled=True,
        groq_api_key="g",
        provider_order="groq-1",
        fleet_busy_retry=3,
    )
    assert settings.busy_retry() == 3
    assert build_fleet_router(settings)._busy_retry_max == 3


def test_admin_config_exposes_the_fleet_guard_knobs() -> None:
    """Panel kendini anlatmalı: bu üç alan yoksa davranış tahmin ediliyordu."""
    settings = make_settings(
        provider_order="groq-1,taylo", fleet_slot_concurrency="zai-1=1", fleet_busy_retry=2
    )
    with TestClient(create_app(settings)) as client:
        fleet = client.get(
            "/v1/admin/config", headers={"authorization": f"Bearer {TEST_API_KEY}"}
        ).json()["fleet"]
    assert fleet["busy_retry"] == 2
    assert fleet["slot_concurrency"] == {"zai-1": 1}
    assert fleet["provider_order_ignored"] == ["taylo"]


def test_models_code_filter_actually_filters() -> None:
    """`code` kartta vardı ama sorgu parametresi yoktu → `?code=true` hepsini döndürüyordu."""
    settings = Settings(
        _env_file=None,
        auth_disabled=True,
        groq_api_key="g",
        zai_api_key="z",
        nvidia_api_key="n",
        cloudflare_api_key="c",
        cloudflare_account_id="x",
        gemini_api_key="gm",
    )
    with TestClient(create_app(settings)) as client:
        everything = client.get("/v1/models").json()["data"]
        yes = client.get("/v1/models?code=true").json()["data"]
        no = client.get("/v1/models?code=false").json()["data"]
        both = client.get("/v1/models?tier=fast&code=true").json()["data"]

    cards = {model.id: model for model in MODELS}
    # Liste sanal modelleri de taşıyor (`fleet`, `fast`, `code`, ...); yetenek
    # filtresi yalnız katalog kartlarına uygulanır, o yüzden önce onları ayırıyoruz.
    yes = [row for row in yes if row["id"] in cards]
    no = [row for row in no if row["id"] in cards]
    both = [row for row in both if row["id"] in cards]
    assert yes and no
    assert all(bool(cards[row["id"]].code) for row in yes)
    assert not any(bool(cards[row["id"]].code) for row in no)
    # İki yanıt birleşince katalog kartlarını eksiz kapatmalı.
    # Liste yalnız **yapılandırılmış** sağlayıcıların kartlarını taşır; birlik
    # kontrolü o alt kümeye yapılır (katalogun tamamı değil).
    listed = {row["id"] for row in everything if row["id"] in cards}
    assert {row["id"] for row in yes} | {row["id"] for row in no} == listed
    assert all(row["tier"] == "fast" for row in both)
