"""Geçici uç yükü (Z.ai 1305) ile hesap kotasının (1302) ayrımı.

Gerçek olay: 2027-01-01 `/testapi` çıktısında 13 yuva cevap verdi, tek hata
`ZAI-1 · glm-4.7-flash · HTTP 429 · code 1305` idi. 1305 Z.ai'nin **platform
yükü** yanıtıdır (docs.z.ai/api-reference/api-code); anahtarımızın kotası değil
(o 1302/1308). Kod öncesi router ikisini ayırt edemiyor, geçici bir yoğunluğu
60 sn'lik kota cezasına çeviriyordu.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.errors import APIWrapperError
from app.main import create_app
from app.providers.base import BaseProvider, ProviderError, is_busy_error
from app.providers.catalog import BY_ID
from app.providers.openai_compat import USER_AGENT, OpenAICompatProvider
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType, StreamEvent
from tests.conftest import TEST_API_KEY, make_settings

#: Z.ai'nin canlı yanıtı (2027-01-01 `/testapi` çıktısından, anahtar süzülmüş hâli).
BUSY_BODY = json.dumps(
    {
        "error": {
            "code": "1305",
            "message": "The service may be temporarily overloaded, please try again later",
        }
    }
)
ACCOUNT_BODY = json.dumps(
    {"error": {"code": "1302", "message": "Rate limit reached for requests"}}
)


def request(model: str = "fleet") -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model=model, messages=[{"role": "user", "content": "Reply with exactly: OK"}]
    )


def busy_response(**kwargs: Any) -> httpx.Response:
    return httpx.Response(429, text=BUSY_BODY, **kwargs)


# ------------------------------------------------------------------ sınıflandırma
def test_provider_error_carries_upstream_code() -> None:
    assert OpenAICompatProvider._error_code_from_body(BUSY_BODY) == "1305"
    assert OpenAICompatProvider._error_code_from_body(ACCOUNT_BODY) == "1302"
    assert OpenAICompatProvider._error_code_from_body("not json") is None
    assert OpenAICompatProvider._error_code_from_body('{"detail":"nope"}') is None
    # Anthropic tarzı: kod yerine `type`.
    assert OpenAICompatProvider._error_code(
        {"error": {"type": "overloaded_error", "message": "Overloaded"}}
    ) == "overloaded_error"


def test_busy_error_is_not_an_account_quota() -> None:
    busy = ProviderError("zai-1", "Provider returned HTTP 429: ...", status_code=429,
                         upstream_code="1305")
    quota = ProviderError("zai-1", "Provider returned HTTP 429: ...", status_code=429,
                          upstream_code="1302")
    ceiling = ProviderError("zai-1", "usage ceiling", status_code=429, upstream_code="1308")
    silent = ProviderError("groq-1", "HTTP 429 overloaded", status_code=429)
    dead_key = ProviderError("groq-1", "invalid api key", status_code=401,
                             upstream_code="1305")
    assert is_busy_error(busy) is True
    # Kota/yasal hatalar "meşgul" sayılmaz: retry aynı hatayı tekrarlar.
    assert is_busy_error(quota) is False
    assert is_busy_error(ceiling) is False
    assert is_busy_error(dead_key) is False
    # Kod yoksa mesajın kendine bakılır (eski gövde biçimleri için).
    assert is_busy_error(silent) is True
    assert is_busy_error(ValueError("boom")) is False


# ------------------------------------------------------------------ uyumlu istemci
@pytest.mark.asyncio
async def test_stream_error_keeps_code_and_sends_user_agent() -> None:
    """Kod hem HTTP gövdesinden hem SSE içinden çıkar; UA da düzgün gönderilir."""
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers.get("user-agent", ""))
        return busy_response()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider(name="zai-1", base_url="https://zai.test/api/paas/v4",
                                       api_key="k", model="glm-4.5-flash", client=client)
        with pytest.raises(ProviderError) as raised:
            _ = [event async for event in provider.stream(request())]
    assert raised.value.upstream_code == "1305"
    assert raised.value.status_code == 429
    assert seen == [USER_AGENT]


@pytest.mark.asyncio
async def test_sse_error_object_keeps_code() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=f"data: {json.dumps({'error': {'code': '1305'}})}\n\n".encode(),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider(name="zai-1", base_url="https://zai.test/v4",
                                       api_key="k", model="m", client=client)
        with pytest.raises(ProviderError) as raised:
            _ = [event async for event in provider.stream(request())]
    assert raised.value.upstream_code == "1305"


# ------------------------------------------------------------------ router davransı
@pytest.mark.asyncio
async def test_busy_error_cools_the_model_not_the_slot() -> None:
    """1305'te yuva ayakta kalır, aynı model bir kez daha denenir."""
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(json.loads(req.content)["model"]))
        return busy_response()

    selected = BY_ID["zai/glm-4.5-flash"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider(name="zai-1", base_url="https://zai.test/v4",
                                       api_key="k", model="glm-4.5-flash", client=client)
        other = OpenAICompatProvider(name="groq-1", base_url="https://groq.test/v1",
                                    api_key="k", model="m", client=client)
        router = FleetRouter([provider, other], ["zai-1", "groq-1"],
                             cooldown_seconds=60.0, busy_retry_seconds=0.01)
        with pytest.raises(APIWrapperError):
            _ = [e async for e in router.stream(request(selected.id), selected_model=selected)]
        rows = {row["name"]: row for row in router.snapshot()}
        cooled_models = dict(router._model_cooldowns)

    # İlk deneme + tek `busy_retry` tekrarı, sonra kardeş Z.ai modelleri.
    assert seen[0] == "glm-4.5-flash"
    assert seen[1] == "glm-4.5-flash"
    assert len(seen) >= 3
    # Yuva cezalandırılmadı: sağlıklı bir yuva 60 sn beklemiyor.
    assert rows["zai-1"]["cooldown_remaining_seconds"] == 0.0
    assert ("zai-1", selected.id) in cooled_models


@pytest.mark.asyncio
async def test_account_quota_still_punishes_the_slot() -> None:
    """1302 = hesap limiti: yuva cooldown'a girer, model rotasyonu işe yaramaz."""
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(json.loads(req.content)["model"]))
        return httpx.Response(429, text=ACCOUNT_BODY)

    selected = BY_ID["zai/glm-4.5-flash"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAICompatProvider(name="zai-1", base_url="https://zai.test/v4",
                                       api_key="k", model="glm-4.5-flash", client=client)
        router = FleetRouter([provider], ["zai-1"], cooldown_seconds=60.0,
                             busy_retry_seconds=0.01)
        with pytest.raises(APIWrapperError):
            _ = [e async for e in router.stream(request(selected.id), selected_model=selected)]
        rows = {row["name"]: row for row in router.snapshot()}

    assert rows["zai-1"]["cooldown_remaining_seconds"] > 0
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_busy_cooldown_is_shorter_than_quota_cooldown() -> None:
    quota = FleetRouter([], [])
    busy = ProviderError("zai-1", "overloaded", status_code=429, upstream_code="1305")
    limit = ProviderError("zai-1", "rate limit", status_code=429, upstream_code="1302")
    assert quota._cooldown_seconds(busy) <= 15.0
    assert quota._cooldown_seconds(limit) >= 60.0


# ------------------------------------------------------------------ yuva eşzamanlılığı
class SlowProvider(BaseProvider):
    """Aynı yuvaya iki eşzamanlı akış girdiğinde sayan sahte sağlayıcı."""

    name = "slow"

    def __init__(self, name: str) -> None:
        self.name = name
        self.active = 0
        self.peak = 0

    async def stream(self, _request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.02)
        try:
            yield StreamEvent(EventType.TEXT, text="ok")
        finally:
            self.active -= 1

    async def shutdown(self) -> None:
        return None


@pytest.mark.asyncio
async def test_slot_concurrency_override_applies_per_slot() -> None:
    zai = SlowProvider("zai-1")
    groq = SlowProvider("groq-1")
    router = FleetRouter(
        [zai, groq],
        ["zai-1", "groq-1"],
        rpm_per_slot=100,
        concurrency_per_slot=3,
        concurrency_limits={"zai-1": 1},
    )
    # `allowed_names` ile her iki yuvaya da aynı anda yük biner.
    for name, slot in (("zai-1", zai), ("groq-1", groq)):
        await asyncio.gather(
            *(
                _drain(router, request(), allowed={name})
                for _ in range(3)
            )
        )
        assert slot.peak == (1 if name == "zai-1" else 3)
    await router.shutdown()


async def _drain(router: FleetRouter, req: ChatCompletionRequest, *, allowed: set[str]) -> None:
    async for _ in router.stream(req, allowed_names=allowed):
        pass


# ------------------------------------------------------------------ config
def test_slot_concurrency_and_busy_retry_are_parsed() -> None:
    settings = Settings(_env_file=None, fleet_slot_concurrency="zai-1=1, zai-2=1, x=, groq-1=o")
    assert settings.slot_concurrency() == {"zai-1": 1, "zai-2": 1}
    assert Settings(_env_file=None).busy_retry() == 1
    assert Settings(_env_file=None, fleet_busy_retry=99).busy_retry() == 3
    assert Settings(_env_file=None, fleet_busy_retry=-4).busy_retry() == 0


# ------------------------------------------------------------------ /testapi paneli
def _probe_row(monkeypatch, provider: OpenAICompatProvider) -> dict[str, Any]:
    """Panelin tek yuva probe'u: `/testapi` çıktısının üretildiği yol.

    `build_fleet_router` bağlanır ki probe ağa çıkmasın; canlı routera dokunmayız.
    """
    from types import SimpleNamespace

    app = create_app(make_settings(provider_order="zai-1"))

    def fake_router(_settings: Settings, **_: Any) -> FleetRouter:
        return FleetRouter([provider], [provider.name])

    monkeypatch.setattr("app.api.v1.admin.build_fleet_router", fake_router)
    with TestClient(app) as client:
        client.app.state.fleet = FleetRouter([], [])
        client.app.state.web_search = SimpleNamespace(providers=[])
        response = client.post(
            "/v1/admin/providers/test",
            params={"name": provider.name},
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
        )
        assert response.status_code == 200, response.text
        return response.json()["results"][0]


def test_probe_retries_busy_slot_and_then_passes(monkeypatch) -> None:
    """Geçici 1305 panelde "ölü API" olarak görünmesin: bir kez daha dene."""
    calls = {"n": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return busy_response()
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"},
                                                     "finish_reason": "stop"}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(name="zai-1", base_url="https://zai.test/v4", api_key="k",
                                   model="glm-4.5-flash", client=client)
    row = _probe_row(monkeypatch, provider)
    assert calls["n"] == 2
    assert row["ok"] is True
    assert row["detail"] == "OK"


def test_probe_labels_unresolved_busy_as_retryable(monkeypatch) -> None:
    """Israrlı 1305: kota değil, uç yükü — panel bunu `retryable` demeli."""
    def handler(_req: httpx.Request) -> httpx.Response:
        return busy_response()

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(name="zai-1", base_url="https://zai.test/v4", api_key="k",
                                   model="glm-4.5-flash", client=client)
    row = _probe_row(monkeypatch, provider)
    assert row["ok"] is False
    assert row["error_type"] == "upstream_busy"
    assert row["upstream_code"] == "1305"
    assert row["retryable"] is True
    assert "key is fine" in row["detail"]


def test_probe_keeps_plain_errors_unclassified(monkeypatch) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=json.dumps({"error": {"code": "1113"}}))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(name="zai-1", base_url="https://zai.test/v4", api_key="k",
                                   model="glm-4.5-flash", client=client)
    row = _probe_row(monkeypatch, provider)
    assert row["ok"] is False
    assert row["error_type"] == "ProviderError"
    assert row["upstream_code"] == "1113"
    assert row["retryable"] is False


def test_build_fleet_router_wires_the_new_knobs() -> None:
    """Ayarlar gerçekten routera ulaşmalı: bağlantı koparsa davranış sessizce eskir."""
    from app.providers import build_fleet_router

    settings = Settings(
        _env_file=None,
        fleet_enabled=True,
        zai_api_key="z1",
        zai_api_key_2="z2",
        groq_api_key="g1",
        provider_order="zai-1,zai-2,groq-1",
        fleet_concurrency_per_slot=3,
        fleet_slot_concurrency="zai-1=1,zai-2=1",
        fleet_busy_retry=1,
    )
    router = build_fleet_router(settings)
    assert router._concurrency_for("zai-1") == 1
    assert router._concurrency_for("groq-1") == 3
    assert router._busy_retry_max == 1
    assert [row["concurrency_limit"] for row in router.snapshot()][:1] == [1]
