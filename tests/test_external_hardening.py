from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.providers.openai_compat import OpenAICompatProvider
from app.schemas.openai import ChatCompletionRequest


def settings(**kw) -> Settings:
    base = {"_env_file": None, "api_keys": ["sk-admin-test"],
            "ask_api_keys": ["sk-ask-test"],
            "groq_api_key": "test", "target_agent_only": True,
            "request_queue_enabled": False, "rate_limit_enabled": False}
    base.update(kw)
    return Settings(**base)


def headers(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test_existing_api_key_keeps_chat_and_admin_access() -> None:
    with TestClient(create_app(settings())) as client:
        assert client.get("/v1/models", headers=headers("sk-admin-test")).status_code == 200
        admin = client.get("/v1/admin/providers", headers=headers("sk-admin-test"))
        assert admin.status_code == 200
        assert client.get("/v1/models", headers=headers("sk-ask-test")).status_code == 401


def test_readiness_uses_active_slots_and_secondary_model() -> None:
    app = create_app(settings(provider_order=["nvidia-1"]))
    with TestClient(app) as client:
        r = client.get("/readyz")
        assert r.status_code == 503
        assert "fleet_provider_missing" in r.json()["issues"]
    app = create_app(settings(groq_api_key="", groq_api_key_2="g2", groq_model="",
                              groq_model_2="g2model", provider_order=["groq-2"]))
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200


def test_stream_invalid_request_returns_http_error_before_stream() -> None:
    with TestClient(create_app(settings())) as client:
        r = client.post("/v1/chat/completions", headers=headers("sk-admin-test"),
                        json={"model": "not-found", "stream": True,
                              "messages": [{"role": "user", "content": "x"}]})
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "model_not_found"


def test_prompt_limit_and_unsupported_tools_rejected_before_provider() -> None:
    app = create_app(settings(max_prompt_chars=10))
    with TestClient(app) as client:
        def deny(_req: httpx.Request) -> httpx.Response:
            raise AssertionError("must not call provider")
        app.state.fleet.providers[0]._client = httpx.AsyncClient(
            transport=httpx.MockTransport(deny)
        )
        for stream in (False, True):
            r = client.post("/v1/chat/completions", headers=headers("sk-admin-test"),
                            json={"model": "fleet", "stream": stream,
                                  "messages": [{"role": "user", "content": "x" * 11}]})
            assert r.status_code == 413
            r = client.post("/v1/chat/completions", headers=headers("sk-admin-test"),
                            json={"model": "fleet", "stream": stream,
                                  "messages": [{"role": "user", "content": "hey"}],
                                  "tools": [{"type": "function", "function": {"name": "f"}}]})
            assert r.status_code == 400
            assert r.json()["error"]["param"] == "tools"


def test_response_format_not_dropped_on_retry() -> None:
    p = OpenAICompatProvider(name="groq-1", base_url="https://example.test", api_key="test",
                             model="model")
    req = ChatCompletionRequest(model="fleet", messages=[{"role": "user", "content": "hello"}],
                                temperature=0.2, response_format={"type": "json_object"})
    body = p._payload(req, minimal=True)
    assert body["response_format"] == {"type": "json_object"}
    assert "temperature" not in body


def test_invalid_keys_share_ip_bucket() -> None:
    app = create_app(settings(rate_limit_enabled=True, rate_limit_rpm=1, rate_limit_burst=1))
    with TestClient(app) as client:
        assert client.get("/v1/models", headers=headers("wrong-one")).status_code == 401
        assert client.get("/v1/models", headers=headers("wrong-two")).status_code == 429
        assert client.get("/v1/models", headers=headers("sk-admin-test")).status_code == 200
