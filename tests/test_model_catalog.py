from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.errors import APIWrapperError
from app.main import create_app
from app.providers.catalog import BY_ID, MODELS
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType


def request(model: str) -> ChatCompletionRequest:
    return ChatCompletionRequest(model=model, messages=[{"role": "user", "content": "Merhaba"}])


def test_catalog_unique_and_excludes_special_models() -> None:
    assert len(BY_ID) == len(MODELS)
    assert all("safety" not in m.model and "whisper" not in m.model for m in MODELS)


def test_models_endpoint_only_lists_configured_provider_catalog() -> None:
    settings = Settings(_env_file=None, groq_api_key="test", auth_disabled=True)
    with TestClient(create_app(settings)) as client:
        ids = {item["id"] for item in client.get("/v1/models").json()["data"]}
        assert "groq/openai/gpt-oss-120b" in ids
        assert "gemini/gemini-3.5-flash-lite" not in ids


@pytest.mark.asyncio
async def test_selected_model_fails_over_and_reports_actual_model() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        model = json.loads(req.content)["model"]
        seen.append(model)
        if model == "openai/gpt-oss-120b":
            return httpx.Response(404, text="missing")
        return httpx.Response(200, json={"choices": [{"message": {"content": "merhaba"},
                                                       "finish_reason": "stop"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = OpenAICompatProvider(name="groq-1", base_url="https://test.invalid", api_key="x",
                                 model="openai/gpt-oss-120b", client=client)
        router = FleetRouter([p], [p.name])
        selected = BY_ID["groq/openai/gpt-oss-120b"]
        events = [e async for e in router.stream(request(selected.id), selected_model=selected)]
    assert seen == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    assert events[0].type == EventType.START
    assert events[0].data["model"] == "groq/openai/gpt-oss-20b"
    assert events[1].text == "merhaba"
    assert p.model == "openai/gpt-oss-120b"


@pytest.mark.asyncio
async def test_rate_limit_skips_other_models_on_same_slot() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content)["model"])
        return httpx.Response(429, headers={"retry-after": "60"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = OpenAICompatProvider(name="groq-1", base_url="https://test.invalid", api_key="x",
                                 model="default", client=client)
        router = FleetRouter([p], [p.name])
        selected = BY_ID["groq/openai/gpt-oss-120b"]
        with pytest.raises(APIWrapperError):
            _ = [e async for e in router.stream(request(selected.id), selected_model=selected)]
    assert seen == ["openai/gpt-oss-120b"]


def test_http_catalog_fallback_nonstream_and_stream() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        model = json.loads(req.content)["model"]
        if model == "openai/gpt-oss-120b":
            return httpx.Response(404, text="missing")
        return httpx.Response(200, json={"choices": [{"message": {"content": "selam"},
                                                       "finish_reason": "stop"}]})

    settings = Settings(_env_file=None, groq_api_key="test", auth_disabled=True,
                        target_agent_only=True, request_queue_enabled=False)
    app = create_app(settings)
    with TestClient(app) as client:
        provider = app.state.fleet.providers[0]
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        body = {"model": "groq/openai/gpt-oss-120b",
                "messages": [{"role": "user", "content": "Merhaba"}]}
        response = client.post("/v1/chat/completions", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["model"] == "groq/openai/gpt-oss-20b"
        assert response.json()["choices"][0]["message"]["content"] == "selam"
        response = client.post("/v1/chat/completions", json={**body, "stream": True})
        assert response.status_code == 200
        assert '"model":"groq/openai/gpt-oss-20b"' in response.text
        assert '"content":"selam"' in response.text


@pytest.mark.asyncio
async def test_partial_stream_does_not_switch_model() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content)["model"])
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(b'data: {"choices":[{"delta":{"content":"ilk"}}]}\n\n'
                     b'data: {broken}\n\n'),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        p = OpenAICompatProvider(name="groq-1", base_url="https://test.invalid", api_key="x",
                                 model="default", client=client)
        router = FleetRouter([p], [p.name])
        selected = BY_ID["groq/openai/gpt-oss-120b"]
        events = []
        with pytest.raises(APIWrapperError):
            async for event in router.stream(request(selected.id), selected_model=selected):
                events.append(event)
    assert [e.text for e in events if e.type == EventType.TEXT] == ["ilk"]
    assert seen == ["openai/gpt-oss-120b"]


def test_fleet_profile_tries_catalog_after_default_model_failure() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        model = json.loads(req.content)["model"]
        seen.append(model)
        if model == "openai/gpt-oss-120b":
            return httpx.Response(404, text="missing")
        return httpx.Response(200, json={"choices": [{"message": {"content": "yedek"},
                                                       "finish_reason": "stop"}]})

    settings = Settings(_env_file=None, groq_api_key="test", auth_disabled=True,
                        target_agent_only=True, request_queue_enabled=False)
    app = create_app(settings)
    with TestClient(app) as client:
        app.state.fleet.providers[0]._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler))
        body = {"model": "fleet", "messages": [{"role": "user", "content": "Selam"}]}
        response = client.post("/v1/chat/completions", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["model"] == "groq/openai/gpt-oss-20b"
        assert response.json()["choices"][0]["message"]["content"] == "yedek"
        assert seen == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
        response = client.post("/v1/chat/completions", json=body)
        assert response.status_code == 200
        assert seen.count("openai/gpt-oss-120b") == 1


@pytest.mark.asyncio
async def test_selected_model_tries_other_account_before_different_model() -> None:
    seen: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        key = req.headers["authorization"]
        model = json.loads(req.content)["model"]
        seen.append((key, model))
        if key == "Bearer first":
            return httpx.Response(404)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"},
                                                       "finish_reason": "stop"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        providers = [
            OpenAICompatProvider(name=f"groq-{i}", base_url="https://test.invalid",
                                 api_key=key, model="default", client=client)
            for i, key in [(1, "first"), (2, "second")]
        ]
        router = FleetRouter(providers, [p.name for p in providers])
        selected = BY_ID["groq/openai/gpt-oss-120b"]
        events = [e async for e in router.stream(request(selected.id), selected_model=selected)]
    assert seen == [("Bearer first", "openai/gpt-oss-120b"),
                    ("Bearer second", "openai/gpt-oss-120b")]
    assert events[0].data["provider"] == "groq-2"
