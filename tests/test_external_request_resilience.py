"""Dışarıdan gelen isteklerin 13 gerçekçi dayanıklılık & model yönlendirme senaryosu."""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.providers.base import BaseProvider, ProviderError
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType, StreamEvent
from app.services.ask_budget import AskBudgetTracker
from app.services.web_search import ExaSearchProvider, WebSearchRouter
from tests.conftest import TEST_API_KEY, make_settings


def _sse_reply(text: str, *, include_usage: bool = True) -> str:
    usage = (
        ',"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}'
        if include_usage
        else ""
    )
    delta = json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": None}]})
    return (
        f"data: {delta}\n\n"
        f'data: {{"choices":[{{"delta":{{}},"finish_reason":"stop"}}]{usage}}}\n\n'
        "data: [DONE]\n\n"
    )


def _sse_resp(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        text=_sse_reply(text),
        headers={"content-type": "text/event-stream"},
    )


def _compat(name: str, url: str, model: str, client: httpx.AsyncClient) -> OpenAICompatProvider:
    return OpenAICompatProvider(
        name=name,
        base_url=url,
        api_key="k",
        model=model,
        client=client,
    )


def _fleet_app(tmp_path=None, **overrides):
    opts = {
        "target_agent_only": True,
        "fleet_enabled": True,
        "models_file": "config/models.yaml",
        "groq_api_key": "g1",
    }
    if tmp_path is not None:
        opts["autopilot_state_dir"] = str(tmp_path)
    opts.update(overrides)
    return create_app(make_settings(**opts))


# 1. Senaryo: 404 + 400 + 429 zincirleme hata -> 4. yuvadan /v1/ask 200 OK done
@pytest.mark.asyncio
async def test_s01_ask_chains_failover_across_404_400_429_to_healthy_slot() -> None:
    c404 = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(404, json={"error": {"message": "model missing"}})
        )
    )
    c400 = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(400, json={"error": {"message": "bad field"}})
        )
    )
    c429 = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(429, text="rate limit", headers={"retry-after": "30"})
        )
    )
    cok = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: _sse_resp("4. yuvadan geldi"))
    )
    providers = [
        _compat("nvidia-1", "https://n.test/v1", "m1", c404),
        _compat("cloudflare-1", "https://c.test/v1", "m2", c400),
        _compat("groq-1", "https://g.test/v1", "m3", c429),
        _compat("gemini-1", "https://gm.test/v1", "m4", cok),
    ]
    app = _fleet_app()
    with TestClient(app) as client:
        app.state.completion_service.fleet = FleetRouter(
            providers, ["nvidia-1", "cloudflare-1", "groq-1", "gemini-1"]
        )
        resp = client.post(
            "/v1/ask",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"prompt": "Durum raporu ver"},
        )
        assert resp.status_code == 200
        assert '"status":"done"' in resp.text
        assert "4. yuvadan geldi" in resp.text
    for c in (c404, c400, c429, cok):
        await c.aclose()


# 2. Senaryo: Çoklu system/developer mesajı + metin listesi tek başlangıç system'ine iner
@pytest.mark.asyncio
async def test_s02_normalizes_multiple_system_and_developer_and_list_content() -> None:
    captured: list[dict] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        captured.append(json.loads(req.content))
        return _sse_resp("temizlendi")

    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    p = _compat("nvidia-1", "https://n.test/v1", "meta/llama-3.3-70b-instruct", c)
    req = ChatCompletionRequest(
        model="fleet",
        messages=[
            {"role": "system", "content": "Web baglami"},
            {"role": "developer", "content": "Kisa yaz"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Merhaba"},
                    {"type": "text", "text": "Nasil?"},
                ],
            },
        ],
    )
    events = [e async for e in p.stream(req)]
    assert [e.text for e in events if e.type is EventType.TEXT] == ["temizlendi"]
    sent_msgs = captured[0]["messages"]
    assert len(sent_msgs) == 2
    assert sent_msgs[0]["role"] == "system"
    assert "Web baglami" in sent_msgs[0]["content"] and "Kisa yaz" in sent_msgs[0]["content"]
    assert sent_msgs[1] == {"role": "user", "content": "Merhaba\nNasil?"}
    await c.aclose()


# 3. Senaryo: 422 parametre reddi -> aynı yuvada minimal payload retry ile kurtarma
@pytest.mark.asyncio
async def test_s03_minimal_payload_retry_rescues_422_optional_param_rejection() -> None:
    seen: list[dict] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        if "temperature" in body:
            return httpx.Response(422, json={"error": "unsupported optional params"})
        return _sse_resp("kurtuldu")

    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    p = _compat("nvidia-1", "https://n.test/v1", "meta/llama-3.3-70b-instruct", c)
    req = ChatCompletionRequest(
        model="fleet",
        messages=[{"role": "user", "content": "test"}],
        temperature=1.7,
        response_format={"type": "json_object"},
    )
    events = [e async for e in p.stream(req)]
    assert [e.text for e in events if e.type is EventType.TEXT] == ["kurtuldu"]
    assert len(seen) == 2
    assert seen[1]["response_format"] == {"type": "json_object"}
    assert "temperature" not in seen[1]
    await c.aclose()


# 4. Senaryo: SSE yerine düz application/json dönen sağlayıcıyı çözme
@pytest.mark.asyncio
async def test_s04_non_sse_application_json_response_is_extracted() -> None:
    body = {
        "choices": [
            {
                "message": {"role": "assistant", "content": "duz-json"},
                "finish_reason": "stop",
            }
        ]
    }
    c = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=body))
    )
    p = _compat("cloudflare-1", "https://cf.test/v1", "@cf/zai-org/glm-4.7-flash", c)
    req = ChatCompletionRequest(model="fleet", messages=[{"role": "user", "content": "hi"}])
    events = [e async for e in p.stream(req)]
    assert [e.text for e in events if e.type is EventType.TEXT] == ["duz-json"]
    await c.aclose()


# 5. Senaryo: Boşluk-yalnız veya yalnızca FINISH dönen sağlayıcı -> sonraki yuvaya failover
@pytest.mark.asyncio
async def test_s05_whitespace_or_finish_only_stream_fails_over_to_next_provider() -> None:
    class _EmptyText(BaseProvider):
        def __init__(self, name: str, events: list[StreamEvent]) -> None:
            self.name = name
            self._events = events

        async def stream(self, _r: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
            for e in self._events:
                yield e

        async def shutdown(self) -> None:
            return None

    ws_only = _EmptyText(
        "groq-1",
        [
            StreamEvent(EventType.TEXT, text="   \n  "),
            StreamEvent(EventType.FINISH, finish_reason="stop"),
        ],
    )
    finish_only = _EmptyText("nvidia-1", [StreamEvent(EventType.FINISH, finish_reason="stop")])
    healthy = _EmptyText(
        "cloudflare-1",
        [
            StreamEvent(EventType.TEXT, text="gercek-cevap"),
            StreamEvent(EventType.FINISH, finish_reason="stop"),
        ],
    )
    router = FleetRouter(
        [ws_only, finish_only, healthy],
        ["groq-1", "nvidia-1", "cloudflare-1"],
    )
    req = ChatCompletionRequest(model="fleet", messages=[{"role": "user", "content": "x"}])
    events = [e async for e in router.stream(req)]
    assert [e.text for e in events if e.type is EventType.TEXT] == ["gercek-cevap"]
    snap = {item["name"]: item for item in router.snapshot()}
    assert snap["groq-1"]["failures"] == 1
    assert snap["nvidia-1"]["failures"] == 1
    assert snap["cloudflare-1"]["successes"] == 1


# 6. Senaryo: HTTP 200 SSE içinde {"error": ...} gelirse sonraki yuvaya devir
@pytest.mark.asyncio
async def test_s06_sse_inline_error_object_triggers_failover() -> None:
    c_err = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                text='data: {"error":{"message":"overloaded"}}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        )
    )
    c_ok = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: _sse_resp("ikinci-yuva"))
    )
    p1 = _compat("groq-1", "https://g1.test/v1", "m", c_err)
    p2 = _compat("groq-2", "https://g2.test/v1", "m", c_ok)
    router = FleetRouter([p1, p2], ["groq-1", "groq-2"])
    req = ChatCompletionRequest(model="fleet", messages=[{"role": "user", "content": "x"}])
    events = [e async for e in router.stream(req)]
    assert [e.text for e in events if e.type is EventType.TEXT] == ["ikinci-yuva"]
    await c_err.aclose()
    await c_ok.aclose()


def _parse_ask_done(body: str) -> dict:
    for line in body.splitlines():
        if line.startswith("data: "):
            obj = json.loads(line[6:])
            if obj.get("status") == "done":
                return obj
    raise AssertionError(f"done olayına ulaşılamadı: {body!r}")


# 7. Senaryo: model="web" -> Exa-1 429 -> Exa-2 200 -> LLM yanıtı (/v1/ask)
@pytest.mark.asyncio
async def test_s07_web_model_exa1_429_fails_over_to_exa2_and_answers() -> None:
    exa_bad = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(429, text="quota"))
    )
    exa_payload = {
        "results": [
            {
                "title": "Canlı Haber",
                "url": "https://haber.test/1",
                "highlights": ["Son durum stabil"],
            }
        ]
    }
    exa_ok = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=exa_payload))
    )
    llm_seen: list[dict] = []

    async def llm_handler(req: httpx.Request) -> httpx.Response:
        llm_seen.append(json.loads(req.content))
        return _sse_resp("Güncel özet: stabil")

    c_llm = httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))
    app = _fleet_app(exa_api_key="e1", exa_api_key_2="e2")
    with TestClient(app) as client:
        app.state.completion_service.web_search = WebSearchRouter(
            [
                ExaSearchProvider(name="exa-1", api_key="e1", client=exa_bad),
                ExaSearchProvider(name="exa-2", api_key="e2", client=exa_ok),
            ],
            ["exa-1", "exa-2"],
        )
        app.state.completion_service.fleet = FleetRouter(
            [_compat("groq-1", "https://g.test/v1", "m", c_llm)],
            ["groq-1"],
        )
        resp = client.post(
            "/v1/ask",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"model": "web", "system": "Kısa yaz.", "prompt": "Son durum nedir?"},
        )
        assert resp.status_code == 200
        done = _parse_ask_done(resp.text)
        assert done["text"] == "Güncel özet: stabil"
        # Çift system mesajı LLM'e tek birleştirilmiş system olarak gitti
        assert llm_seen[0]["messages"][0]["role"] == "system"
        assert "https://haber.test/1" in llm_seen[0]["messages"][0]["content"]
        assert "Kısa yaz." in llm_seen[0]["messages"][0]["content"]
    await exa_bad.aclose()
    await exa_ok.aclose()
    await c_llm.aclose()


# 8. Senaryo: Exa tamamen çökse bile model="web" isteği yine dış LLM filosuna gider
@pytest.mark.asyncio
async def test_s08_web_search_total_outage_falls_back_to_llm_fleet() -> None:
    exa_down = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(503, text="exa down"))
    )
    c_llm = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: _sse_resp("Arama kapalıydı ama cevap"))
    )
    app = _fleet_app(exa_api_key="e1")
    with TestClient(app) as client:
        app.state.completion_service.web_search = WebSearchRouter(
            [ExaSearchProvider(name="exa-1", api_key="e1", client=exa_down)],
            ["exa-1"],
        )
        app.state.completion_service.fleet = FleetRouter(
            [_compat("groq-1", "https://g.test/v1", "m", c_llm)],
            ["groq-1"],
        )
        resp = client.post(
            "/v1/ask",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"model": "web", "prompt": "Piyasa nasıl?"},
        )
        assert resp.status_code == 200
        done = _parse_ask_done(resp.text)
        assert done["text"] == "Arama kapalıydı ama cevap"
    await exa_down.aclose()
    await c_llm.aclose()


# 9. Senaryo: Sağlayıcı hatasında ilk istek içinde katalog yedeği denenir
@pytest.mark.asyncio
async def test_s09_catalog_failover_responds_on_first_ask() -> None:
    calls = {"n": 0}

    async def handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="first transient")
        return _sse_resp("son-care-ok")

    c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    p = _compat("groq-1", "https://g.test/v1", "m", c)
    app = _fleet_app()
    with TestClient(app) as client:
        app.state.completion_service.fleet = FleetRouter([p], ["groq-1"])
        r1 = client.post(
            "/v1/ask",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"prompt": "ilk"},
        )
        assert '"status":"done"' in r1.text
        assert "son-care-ok" in r1.text
        assert calls["n"] == 2

        # Sonraki istekte de çalışan alternatif kullanılabilir.
        r2 = client.post(
            "/v1/ask",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"prompt": "ikinci"},
        )
        assert '"status":"done"' in r2.text
        assert "son-care-ok" in r2.text
    await c.aclose()


# 10. Senaryo: /v1/chat/completions stream=True + 500 failover + [DONE] + usage
@pytest.mark.asyncio
async def test_s10_streaming_chat_completions_failover_and_usage() -> None:
    c_500 = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(500, text="boom"))
    )
    c_ok = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: _sse_resp("stream-ok"))
    )
    app = _fleet_app()
    with TestClient(app) as client:
        app.state.completion_service.fleet = FleetRouter(
            [
                _compat("nvidia-1", "https://n.test/v1", "m", c_500),
                _compat("groq-1", "https://g.test/v1", "m", c_ok),
            ],
            ["nvidia-1", "groq-1"],
        )
        resp = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={
                "model": "auto",
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": "Merhaba"}],
            },
        )
        assert resp.status_code == 200
        assert "stream-ok" in resp.text
        assert '"usage":' in resp.text
        assert "data: [DONE]" in resp.text
    await c_500.aclose()
    await c_ok.aclose()


# 11. Senaryo: Görselli istek multimodal yuvaya; görselsiz vision genel filoya düşer
def test_s11_multimodal_failover_and_text_only_vision_fallback() -> None:
    class _Stub(BaseProvider):
        def __init__(self, name: str, *, fail: bool = False) -> None:
            self.name = name
            self.fail = fail
            self.calls = 0

        async def stream(self, _r: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
            self.calls += 1
            if self.fail:
                raise ProviderError(self.name, "fail", status_code=429, retryable=True)
            yield StreamEvent(EventType.TEXT, text=f"ok:{self.name}")
            yield StreamEvent(EventType.FINISH, finish_reason="stop")

        async def shutdown(self) -> None:
            return None

    app = _fleet_app()
    with TestClient(app) as client:
        groq = _Stub("groq-1")
        gem1 = _Stub("gemini-1", fail=True)
        gem2 = _Stub("gemini-2")
        app.state.completion_service.fleet = FleetRouter(
            [groq, gem1, gem2], ["groq-1", "gemini-1", "gemini-2"]
        )
        r_img = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={
                "model": "default",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Bu nedir?"},
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64,AA=="},
                            },
                        ],
                    }
                ],
            },
        )
        assert r_img.status_code == 200
        assert r_img.json()["choices"][0]["message"]["content"] == "ok:gemini-2"
        assert groq.calls == 0

        # Görselsiz model="vision" çağrısı gemini yuvaları düşse bile metin filosundan düşmez
        gem2.fail = True
        r_text = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"model": "vision", "messages": [{"role": "user", "content": "Sadece metin"}]},
        )
        assert r_text.status_code == 200
        assert r_text.json()["choices"][0]["message"]["content"] == "ok:groq-1"


# 12. Senaryo: Dış /v1/ask 15 msg + 7500 krk + 2048 token + %80 uyarı + anahtar izolasyonu
def test_s12_external_ask_profile_15_msgs_7500_chars_and_key_isolation(tmp_path) -> None:
    app = _fleet_app(
        tmp_path,
        api_keys=["sk-admin"],
        ask_api_keys=["sk-ext-ask"],
        ask_daily_limit=15,
        ask_max_prompt_chars=7500,
        ask_max_output_tokens=2048,
    )
    seen_max_tokens: list[int | None] = []

    class _Recorder(BaseProvider):
        name = "groq-1"

        async def stream(self, req: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
            seen_max_tokens.append(req.max_tokens)
            yield StreamEvent(EventType.TEXT, text="ok")
            yield StreamEvent(EventType.FINISH, finish_reason="stop")

        async def shutdown(self) -> None:
            return None

    alerts: list[str] = []

    class _FakeAlert:
        def policy_for(self, _s: str = ""):
            class P:
                class S:
                    active_key = None

                state = S()

            return P()

        async def notify(self, _r) -> None:
            return None

        async def notify_event(self, key: str, text: str) -> None:
            alerts.append(f"{key}:{text}")

    with TestClient(app) as client:
        app.state.completion_service.fleet = FleetRouter([_Recorder()], ["groq-1"])
        app.state.alerter = _FakeAlert()

        # İzole ask anahtarı yönetim ucuna erişemez
        denied = client.get("/v1/admin/providers", headers={"authorization": "Bearer sk-ext-ask"})
        assert denied.status_code in {401, 403}

        # 7501 karakter reddedilir, 15/15 hakkı tüketmez
        too_long = client.post(
            "/v1/ask",
            headers={"authorization": "Bearer sk-ext-ask"},
            json={"prompt": "a" * 7501},
        )
        assert too_long.status_code == 400

        # 1..15 istek geçer, 12. istekte (%80) Telegram uyarısı tetiklenir
        for _ in range(15):
            ok = client.post(
                "/v1/ask",
                headers={"authorization": "Bearer sk-ext-ask"},
                json={"prompt": "kisa soru"},
            )
            assert ok.status_code == 200
            assert '"status":"done"' in ok.text
        assert all(val == 2048 for val in seen_max_tokens)
        assert any(a.startswith("ask_budget_80pct:") and "12/15" in a for a in alerts)

        # 16. istek 429 ile reddedilir
        capped = client.post(
            "/v1/ask",
            headers={"authorization": "Bearer sk-ext-ask"},
            json={"prompt": "fazla istek"},
        )
        assert capped.status_code == 429

    reloaded = AskBudgetTracker(
        daily_limit=15,
        max_prompt_chars=7500,
        state_file=tmp_path / "ask_budget.json",
    )
    assert reloaded.used_today == 15


# 13. Senaryo: /v1/audio/transcriptions Groq-1 429 -> Groq-2 200 OK Whisper Turbo failover
def test_s13_audio_transcriptions_failover_between_groq_accounts(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeAsyncClient:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def aclose(self) -> None:
            return None

        async def post(self, _url: str, headers: dict, **_kwargs):
            auth = headers.get("Authorization") or headers.get("authorization") or ""
            calls.append(auth)
            if auth == "Bearer g1":
                return httpx.Response(429, text="groq-1 busy")
            return httpx.Response(200, json={"text": "Merhaba dunya"})

    import app.api.v1.audio as audio_mod

    monkeypatch.setattr(audio_mod.httpx, "AsyncClient", _FakeAsyncClient)
    app = _fleet_app(groq_api_key="g1", groq_api_key_2="g2")
    with TestClient(app) as client:
        resp = client.post(
            "/v1/audio/transcriptions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            files={"file": ("ses.ogg", io.BytesIO(b"OggS\x00\x02"), "audio/ogg")},
        )
        assert resp.status_code == 200
        assert resp.json()["text"] == "Merhaba dunya"
        assert calls == ["Bearer g1", "Bearer g2"]
