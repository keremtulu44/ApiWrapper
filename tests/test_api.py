"""Uçtan uca API testleri (sağlayıcı filosu `respx` ile mock'lanır)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import completion_service as completion_service_module
from tests.conftest import (
    PROVIDER_URL_REGEX,
    TEST_API_KEY,
    make_settings,
    sse_stream,
)


def fleet_route(router=respx):
    """Bütün sağlayıcı yuvalarının sohbet ucu (OpenAI-uyumlu)."""
    return router.post(url__regex=PROVIDER_URL_REGEX)


# ------------------------------------------------------------------ system
def test_health_is_public(client):
    response = client.get("/health", headers={"Authorization": ""})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["fleet"]["enabled"] is True
    assert body["fleet"]["configured_providers"] >= 1


def test_metrics_endpoint(client):
    client.get("/health")
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "apiwrapper_requests_total" in response.text


def test_request_id_header_echoed(client):
    response = client.get("/health", headers={"x-request-id": "my-id"})
    assert response.headers["x-request-id"] == "my-id"


# -------------------------------------------------------------------- auth
def test_missing_api_key_rejected(client):
    response = client.get("/v1/models", headers={"Authorization": ""})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "missing_api_key"


def test_wrong_api_key_rejected(client):
    response = client.get("/v1/models", headers={"Authorization": "Bearer nope"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


# ------------------------------------------------------------------ models
def test_list_models(client):
    response = client.get("/v1/models")
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"
    ids = {m["id"] for m in body["data"]}
    assert {"test-model", "second-model"} <= ids


def test_retrieve_model_by_alias(client):
    response = client.get("/v1/models/alias-model")
    assert response.status_code == 200
    assert response.json()["id"] == "test-model"


def test_unknown_model_returns_404(client):
    response = client.post(
        "/v1/chat/completions",
        json={"model": "ghost", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


def test_unprefixed_openai_routes_are_aliased(client):
    """OpenAI SDK base_url '/v1' olmadan verilirse /chat/completions 404 olmamalı."""
    models = client.get("/models")
    assert models.status_code == 200
    assert {"test-model", "second-model"} <= {m["id"] for m in models.json()["data"]}

    missing = client.post(
        "/chat/completions",
        json={"model": "ghost", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "model_not_found"


def test_unknown_local_route_has_helpful_404(client):
    response = client.get("/v1/this-does-not-exist")
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert "/v1/chat/completions" in error["message"]


# ------------------------------------------------------------- completions
@respx.mock
def test_non_streaming_completion(client):
    route = fleet_route().mock(
        return_value=httpx.Response(200, content=sse_stream("Merhaba", " dünya"))
    )
    response = client.post(
        "/v1/chat/completions",
        json={"model": "test-model", "messages": [{"role": "user", "content": "selam"}]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "Merhaba dünya"
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"]["prompt_tokens"] > 0
    assert body["usage"]["completion_tokens"] > 0
    assert body["model"] == "test-model"

    sent = json.loads(route.calls[0].request.content.decode())
    assert sent["messages"][-1] == {"role": "user", "content": "selam"}
    assert sent["stream"] is True
    assert route.calls[0].request.headers["authorization"].startswith("Bearer ")


@respx.mock
def test_provider_sees_a_single_system_message(client):
    route = fleet_route().mock(return_value=httpx.Response(200, content=sse_stream("ok")))
    client.post(
        "/v1/chat/completions",
        json={
            "model": "test-model",
            "messages": [
                {"role": "system", "content": "Kısa cevap ver."},
                {"role": "system", "content": "Türkçe yaz."},
                {"role": "user", "content": "selam"},
            ],
        },
    )
    sent = json.loads(route.calls[0].request.content.decode())
    assert [m["role"] for m in sent["messages"]] == ["system", "user"]
    assert sent["messages"][0]["content"] == "Kısa cevap ver.\n\nTürkçe yaz."


@respx.mock
def test_reasoning_deltas_are_not_returned_as_content(client):
    """Düşünme modelleri: `reasoning` alanı yanıta sızmaz."""
    payload = (
        'data: {"choices":[{"index":0,"delta":{"reasoning":"iç düşünce"}}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{"content":"cevap burada"}}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
        "data: [DONE]\n\n"
    )
    fleet_route().mock(return_value=httpx.Response(200, content=payload.encode()))
    response = client.post(
        "/v1/chat/completions",
        json={"model": "test-model", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 200
    content = response.json()["choices"][0]["message"]["content"]
    assert content == "cevap burada"
    assert "düşünce" not in content


@respx.mock
def test_streaming_completion_sse_shape(client):
    fleet_route().mock(return_value=httpx.Response(200, content=sse_stream("Bir", " iki")))
    with client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": "test-model",
            "stream": True,
            "messages": [{"role": "user", "content": "say"}],
        },
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        raw = "".join(response.iter_text())

    payloads = [
        line[len("data: "):] for line in raw.splitlines() if line.startswith("data: ")
    ]
    assert payloads[-1] == "[DONE]"
    chunks = [json.loads(p) for p in payloads[:-1]]
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    text = "".join(
        c["choices"][0]["delta"].get("content") or "" for c in chunks if c.get("choices")
    )
    assert text == "Bir iki"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


@respx.mock
def test_streaming_include_usage(client):
    fleet_route().mock(return_value=httpx.Response(200, content=sse_stream("x")))
    with client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": "test-model",
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "say"}],
        },
    ) as response:
        raw = "".join(response.iter_text())

    chunks = [
        json.loads(line[len("data: "):])
        for line in raw.splitlines()
        if line.startswith("data: ") and "[DONE]" not in line
    ]
    usage_chunks = [c for c in chunks if c.get("usage")]
    assert usage_chunks
    assert usage_chunks[-1]["usage"]["total_tokens"] > 0


@respx.mock
def test_streaming_success_has_structured_completion_log(client, monkeypatch):
    info_events = []
    monkeypatch.setattr(
        completion_service_module.logger,
        "info",
        lambda event, **fields: info_events.append((event, fields)),
    )
    fleet_route().mock(return_value=httpx.Response(200, content=sse_stream("ok")))

    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "test-model",
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "say"}],
        },
    )

    assert response.status_code == 200
    event = next(fields for name, fields in info_events if name == "stream_completed")
    assert event["model"] == "test-model"
    assert event["stream"] is True
    assert event["finish_reason"] == "stop"
    assert event["content_chars"] == 2
    assert event["content_chunks"] == 1
    assert event["usage_total_tokens"] > 0
    assert event["usage_included"] is True
    assert event["first_token_ms"] >= 0
    assert event["duration_ms"] >= 0


@respx.mock
def test_stream_http_error_is_explicit_and_logged(client, monkeypatch):
    warning_events = []
    monkeypatch.setattr(
        completion_service_module.logger,
        "warning",
        lambda event, **fields: warning_events.append((event, fields)),
    )
    fleet_route().mock(return_value=httpx.Response(429, content=b'{"error":"prompt failed"}'))

    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "test-model",
            "stream": True,
            "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "say"}],
        },
    )

    assert response.status_code == 200  # SSE başladıktan sonra hata gövdede taşınır.
    payloads = [
        line[len("data: "):]
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    assert payloads[-1] == "[DONE]"
    chunks = [json.loads(payload) for payload in payloads[:-1]]
    error = next(chunk["error"] for chunk in chunks if chunk.get("error"))
    assert error["code"] == "upstream_rate_limited"
    assert not any(chunk.get("usage") for chunk in chunks)

    event = next(fields for name, fields in warning_events if name == "stream_failed")
    assert event["model"] == "test-model"
    assert event["error_code"] == "upstream_rate_limited"
    assert event["error_type"] == "rate_limit_error"
    assert event["status"] == 429
    assert event["content_chars"] == 0
    assert event["first_token_ms"] is None


@respx.mock
def test_stop_sequence_truncates_output(client):
    fleet_route().mock(
        return_value=httpx.Response(200, content=sse_stream("hello ", "STOP", " tail"))
    )
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "test-model",
            "messages": [{"role": "user", "content": "hi"}],
            "stop": ["STOP"],
        },
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hello "


@respx.mock
def test_provider_server_error_becomes_502(client):
    fleet_route().mock(return_value=httpx.Response(500, content=b"boom"))
    response = client.post(
        "/v1/chat/completions",
        json={"model": "test-model", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["type"] == "upstream_error"
    assert error["code"] == "upstream_failure"


@respx.mock
def test_rate_limited_provider_is_reported_as_429(client):
    fleet_route().mock(
        return_value=httpx.Response(429, content=b"slow down", headers={"retry-after": "30"})
    )
    response = client.post(
        "/v1/chat/completions",
        json={"model": "test-model", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "upstream_rate_limited"
    assert response.headers["retry-after"] == "30"


@respx.mock
def test_network_failure_is_reported_as_502(client):
    fleet_route().mock(side_effect=httpx.ConnectError("connection refused"))
    response = client.post(
        "/v1/chat/completions",
        json={"model": "test-model", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_failure"


def test_missing_fleet_returns_explicit_503():
    """Hiç sağlayıcı yoksa sessiz yedek yok: açık `upstream_unavailable`."""
    app = create_app(
        make_settings(
            fleet_enabled=True,
            groq_api_key="",
            nvidia_api_key="",
            cloudflare_api_key="",
            gemini_api_key="",
            openrouter_api_key="",
        )
    )
    with TestClient(app) as local:
        local.headers.update({"Authorization": f"Bearer {TEST_API_KEY}"})
        response = local.post(
            "/v1/chat/completions",
            json={"model": "test-model", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "upstream_unavailable"
    assert "GROQ_API_KEY" in response.json()["error"]["message"]


@respx.mock
def test_stream_error_is_delivered_inside_sse(client):
    fleet_route().mock(
        return_value=httpx.Response(200, content=b'data: {"error":{"message":"boom"}}\n\n')
    )
    with client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": "test-model",
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        },
    ) as response:
        raw = "".join(response.iter_text())
    assert '"error"' in raw
    assert raw.rstrip().endswith("[DONE]")


@respx.mock
def test_legacy_completions_endpoint(client):
    fleet_route().mock(return_value=httpx.Response(200, content=sse_stream("ok")))
    response = client.post(
        "/v1/completions", json={"model": "test-model", "prompt": "merhaba"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "text_completion"
    assert body["choices"][0]["text"] == "ok"


# ------------------------------------------------------------- validation
def test_empty_messages_rejected(client):
    response = client.post("/v1/chat/completions", json={"model": "test-model", "messages": []})
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "messages"


def test_n_greater_than_one_rejected(client):
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "test-model",
            "messages": [{"role": "user", "content": "hi"}],
            "n": 3,
        },
    )
    assert response.status_code == 400


def test_tool_calling_is_rejected_by_the_fleet(client):
    """Filo OpenAI araç çağrısını taşımaz: sessizce yutmak yerine açık 400."""
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "test-model",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "x", "description": "y"}}],
        },
    )
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "tools"


def test_malformed_body_returns_422(client):
    response = client.post("/v1/chat/completions", json={"messages": []})
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "invalid_request_error"


# ------------------------------------------------------------------ admin
def test_admin_config_endpoint(client):
    response = client.get("/v1/admin/config")
    assert response.status_code == 200
    body = response.json()
    assert body["fleet"]["enabled"] is True
    assert body["fleet"]["order"]
    assert body["fleet"]["rpm_per_slot"]["groq"] >= 1
    # Hassas alanlar sızmamalı: yalnız sayılar ve adlar.
    assert "api_key" not in json.dumps(body).lower()
    assert "gsk-" not in response.text


def test_admin_providers_lists_slots_without_secrets(client):
    response = client.get("/v1/admin/providers")
    assert response.status_code == 200
    providers = response.json()["providers"]
    assert providers
    assert {"name", "configured", "available", "model"} <= set(providers[0])
    assert any(item["configured"] for item in providers)
    assert "test" * 8 not in response.text


# -------------------------------------------------------------- rate limit
@pytest.mark.parametrize("limit", [2])
def test_rate_limit_returns_429(limit):
    app = create_app(
        make_settings(rate_limit_enabled=True, rate_limit_rpm=limit, rate_limit_burst=limit)
    )
    with TestClient(app) as local:
        local.headers.update({"Authorization": f"Bearer {TEST_API_KEY}"})
        statuses = [local.get("/v1/models").status_code for _ in range(limit + 3)]
    assert 429 in statuses
