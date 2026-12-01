from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.errors import APIWrapperError
from app.main import create_app
from app.providers import build_fleet_router, output_cap
from app.providers.base import BaseProvider, ProviderError
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType, StreamEvent
from app.services.completion_service import Admission
from tests.conftest import TEST_API_KEY, make_settings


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
    assert "conversation_id" not in seen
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
    settings = Settings(_env_file=None, provider_order="nvidia,groq")
    assert settings.provider_order == ["nvidia", "groq"]
    assert settings.target_agent_only is True


def test_target_is_reserved_for_agent_labels() -> None:
    app = create_app(make_settings(target_agent_only=True))
    with TestClient(app) as client:
        service = client.app.state.completion_service
        assert service._is_target_traffic(Admission(label="agent")) is False
        assert service._is_target_traffic(Admission(label="autopilot")) is False
        assert service._is_target_traffic(Admission(label="keepalive")) is False
        assert service._is_target_traffic(Admission(label="api")) is False
        assert service._is_target_traffic(Admission(label="ask")) is False
        assert service._is_target_traffic(Admission(label="telegram")) is False


def test_strict_fleet_erases_stale_target_secrets_and_pacing() -> None:
    app = create_app(
        make_settings(
            target_agent_only=True,
            upstream_curl="curl https://old-target.test -H 'cookie: secret=old'",
            upstream_cookie="secret=old",
            recaptcha_static_token="old-captcha",
            upstream_keepalive_interval_seconds=60,
            request_queue_enabled=True,
            request_gap_min_seconds=15,
            request_gap_max_seconds=30,
        )
    )
    settings = app.state.settings
    assert settings.upstream_curl == ""
    assert settings.upstream_cookie == ""
    assert settings.recaptcha_static_token == ""
    assert settings.recaptcha_provider == "noop"
    assert settings.upstream_keepalive_interval_seconds == 0
    assert settings.request_queue_enabled is False
    assert settings.request_gap_min_seconds == settings.request_gap_max_seconds == 0


def test_normal_chat_cannot_fall_back_to_target_when_fleet_is_empty() -> None:
    app = create_app(
        make_settings(target_agent_only=True, fleet_enabled=True, provider_order="groq")
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "hedefe gitme"}],
            },
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "upstream_unavailable"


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
    ]
    assert all(item["configured"] for item in providers)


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
    assert [item["rpm_limit"] for item in router.snapshot()] == [5, 5]


def test_provider_output_cap_respects_smaller_provider_ceiling() -> None:
    """NVIDIA NIM `max_tokens` üst sınırı 4096; ortak 8192 zarfı ona uygulanamaz."""

    settings = Settings(
        _env_file=None,
        fleet_enabled=True,
        provider_order="groq-1,nvidia-1,cloudflare-1,gemini-1",
        groq_api_key="g",
        groq_model="openai/gpt-oss-120b",
        nvidia_api_key="n",
        nvidia_model="meta/llama-3.3-70b-instruct",
        cloudflare_api_key="c",
        cloudflare_account_id="acct",
        cloudflare_model="@cf/zai-org/glm-4.7-flash",
        gemini_api_key="gm",
        gemini_model="gemini-3.8-flash",
        fleet_max_output_tokens=8192,
    )
    router = build_fleet_router(settings)
    assert router is not None
    caps = {
        provider.name: provider.output_cap
        for provider in router.providers
        if isinstance(provider, OpenAICompatProvider)
    }
    assert caps["groq-1"] == 8192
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
