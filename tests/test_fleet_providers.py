from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.errors import APIWrapperError
from app.main import create_app
from app.providers import build_fleet_router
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
    assert "conversation_id" not in seen
    assert [(event.type, event.text) for event in events[:1]] == [(EventType.TEXT, "selam")]
    assert events[-1].finish_reason == "stop"
    assert events[-1].usage["total_tokens"] == 3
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
        assert service._is_target_traffic(Admission(label="agent")) is True
        assert service._is_target_traffic(Admission(label="autopilot")) is False
        assert service._is_target_traffic(Admission(label="keepalive")) is False
        assert service._is_target_traffic(Admission(label="api")) is False
        assert service._is_target_traffic(Admission(label="ask")) is False
        assert service._is_target_traffic(Admission(label="telegram")) is False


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


def test_cloudflare_requires_account_id() -> None:
    settings = Settings(
        _env_file=None,
        fleet_enabled=True,
        provider_order="cloudflare",
        cloudflare_api_key="secret",
        cloudflare_model="@cf/model",
        cloudflare_account_id="",
    )
    router = build_fleet_router(settings)
    assert router is not None
    assert router.enabled is False
