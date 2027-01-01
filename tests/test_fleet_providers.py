from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import MODEL_FIELDS, Settings, ignored_model_env, slot_names
from app.core.errors import APIWrapperError
from app.main import create_app
from app.providers import build_fleet_router, output_cap
from app.providers.base import BaseProvider, ProviderError
from app.providers.daily_quota import (
    key_fingerprint,
    seconds_until_utc_midnight,
    slot_fingerprint,
)
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType, StreamEvent
from app.services.completion_service import Admission
from tests.conftest import TEST_API_KEY, make_settings


def test_default_models_replace_live_failed_ids() -> None:
    """Kökü kanıtlanmış adı tutar: `/testapi` TimeoutError veren model varsayılan olamaz."""
    settings = Settings(_env_file=None)

    assert settings.nvidia_model == "nvidia/nemotron-3.5-super-vl-120b-a12b"
    assert settings.nvidia_model_2 == "nvidia/nemotron-3-ultra-550b-a55b"
    assert settings.gemini_model == "gemini-helium"
    # `gemini-4-hydrogen` 2027-01-01 `/testapi` çıktısında TimeoutError verdi;
    # aynı anahtarla çalışan ad: `gemini-3.5-flash-lite`.
    assert settings.gemini_model_2 == "gemini-3.5-flash-lite"


def test_fleet_slot_table_and_new_providers_are_registered() -> None:
    """Yeni sağlayıcılar tek tabloda görünür: model alanları ve tavanlar bağlı."""
    from app.core.config import MODEL_FIELDS, PROVIDER_SLOTS
    from app.providers import (
        FLEET_PROVIDER_KEYS,
        FLEET_SLOTS,
        PROVIDER_OUTPUT_CEILING,
        SLOT_BY_NAME,
    )

    assert tuple(SLOT_BY_NAME) == tuple(spec.name for spec in FLEET_SLOTS)
    assert set(PROVIDER_SLOTS) == set(FLEET_PROVIDER_KEYS)
    for provider, slots in PROVIDER_SLOTS.items():
        assert len(slot_names(provider)) == slots
    for spec in FLEET_SLOTS:
        for field in spec.models:
            assert field in MODEL_FIELDS, f"{spec.name}: {field} MODEL_FIELDS dışında"
        assert spec.provider in PROVIDER_OUTPUT_CEILING, spec.provider
        assert spec.key_field in Settings.model_fields
        assert f"{spec.provider}_rpm_per_slot" in Settings.model_fields
        assert f"{spec.provider}_daily_per_slot" in Settings.model_fields


def test_anonymous_slots_stay_closed_without_the_flag() -> None:
    """Kilo/Pollinations varsayılan olarak kapalıdır: operatör izin vermeden trafik yok."""
    from app.providers import FLEET_SLOTS, build_fleet_router

    anonymous = {spec.name for spec in FLEET_SLOTS if spec.anonymous}
    assert anonymous == {"kilo-1", "pollinations-1"}

    names = {p.name for p in build_fleet_router(Settings(_env_file=None)).providers}
    assert names == set()
    off = build_fleet_router(Settings(_env_file=None, fleet_allow_anonymous_slots=False))
    assert not anonymous & {p.name for p in off.providers}
    on = build_fleet_router(Settings(_env_file=None, fleet_allow_anonymous_slots=True))
    assert anonymous <= {p.name for p in on.providers}
    # Anahtarsız yuvalar `Authorization` göndermez.
    for provider in on.providers:
        assert provider.api_key == "" and provider.allow_anonymous


def test_new_provider_models_come_from_code_only() -> None:
    from app.core.config import MODEL_FIELDS

    new_names = (
        "zai_model",
        "zai_model_2",
        "requesty_model",
        "requesty_model_2",
        "cohere_model",
        "kilo_model",
        "pollinations_model",
    )
    for name in new_names:
        assert name in MODEL_FIELDS
    assert "cohere_model_2" not in MODEL_FIELDS


def test_model_names_come_only_from_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Panelde veya `.env`'de kalan eski model adı yuvayı kapanmış modele döndürmemeli."""
    defaults = {name: Settings.model_fields[name].default for name in MODEL_FIELDS}
    for name in MODEL_FIELDS:
        monkeypatch.setenv(name.upper(), "kapanmis/ortam-modeli")
    dotenv = tmp_path / ".env"
    dotenv.write_text("NVIDIA_MODEL=kapanmis/dotenv-modeli\nGROQ_API_KEY=dosyadan\n")
    monkeypatch.setenv("GEMINI_API_KEY", "ortamdan")

    settings = Settings(_env_file=dotenv)

    assert {name: getattr(settings, name) for name in MODEL_FIELDS} == defaults
    # Diğer ayarlar iki kaynaktan da okunmaya devam eder.
    assert settings.groq_api_key == "dosyadan"
    assert settings.gemini_api_key == "ortamdan"
    assert ignored_model_env() == sorted(name.upper() for name in MODEL_FIELDS)


@pytest.mark.asyncio
async def test_groq_requests_fit_the_free_token_limit_and_qwen_hides_reasoning() -> None:
    """Groq ücretsiz katmanı prompt + istenen çıktı > 8.000 ise 413 döndürür."""
    seen: list[dict] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(200, text="data: [DONE]\n\n")

    settings = Settings(
        _env_file=None, groq_api_key="g1", groq_api_key_2="g2", openrouter_api_key="o1"
    )
    router = build_fleet_router(settings)
    assert router is not None
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for provider in router.providers:
            assert isinstance(provider, OpenAICompatProvider)
            provider.attach_client(client)
            _ = [event async for event in provider.stream(request())]
        # Kısa istek olduğu gibi kalır; tavan yalnız üst sınırdır.
        short = request().model_copy(update={"max_tokens": 64})
        _ = [event async for event in router.providers[0].stream(short)]
    await router.shutdown()

    by_model = {body["model"]: body for body in seen[:3]}
    qwen = by_model["qwen/qwen3.8-27b"]
    assert qwen["max_tokens"] == 4096
    assert qwen["reasoning_effort"] == "low"
    assert qwen["reasoning_format"] == "hidden"
    assert seen[3]["max_tokens"] == 64
    caps = {p.name: p.output_cap for p in router.providers}
    assert caps["groq-1"] == caps["groq-2"] == 4096
    # Sınır bütün Groq modellerinde aynı; düşünme ayarı yalnız Qwen'e gider.
    assert by_model["openai/gpt-oss-20b"]["max_tokens"] == 4096
    assert by_model["nvidia/nemotron-3.5-super-vl:free"]["max_tokens"] == 8192
    for model in ("openai/gpt-oss-20b", "nvidia/nemotron-3.5-super-vl:free"):
        assert "reasoning_format" not in by_model[model]
        assert "reasoning_effort" not in by_model[model]


def request() -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model="max",
        messages=[{"role": "user", "content": "merhaba"}],
        temperature=0.2,
    )


@pytest.mark.asyncio
async def test_openai_compat_translates_sse_and_maps_model() -> None:
    seen: dict = {}

    async def handler(req: httpx.Request) -> httpx.Response:
        seen.update(json.loads(req.content))
        body = (
            'data: {"choices":[{"delta":{"content":"selam"},"finish_reason":null}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(
        name="groq",
        base_url="https://groq.test/v1",
        api_key="secret",
        model="free-model",
        client=client,
    )
    events = [event async for event in provider.stream(request())]

    assert seen["model"] == "free-model"
    assert seen["stream"] is True
    assert seen["max_tokens"] == 8192
    assert [(event.type, event.text) for event in events[:1]] == [(EventType.TEXT, "selam")]
    assert events[-1].finish_reason == "stop"
    assert events[-1].usage["total_tokens"] == 3
    await client.aclose()


@pytest.mark.asyncio
async def test_openai_compat_clamps_output_to_shared_fleet_envelope() -> None:
    seen: dict = {}

    async def handler(req: httpx.Request) -> httpx.Response:
        seen.update(json.loads(req.content))
        return httpx.Response(200, text="data: [DONE]\n\n")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(
        name="gemini",
        base_url="https://gemini.test/v1",
        api_key="secret",
        model="model",
        max_output_tokens=8192,
        client=client,
    )
    large = request().model_copy(update={"max_completion_tokens": 50000})
    _ = [event async for event in provider.stream(large)]
    assert seen["max_tokens"] == 8192
    assert "max_completion_tokens" not in seen
    await client.aclose()


@pytest.mark.asyncio
async def test_openai_compat_classifies_failover_statuses() -> None:
    async def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="limit", headers={"retry-after": "12"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(
        name="groq",
        base_url="https://groq.test/v1",
        api_key="secret",
        model="model",
        client=client,
    )
    with pytest.raises(ProviderError) as raised:
        _ = [event async for event in provider.stream(request())]
    assert raised.value.retryable is True
    assert raised.value.retry_after == "12"
    await client.aclose()


class FakeProvider(BaseProvider):
    def __init__(
        self,
        name: str,
        events: list[StreamEvent] | None = None,
        *,
        fail: bool = False,
        fail_after: bool = False,
    ):
        self.name = name
        self.events = events or []
        self.fail = fail
        self.fail_after = fail_after
        self.calls = 0

    async def stream(self, _request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
        self.calls += 1
        if self.fail:
            raise ProviderError(self.name, "temporary", status_code=429)
        for event in self.events:
            yield event
        if self.fail_after:
            raise ProviderError(self.name, "temporary", status_code=500)

    async def shutdown(self) -> None:
        return None


@pytest.mark.asyncio
async def test_router_fails_over_before_first_text() -> None:
    first = FakeProvider("groq", fail=True)
    second = FakeProvider("nvidia", [StreamEvent(EventType.TEXT, text="ok")])
    router = FleetRouter([first, second], ["groq", "nvidia"])

    events = [event async for event in router.stream(request())]
    assert [event.text for event in events] == ["ok"]
    assert first.calls == second.calls == 1


@pytest.mark.asyncio
async def test_router_round_robins_starting_provider() -> None:
    first = FakeProvider("groq", [StreamEvent(EventType.TEXT, text="g")])
    second = FakeProvider("nvidia", [StreamEvent(EventType.TEXT, text="n")])
    router = FleetRouter([first, second], ["groq", "nvidia"])

    one = [event.text async for event in router.stream(request())]
    two = [event.text async for event in router.stream(request())]

    assert one == ["g"]
    assert two == ["n"]
    assert first.calls == second.calls == 1


@pytest.mark.asyncio
async def test_failed_provider_is_skipped_while_cooling_down() -> None:
    failed = FakeProvider("groq", fail=True)
    healthy = FakeProvider("nvidia", [StreamEvent(EventType.TEXT, text="ok")])
    router = FleetRouter([failed, healthy], ["groq", "nvidia"])

    _ = [event async for event in router.stream(request())]
    _ = [event async for event in router.stream(request())]

    assert failed.calls == 1
    assert healthy.calls == 2
    assert router.snapshot()[0]["available"] is False


@pytest.mark.asyncio
async def test_router_fails_over_on_empty_stream() -> None:
    empty = FakeProvider("groq", [])
    healthy = FakeProvider("nvidia", [StreamEvent(EventType.TEXT, text="ok")])
    router = FleetRouter([empty, healthy], ["groq", "nvidia"])

    events = [event async for event in router.stream(request())]

    assert [event.text for event in events] == ["ok"]
    assert empty.calls == healthy.calls == 1


@pytest.mark.asyncio
async def test_router_does_not_mix_answers_after_first_text() -> None:
    first = FakeProvider(
        "groq", [StreamEvent(EventType.TEXT, text="partial")], fail_after=True
    )
    second = FakeProvider("nvidia", [StreamEvent(EventType.TEXT, text="wrong")])
    router = FleetRouter([first, second], ["groq", "nvidia"])

    received: list[str] = []
    with pytest.raises(APIWrapperError):
        async for event in router.stream(request()):
            received.append(event.text)
    assert received == ["partial"]
    assert second.calls == 0


@pytest.mark.asyncio
async def test_router_never_uses_target_as_last_resort() -> None:
    failed = FakeProvider("groq", fail=True)
    router = FleetRouter([failed], ["groq", "target"])

    with pytest.raises(APIWrapperError):
        _ = [event async for event in router.stream(request())]


def test_provider_order_is_parsed_from_environment_shape() -> None:
    settings = Settings(_env_file=None, provider_order="nvidia-1,groq-1")
    assert settings.provider_order == ["nvidia-1", "groq-1"]
    assert settings.fleet_enabled is True


def test_normal_chat_never_bypasses_the_fleet() -> None:
    """Filo boşsa istek yedeğe düşmez: açık 503 `upstream_unavailable` döner."""
    app = create_app(
        make_settings(
            fleet_enabled=True,
            provider_order="groq-1",
            groq_api_key="",
            nvidia_api_key="",
            cloudflare_api_key="",
            gemini_api_key="",
            openrouter_api_key="",
        )
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"model": "test-model", "messages": [{"role": "user", "content": "selam"}]},
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "upstream_unavailable"


def test_admission_labels_are_metadata_only() -> None:
    """Etiketler loglama içindir; yönlendirmeyi değiştirmez."""
    for label in ("api", "ask", "telegram", "probe"):
        admission = Admission(label=label)
        assert admission.label == label
        assert admission.sent is False


def test_admin_provider_status_lists_all_eight_slots() -> None:
    app = create_app(
        make_settings(
            fleet_enabled=True,
            provider_order=(
                "groq-1,nvidia-1,cloudflare-1,gemini-1,"
                "groq-2,nvidia-2,cloudflare-2,gemini-2"
            ),
            groq_api_key="g1",
            groq_api_key_2="g2",
            groq_model="groq-model",
            nvidia_api_key="n1",
            nvidia_api_key_2="n2",
            nvidia_model="nvidia-model",
            cloudflare_api_key="c1",
            cloudflare_account_id="a1",
            cloudflare_api_key_2="c2",
            cloudflare_account_id_2="a2",
            cloudflare_model="@cf/model",
            gemini_api_key="m1",
            gemini_api_key_2="m2",
            gemini_model="gemini-model",
        )
    )
    with TestClient(app) as client:
        response = client.get(
            "/v1/admin/providers",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
        )
    assert response.status_code == 200
    providers = response.json()["providers"]
    assert [item["name"] for item in providers] == [
        "groq-1",
        "nvidia-1",
        "cloudflare-1",
        "gemini-1",
        "groq-2",
        "nvidia-2",
        "cloudflare-2",
        "gemini-2",
        "openrouter-1",
    ]
    assert all(item["configured"] for item in providers)


def test_admin_probe_timeout_is_reachable_and_configurable(monkeypatch) -> None:
    """Yavaş yuva "ölü" değil `probe_timeout` olmalı: 2027-01-01 GEMINI-2 vakası."""

    class SlowProvider(BaseProvider):
        name = "groq-1"
        model = "slow-reasoning-model"
        api_key = "secret"

        async def stream(self, _request: ChatCompletionRequest):
            await asyncio.sleep(2.0)
            yield StreamEvent(EventType.TEXT, text="geç geldi")

        async def shutdown(self) -> None:
            return None

    app = create_app(
        make_settings(provider_order="groq-1", fleet_probe_timeout_seconds=0.5)
    )

    def fake_router(settings: Settings, **_: object) -> FleetRouter:
        return FleetRouter([SlowProvider()], ["groq-1"])

    monkeypatch.setattr("app.api.v1.admin.build_fleet_router", fake_router)
    with TestClient(app) as client:
        results = client.post(
            "/v1/admin/providers/test?group=llm",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
        ).json()["results"]
    # `probed: false` satırları (yapılandırılmamış yuvalar) bilinçli olarak
    # listelenir; zaman aşımı iddiası yalnız denenmiş yuva içindir.
    entry = next(item for item in results if item.get("probed", True))
    assert entry["error_type"] == "probe_timeout"
    assert entry["ok"] is False
    assert entry["reachable"] is True, "zaman aşımı = erişilemez değil, geç cevap"
    assert "FLEET_PROBE_TIMEOUT_SECONDS" in entry["detail"]
    assert entry["model"] == "slow-reasoning-model"


def test_anonymous_slots_do_not_share_one_daily_budget() -> None:
    """Boş anahtar parmak izi her yuvada aynıydı: Kilo sayacı Pollinations'a yazardı."""
    settings = Settings(
        _env_file=None,
        fleet_allow_anonymous_slots=True,
        kilo_daily_per_slot=7,
        pollinations_daily_per_slot=91,
    )
    router = build_fleet_router(settings)
    assert router is not None
    caps = sorted(router.quota.caps.values())
    assert caps == [7, 91], router.quota.caps
    fingerprints = {router._fingerprints[name] for name in ("kilo-1", "pollinations-1")}
    assert len(fingerprints) == 2


def test_admin_provider_probe_tests_each_slot_without_exposing_keys(monkeypatch) -> None:
    from types import SimpleNamespace

    app = create_app(
        make_settings(
            groq_api_key="never-return-this",
            groq_model="model",
            provider_order="groq-1",
        )
    )
    llm = FakeProvider("groq-1", [StreamEvent(EventType.TEXT, text="OK")])
    llm.model = "test-model"
    empty = FakeProvider(
        "cloudflare-1",
        [StreamEvent(EventType.FINISH, finish_reason="length")],
    )
    empty.model = "reasoning-model"

    class FakeSearch:
        name = "exa-1"
        api_key = "search-secret"

        async def search(self, _query: str) -> list[str]:
            return ["result"]

    def test_router(settings: Settings, **_: object) -> FleetRouter:
        assert "groq-2" in settings.provider_order
        assert "cloudflare-1" in settings.provider_order
        return FleetRouter([llm, empty], ["groq-1", "cloudflare-1"])

    monkeypatch.setattr("app.api.v1.admin.build_fleet_router", test_router)
    with TestClient(app) as client:
        app.state.fleet = FleetRouter([llm], ["groq-1"])
        app.state.web_search = SimpleNamespace(providers=[FakeSearch()])
        response = client.post(
            "/v1/admin/providers/test",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["tested"] == 3
        assert data["passed"] == 2
        assert data["reachable"] == 3
        probed = [item for item in data["results"] if item.get("probed", True)]
        assert [item["name"] for item in probed] == ["groq-1", "cloudflare-1", "exa-1"]
        # Yapılandırılmamış yuvalar sessizce düşmüyor: neden yok oldukları yazılı.
        skipped = [item for item in data["results"] if not item.get("probed", True)]
        assert data["skipped"] == len(skipped) > 0
        assert all(item["error_type"] == "not_probed" for item in skipped)
        assert "groq-1" not in {item["name"] for item in skipped}
        assert any(
            "FLEET_ALLOW_ANONYMOUS_SLOTS" in item["detail"] or "tanımlı değil" in item["detail"]
            for item in skipped
        )
        assert data["results"][0]["routed"] is True
        empty_result = data["results"][1]
        assert empty_result["routed"] is False
        assert empty_result["ok"] is False
        assert empty_result["reachable"] is True
        assert empty_result["status_code"] == 200
        assert empty_result["finish_reason"] == "length"
        assert "never-return-this" not in response.text
        assert "search-secret" not in response.text

        selected = client.post(
            "/v1/admin/providers/test",
            params={"group": "llm", "name": "groq-1"},
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
        )
        assert selected.status_code == 200
        assert selected.json()["tested"] == 1
        assert selected.json()["results"][0]["name"] == "groq-1"

        unknown = client.post(
            "/v1/admin/providers/test",
            params={"name": "gemini-2"},
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
        )
        assert unknown.status_code == 400


def test_gemini_builds_two_independent_slots() -> None:
    settings = Settings(
        _env_file=None,
        fleet_enabled=True,
        provider_order="gemini-1,gemini-2",
        gemini_api_key="key-one",
        gemini_api_key_2="key-two",
        gemini_model="gemini-model",
    )
    router = build_fleet_router(settings)
    assert router is not None
    assert [provider.name for provider in router.providers] == ["gemini-1", "gemini-2"]
    assert all(
        provider.base_url
        == "https://generativelanguage.googleapis.com/v1beta/openai"
        for provider in router.providers
        if isinstance(provider, OpenAICompatProvider)
    )
    # Varsayılan dakikalık tavan: Gemini flash-lite 15 RPM'in altında, 10.
    assert [item["rpm_limit"] for item in router.snapshot()] == [10, 10]


def test_provider_output_cap_respects_smaller_provider_ceiling() -> None:
    """NVIDIA NIM `max_tokens` üst sınırı 4096; ortak 8192 zarfı ona uygulanamaz."""

    settings = Settings(
        _env_file=None,
        fleet_enabled=True,
        provider_order="groq-1,nvidia-1,cloudflare-1,gemini-1",
        groq_api_key="g",
        groq_model="openai/gpt-oss-120b",
        nvidia_api_key="n",
        nvidia_model="nvidia/nemotron-3-ultra-550b-a55b",
        cloudflare_api_key="c",
        cloudflare_account_id="acct",
        cloudflare_model="@cf/zai-org/glm-4.7-flash",
        gemini_api_key="gm",
        gemini_model="gemini-3.5-flash-lite",
        fleet_max_output_tokens=8192,
    )
    router = build_fleet_router(settings)
    assert router is not None
    caps = {
        provider.name: provider.output_cap
        for provider in router.providers
        if isinstance(provider, OpenAICompatProvider)
    }
    assert caps["groq-1"] == 4096
    assert caps["nvidia-1"] == 4096
    assert caps["cloudflare-1"] == 8192
    assert caps["gemini-1"] == 8192

    # Ortak zarf sağlayıcı tavanının altına inilirse ortak zarf geçerlidir.
    narrow = settings.model_copy(update={"fleet_max_output_tokens": 2048})
    assert output_cap(narrow, "nvidia") == 2048
    assert output_cap(narrow, "groq") == 2048
    assert output_cap(settings, "bilinmeyen") == 8192


def test_cloudflare_requires_account_id() -> None:
    settings = Settings(
        _env_file=None,
        fleet_enabled=True,
        provider_order="cloudflare-1",
        cloudflare_api_key="secret",
        cloudflare_model="@cf/model",
        cloudflare_account_id="",
    )
    router = build_fleet_router(settings)
    assert router is not None
    assert router.enabled is False


@pytest.mark.asyncio
async def test_router_fails_over_when_provider_returns_404_or_400() -> None:
    """Tek bir sağlayıcı model_not_found (404) veya 400 dönse bile diğer yuvaya geçer."""

    async def bad_404(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "Model not found"}})

    async def bad_400(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "Bad param"}})

    async def ok_200(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=(
                'data: {"choices":[{"delta":{"content":"kurtarildi"},"finish_reason":null}]}\n\n'
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )

    c1 = httpx.AsyncClient(transport=httpx.MockTransport(bad_404))
    c2 = httpx.AsyncClient(transport=httpx.MockTransport(bad_400))
    c3 = httpx.AsyncClient(transport=httpx.MockTransport(ok_200))

    p1 = OpenAICompatProvider(
        name="nvidia-1",
        base_url="https://nvidia.test/v1",
        api_key="k1",
        model="missing-model",
        client=c1,
    )
    p2 = OpenAICompatProvider(
        name="cloudflare-1",
        base_url="https://cf.test/v1",
        api_key="k2",
        model="@cf/model",
        client=c2,
    )
    p3 = OpenAICompatProvider(
        name="groq-1",
        base_url="https://groq.test/v1",
        api_key="k3",
        model="openai/gpt-oss-120b",
        client=c3,
    )
    router = FleetRouter([p1, p2, p3], ["nvidia-1", "cloudflare-1", "groq-1"])
    events = [event async for event in router.stream(request())]
    assert [e.text for e in events if e.type is EventType.TEXT] == ["kurtarildi"]
    snap = {item["name"]: item for item in router.snapshot()}
    assert snap["nvidia-1"]["available"] is False
    assert snap["nvidia-1"]["last_status"] == 404
    assert snap["cloudflare-1"]["last_status"] == 400
    assert snap["groq-1"]["successes"] == 1
    await c1.aclose()
    await c2.aclose()
    await c3.aclose()


@pytest.mark.asyncio
async def test_ask_reports_real_provider_failure_detail_when_all_slots_fail() -> None:
    """Tüm yuvalar çökerse `/v1/ask` bildirimi kör 'HTTP 502' yerine gerçek hatayı yazar."""

    async def bad_404(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text='{"error":"unknown model xyz"}')

    c1 = httpx.AsyncClient(transport=httpx.MockTransport(bad_404))
    p1 = OpenAICompatProvider(
        name="nvidia-1",
        base_url="https://nvidia.test/v1",
        api_key="k1",
        model="bad-model",
        client=c1,
    )
    app = create_app(make_settings(fleet_enabled=True))
    alerts: list[str] = []

    class FakeAlerter:
        def policy_for(self, _scope: str = ""):
            class P:
                class S:
                    active_key = None

                state = S()

            return P()

        async def notify(self, result) -> None:
            alerts.append("\n".join(result.details))

        async def notify_event(self, _key: str, text: str) -> None:
            alerts.append(text)

    with TestClient(app) as client:
        app.state.completion_service.fleet = FleetRouter([p1], ["nvidia-1"])
        app.state.alerter = FakeAlerter()
        resp = client.post(
            "/v1/ask",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"prompt": "selam"},
        )
        assert resp.status_code == 200
        assert '"status":"problem"' in resp.text

    assert alerts
    assert "nvidia-1" in alerts[0]
    assert "HTTP 404" in alerts[0]
    await c1.aclose()


@pytest.mark.asyncio
async def test_openai_compat_minimal_retry_and_json_fallback() -> None:
    """400 alan istek yalın gövdeyle yeniden denenir ve düz JSON yanıtı da çözülür."""
    seen_payloads: list[dict] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen_payloads.append(body)
        if "temperature" in body:
            return httpx.Response(400, json={"error": {"message": "unsupported temperature"}})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "json-yanit"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatProvider(
        name="cloudflare-1",
        base_url="https://cf.test/v1",
        api_key="k",
        model="@cf/zai-org/glm-4.7-flash",
        client=client,
    )
    req = ChatCompletionRequest(
        model="fleet",
        messages=[{"role": "developer", "content": "sistem"}, {"role": "user", "content": "hi"}],
        temperature=0.7,
    )
    events = [e async for e in provider.stream(req)]
    assert [e.text for e in events if e.type is EventType.TEXT] == ["json-yanit"]
    assert len(seen_payloads) == 2
    assert "temperature" in seen_payloads[0]
    assert "temperature" not in seen_payloads[1]
    assert seen_payloads[1]["messages"][0]["role"] == "system"
    await client.aclose()


@pytest.mark.asyncio
async def test_router_last_resort_never_drops_request_when_all_cooling_down() -> None:
    """Tüm yuvalar cooldown'da olsa bile son çare olarak dışarıya istek çıkar."""

    class FlakyProvider(BaseProvider):
        def __init__(self, name: str, fail_first: int) -> None:
            self.name = name
            self.fail_first = fail_first
            self.calls = 0

        async def stream(self, _request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
            self.calls += 1
            if self.calls <= self.fail_first:
                raise ProviderError(self.name, "temporary 503", status_code=503, retryable=True)
            yield StreamEvent(EventType.TEXT, text=f"ok:{self.name}")
            yield StreamEvent(EventType.FINISH, finish_reason="stop")

        async def shutdown(self) -> None:
            return None

    p1 = FlakyProvider("groq-1", fail_first=1)
    p2 = FlakyProvider("nvidia-1", fail_first=1)
    router = FleetRouter([p1, p2], ["groq-1", "nvidia-1"])

    with pytest.raises(APIWrapperError):
        _ = [e async for e in router.stream(request())]
    assert p1.calls == 1 and p2.calls == 1

    # İkisi de cooldown'da olmasına rağmen ikinci istek içeride düşmez, dışarı çıkar.
    events = [e async for e in router.stream(request())]
    assert [e.text for e in events if e.type is EventType.TEXT] in [["ok:groq-1"], ["ok:nvidia-1"]]


# ===== B12: günlük kota, eşzamanlılık, paylaşılan havuz ====================


@pytest.mark.asyncio
async def test_daily_cap_raises_429_with_retry_after_midnight() -> None:
    """Günlük tavan dolduğunda 502 değil, gece yarısını gösteren 429 dönmeli."""
    provider = FakeProvider("groq", [StreamEvent(EventType.TEXT, text="ok")])
    router = FleetRouter(
        [provider],
        ["groq"],
        # Boş anahtarlı yuvanın kota kimliği sağlayıcı bazlıdır (2027-01-01).
        daily_caps={slot_fingerprint(provider): 1},
    )
    router.quota.record(router._fingerprints["groq"], tokens=1)

    with pytest.raises(APIWrapperError) as excinfo:
        async for _ in router.stream(request()):
            pass

    error = excinfo.value
    assert error.status_code == 429
    assert error.code == "upstream_quota_reached"
    assert abs(int(error.headers["retry-after"]) - int(seconds_until_utc_midnight())) <= 2
    assert provider.calls == 0
    await router.shutdown()


@pytest.mark.asyncio
async def test_daily_ledger_survives_restart(tmp_path) -> None:
    """Defter diske yazılınca yeni süreç günlük tavanı hatırlamalı (B8)."""
    from app.providers.daily_quota import DailyQuotaLedger

    path = tmp_path / "fleet_quota.json"
    first = DailyQuotaLedger(caps={"abc123": 2}, state_file=path, save_interval=0)
    first.record("abc123", tokens=10)
    first.record("abc123", tokens=5)
    assert first.exhausted("abc123") is True
    first.save()
    assert path.exists()

    second = DailyQuotaLedger(caps={"abc123": 2}, state_file=path)
    assert second.remaining("abc123") == 0
    assert second.exhausted("abc123") is True
    assert second.snapshot("abc123")["daily_tokens"] == 15


@pytest.mark.asyncio
async def test_daily_ledger_ignores_previous_day(tmp_path) -> None:
    """Yeni UTC günü sayacı sıfırlar; dünkü tüketim bugünü kilitlemez."""
    path = tmp_path / "fleet_quota.json"
    path.write_text(
        json.dumps(
            {
                "day": "2000-01-01",
                "slots": {"abc123": {"used": 99, "tokens": 1234}},
            }
        ),
        encoding="utf-8",
    )
    from app.providers.daily_quota import DailyQuotaLedger

    ledger = DailyQuotaLedger(caps={"abc123": 5}, state_file=path)
    assert ledger.remaining("abc123") == 5
    assert ledger.exhausted("abc123") is False


def test_slot_fingerprint_separates_keyless_providers() -> None:
    """Anahtarsız yuvaların kotası sağlayıcıya göre bölünür, çamura batmaz."""
    from app.providers.daily_quota import slot_fingerprint

    class _Slot:
        def __init__(self, name: str, api_key: str = "") -> None:
            self.name = name
            self.api_key = api_key

    kilo = _Slot("kilo-1")
    pollinations = _Slot("pollinations-1")
    assert slot_fingerprint(kilo) != slot_fingerprint(pollinations)
    # Aynı anahtarı paylaşan iki yuva ise TEK sayaç kullanır (sağlayıcı da sayar).
    a, b = _Slot("groq-1", "gsk_same"), _Slot("groq-2", "gsk_same")
    assert slot_fingerprint(a) == slot_fingerprint(b)
    # Farklı sağlayıcı, aynı (yanlışlıkla paylaşılan) anahtar: yine tek kimlik.
    assert slot_fingerprint(_Slot("zai-1", "k")) == slot_fingerprint(_Slot("kilo-1", "k"))
    assert "gsk_same" not in slot_fingerprint(a)


@pytest.mark.asyncio
async def test_key_fingerprint_never_leaks_the_key() -> None:

    fingerprint = key_fingerprint("gsk_super_secret_value")
    assert fingerprint.startswith("k_")
    assert "secret" not in fingerprint
    assert fingerprint == key_fingerprint("gsk_super_secret_value")
    assert fingerprint != key_fingerprint("gsk_other")


@pytest.mark.asyncio
async def test_concurrency_per_slot_serialises_same_slot() -> None:
    """`FLEET_CONCURRENCY_PER_SLOT=1` aynı yuvaya eşzamanlı akış bırakmamalı."""
    active = 0
    peak = 0

    class SlowProvider(FakeProvider):
        async def stream(self, _request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            try:
                yield StreamEvent(EventType.TEXT, text="ok")
            finally:
                active -= 1

    provider = SlowProvider("groq")
    router = FleetRouter([provider], ["groq"], concurrency_per_slot=1)

    async def consume() -> None:
        async for _ in router.stream(request()):
            pass

    await asyncio.gather(*(consume() for _ in range(4)))
    assert peak == 1
    await router.shutdown()


@pytest.mark.asyncio
async def test_shared_pool_client_is_closed_by_router() -> None:
    """Ortak HTTP havuzu yuvalara verilir ve router kapanışında kapatılır (B2)."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    provider = OpenAICompatProvider(
        name="groq-1",
        base_url="https://groq.test/v1",
        api_key="secret",
        model="m",
        client=client,
    )
    router = FleetRouter([provider], ["groq-1"], shared_client=client)
    await router.shutdown()
    assert client.is_closed is True
    # İkinci kapanış hata vermemeli.
    await router.shutdown()


@pytest.mark.asyncio
async def test_dead_slot_is_skipped_instead_of_repeating_401() -> None:
    """401 almış yuva son çare olarak tekrar denenmez."""

    class Unauth(FakeProvider):
        async def stream(self, _request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
            self.calls += 1
            raise ProviderError(self.name, "bad key", status_code=401)
            yield StreamEvent(EventType.TEXT, text="unreachable")

    provider = Unauth("groq")
    router = FleetRouter([provider], ["groq"], cooldown_seconds=300)
    for _ in range(2):
        with pytest.raises(APIWrapperError):
            async for _ in router.stream(request()):
                pass
    # İkinci istek 401'i tekrarlamak yerine kapasite hatası döndü.
    assert provider.calls == 1
    await router.shutdown()


def test_dry_run_provider_test_does_not_spend_quota() -> None:
    """/v1/admin/providers/test?dry_run=true ağa çıkmadan yapılandırmayı döner."""
    app = create_app(make_settings())
    with TestClient(app) as client:
        response = client.post(
            "/v1/admin/providers/test",
            params={"dry_run": "true"},
            headers={"Authorization": f"Bearer {TEST_API_KEY}"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["dry_run"] is True
    assert body["probed"] is False
    assert all(item["kind"] in {"llm", "web"} for item in body["results"])


# ===== Canlı denemede bulunan iki hata (2026-12-12) ========================


@pytest.mark.asyncio
async def test_empty_stream_provider_is_quarantined_after_threshold() -> None:
    """HTTP 200 + boş akış dönen yuva gün içinde sınırsız denenmemeli.

    Canlı denemede reasoning modeli `max_tokens` ile kesildiğinde yuva HTTP 200
    ve boş akış döndürüyordu; katalog her modeli tekrar denediği için tek istek
    24 upstream çağrısına çıkıyordu.
    """
    empty = FakeProvider("groq")  # hiç event yok → boş akış
    router = FleetRouter([empty], ["groq"], daily_caps={slot_fingerprint(empty): 0})

    for _ in range(4):
        with pytest.raises(APIWrapperError):
            async for _ in router.stream(request(), catalog_fallback=True):
                pass

    # Tek yuva + tek model sınıfı: ilk istek yuvayı boş akışla işaretler,
    # sonraki istekler karantina yüzünden sağlayıcıyı hiç dövmez.
    threshold = FleetRouter.EMPTY_ATTEMPTS_BEFORE_QUARANTINE
    calls = empty.calls
    state = router._states["groq"]
    assert state.empty_today >= 1
    assert calls < threshold, "boş akış hemen karantinaya alınmalı"
    with pytest.raises(APIWrapperError):
        async for _ in router.stream(request(), catalog_fallback=True):
            pass
    assert empty.calls == calls, "karantinadaki yuva yeniden denenmemeli"


@pytest.mark.asyncio
async def test_all_slots_busy_returns_429_with_retry_after_not_502() -> None:
    """Tüm yuvalar cooldown'dayken 502 değil 429 + retry-after dönmeli."""
    # 429 (retry-after yok) → 60 sn cooldown; ikinci istek cooldown içinde gelir.
    failing = FakeProvider("groq", fail=True)
    router = FleetRouter([failing], ["groq"])

    with pytest.raises(APIWrapperError):
        async for _ in router.stream(request()):
            pass
    with pytest.raises(APIWrapperError) as excinfo:
        async for _ in router.stream(request()):
            pass

    error = excinfo.value
    assert error.status_code == 429
    assert error.code == "upstream_rate_limited"
    assert int(error.headers["retry-after"]) > 0
    # Yuva 60 sn cooldown'da; ikinci istek onu tekrar denememeli (1 çağrı kalır).
    assert failing.calls == 1


@pytest.mark.asyncio
async def test_sustained_upstream_failure_stays_502() -> None:
    """Gerçek upstream arızası (500) 429'a yorumlanmamalı."""
    boom = FakeProvider("groq", fail=True)

    class Boom(FakeProvider):
        async def stream(self, _request):
            self.calls += 1
            raise ProviderError(self.name, "upstream exploded", status_code=500)
            yield  # pragma: no cover

    boom = Boom("groq")
    router = FleetRouter([boom], ["groq"], cooldown_seconds=0.01)
    with pytest.raises(APIWrapperError) as excinfo:
        async for _ in router.stream(request()):
            pass
    assert excinfo.value.status_code == 502


@pytest.mark.asyncio
async def test_one_request_never_exceeds_attempt_budget() -> None:
    """Tek istemci isteği sınırlı sayıda upstream denemesi yapmalı.

    Canlı denemede ölçüldü: tüm yuvalar bozukken tek istek 26 upstream çağrısı
    yapıyordu (16 model × yuva). Bu, dakikalık kotayı tek istekte yakıyordu.
    """
    providers = [FakeProvider(f"groq-{i}", fail=True) for i in (1, 2)]
    router = FleetRouter(
        providers,
        ["groq-1", "groq-2"],
        max_attempts_per_request=4,
        cooldown_seconds=0.001,
    )

    with pytest.raises(APIWrapperError):
        async for _ in router.stream(request(), catalog_fallback=True):
            pass

    total_calls = sum(p.calls for p in providers)
    assert total_calls <= 4, f"bütçe aşıldı: {total_calls} çağrı"


@pytest.mark.asyncio
async def test_provider_error_never_echoes_our_api_key() -> None:
    """Sağlayıcı anahtarı hata gövdesinde yansıtsa bile API/log metnine sızmamalı.

    Genel kontrolde bulundu: 401 gövdesi isteğin `Authorization` başlığını
    yankıladığında anahtar `ProviderError` metnine, oradan 502 yanıtına ve
    JSON loglara düz metin olarak gidiyordu.
    """
    secret = "gsk_" + "Z" * 28

    async def echo_401(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": f"invalid key {secret}"}})

    async def echo_200(_req: httpx.Request) -> httpx.Response:
        # HTTP 200 gövdesinde hata nesnesi (bazı sağlayıcılar böyle davranır)
        return httpx.Response(
            200,
            json={"error": {"message": f"quota for {secret}"}},
            headers={"content-type": "application/json"},
        )

    for handler in (echo_401, echo_200):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        provider = OpenAICompatProvider(
            name="groq-1", base_url="https://groq.test/v1",
            api_key=secret, model="m", client=client,
        )
        with pytest.raises(ProviderError) as excinfo:
            async for _ in provider.stream(request()):
                pass
        assert secret not in str(excinfo.value), "anahtar hata metnine sızdı"
        assert "[redacted]" in str(excinfo.value)
        await client.aclose()
