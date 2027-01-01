"""2. hesap model ayrımı, OpenRouter, `model="web"`, `/v1/ask` kotası ve Telegram filo testleri."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.providers import build_fleet_router
from app.providers.base import BaseProvider
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType, StreamEvent
from app.services.model_registry import ModelRegistry
from app.services.web_search import (
    ExaSearchProvider,
    SerperSearchProvider,
    TavilySearchProvider,
    WebSearchRouter,
)
from app.telegram.bot import TelegramBot, TelegramSettings
from tests.conftest import TEST_API_KEY, make_settings


class _EchoFleetProvider(BaseProvider):
    def __init__(self, name: str = "groq-1") -> None:
        self.name = name
        self.model = "mock-llm"
        self.output_cap = 8192
        self.requests: list[ChatCompletionRequest] = []

    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
        self.requests.append(request)
        joined = " | ".join(m.text_content() for m in request.messages)
        yield StreamEvent(EventType.TEXT, text=f"yanit:{joined[:120]}")
        yield StreamEvent(EventType.FINISH, finish_reason="stop")

    async def shutdown(self) -> None:
        return None


def test_fixed_system_models_work_without_explicit_model_env() -> None:
    settings = Settings(
        _env_file=None,
        fleet_enabled=True,
        groq_api_key="g1",
        groq_api_key_2="g2",
        groq_model="",
        nvidia_api_key="n1",
        nvidia_api_key_2="n2",
        cloudflare_api_key="c1",
        cloudflare_account_id="ca1",
        cloudflare_api_key_2="c2",
        cloudflare_account_id_2="ca2",
        gemini_api_key="m1",
        gemini_api_key_2="m2",
        openrouter_api_key="o1",
        openrouter_api_key_2="o2",
    )
    router = build_fleet_router(settings)
    assert router is not None
    models = {
        p.name: p.model
        for p in router.providers
        if isinstance(p, OpenAICompatProvider)
    }
    assert models == {
        "groq-1": "qwen/qwen3.8-27b",
        "nvidia-1": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "cloudflare-1": "@cf/zai-org/glm-4.7-flash",
        "gemini-1": "gemini-helium",
        "groq-2": "openai/gpt-oss-20b",
        "nvidia-2": "nvidia/nemotron-3-ultra-550b-a55b",
        "cloudflare-2": "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        "gemini-2": "gemini-3.5-flash-lite",
        "openrouter-1": "nvidia/nemotron-3.5-super-vl:free",
        "openrouter-2": "nvidia/nemotron-3-ultra-550b-a55b:free",
    }


def test_expanded_fleet_slots_attach_only_with_their_own_keys() -> None:
    """2027-01 genişlemesi: her yeni yuva kendi anahtarıyla gelir, model koddan gelir."""
    settings = Settings(
        _env_file=None,
        zai_api_key="z1",
        zai_api_key_2="z2",
        requesty_api_key="r1",
        requesty_api_key_2="r2",
        cohere_api_key="h1",
    )
    models = {
        p.name: p.model
        for p in build_fleet_router(settings).providers
        if isinstance(p, OpenAICompatProvider)
    }
    assert models == {
        # `glm-4.7-flash` 2027-01-01'de canlıda 1305 (uç yükü) verdiği için varsayılan
        # kardeş modele alındı; 4.7 katalog kartı olarak denenmeye devam eder.
        "zai-1": "glm-4.5-flash",
        "zai-2": "glm-4.6v-flash",
        "requesty-1": "google/gemma-4-31b-it",
        "requesty-2": "nvidia/nemotron-3.5-lightning-30b-a3b",
        "cohere-1": "command-a-03-2025",
    }


def test_second_slot_can_use_distinct_model_or_fallback_to_first() -> None:
    settings = Settings(
        _env_file=None,
        fleet_enabled=True,
        groq_api_key="g1",
        groq_api_key_2="g2",
        groq_model="openai/gpt-oss-120b",
        groq_model_2="openai/gpt-oss-20b",
        nvidia_api_key="n1",
        nvidia_api_key_2="n2",
        nvidia_model="nvidia/nemotron-3-ultra-550b-a55b",
        nvidia_model_2="",
    )
    router = build_fleet_router(settings)
    assert router is not None
    models = {
        p.name: p.model
        for p in router.providers
        if isinstance(p, OpenAICompatProvider)
    }
    assert models["groq-1"] == "openai/gpt-oss-120b"
    assert models["groq-2"] == "openai/gpt-oss-20b"
    assert models["nvidia-1"] == "nvidia/nemotron-3-ultra-550b-a55b"
    assert models["nvidia-2"] == "nvidia/nemotron-3-ultra-550b-a55b"

    snap = {item["name"]: item for item in router.snapshot()}
    assert snap["groq-2"]["model"] == "openai/gpt-oss-20b"
    assert snap["groq-2"]["output_cap"] == 4096


def test_openrouter_slots_attach_when_configured() -> None:
    settings = Settings(
        _env_file=None,
        fleet_enabled=True,
        openrouter_api_key="or-1",
        openrouter_api_key_2="or-2",
        openrouter_model="nvidia/nemotron-3-ultra-550b-a55b:free",
        openrouter_model_2="google/gemma-4-31b-it:free",
    )
    router = build_fleet_router(settings)
    assert router is not None
    models = {
        p.name: p.model
        for p in router.providers
        if isinstance(p, OpenAICompatProvider)
    }
    assert models == {
        "openrouter-1": "nvidia/nemotron-3-ultra-550b-a55b:free",
        "openrouter-2": "google/gemma-4-31b-it:free",
    }


@pytest.mark.asyncio
async def test_web_search_router_fails_over_from_exa_to_tavily_and_serper() -> None:
    async def exa_429(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="rate limit", headers={"retry-after": "30"})

    async def tavily_ok(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert body["query"] == "son dakika ekonomi"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Ekonomi Özeti",
                        "url": "https://haber.test/1",
                        "content": "Piyasalar bugun yatay.",
                        "published_date": "2026-12-02",
                    }
                ]
            },
        )

    async def serper_ok(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"news": [{"title": "S", "link": "https://s.test", "snippet": "ok"}]},
        )

    exa_client = httpx.AsyncClient(transport=httpx.MockTransport(exa_429))
    tavily_client = httpx.AsyncClient(transport=httpx.MockTransport(tavily_ok))
    serper_client = httpx.AsyncClient(transport=httpx.MockTransport(serper_ok))
    router = WebSearchRouter(
        [
            ExaSearchProvider(name="exa-1", api_key="ek", client=exa_client),
            TavilySearchProvider(name="tavily-1", api_key="tk", client=tavily_client),
            SerperSearchProvider(name="serper-1", api_key="sk", client=serper_client),
        ],
        ["exa-1", "tavily-1", "serper-1"],
    )

    provider_name, results = await router.search("son dakika ekonomi")
    assert provider_name == "tavily-1"
    assert len(results) == 1
    assert results[0].url == "https://haber.test/1"

    snap = {item["name"]: item for item in router.snapshot()}
    assert snap["exa-1"]["available"] is False
    assert snap["tavily-1"]["successes"] == 1
    await router.shutdown()


def test_web_model_injects_context_and_rejects_when_unconfigured() -> None:
    # Anahtar yokken `model="web"` acikca 503 doner (uydurma cevap uretmez).
    app_no_web = create_app(
        make_settings(
            fleet_enabled=True,
            models_file="config/models.yaml",
            groq_api_key="g1",
            groq_model="openai/gpt-oss-120b",
        )
    )
    with TestClient(app_no_web) as client:
        resp = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={
                "model": "web",
                "messages": [{"role": "user", "content": "Bugun dolar ne kadar?"}],
            },
        )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "upstream_unavailable"

    # Web arama aktifken arama sonucu filoya sistem baglami olarak gider.
    async def exa_ok(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Guncel Haber",
                        "url": "https://news.test/live",
                        "highlights": ["Merkez bankasi faiz kararini acikladi."],
                    }
                ]
            },
        )

    app_with_web = create_app(
        make_settings(
            fleet_enabled=True,
            models_file="config/models.yaml",
            groq_api_key="g1",
            groq_model="openai/gpt-oss-120b",
        )
    )
    with TestClient(app_with_web) as client:
        echo = _EchoFleetProvider("groq-1")
        client.app.state.completion_service.fleet = FleetRouter([echo], ["groq-1"])
        exa_client = httpx.AsyncClient(transport=httpx.MockTransport(exa_ok))
        client.app.state.completion_service.web_search = WebSearchRouter(
            [ExaSearchProvider(name="exa-1", api_key="ek", client=exa_client)],
            ["exa-1"],
        )
        resp = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={
                "model": "web-search",
                "messages": [{"role": "user", "content": "Son haberler neler?"}],
            },
        )
    assert resp.status_code == 200
    assert len(echo.requests) == 1
    injected = echo.requests[0].messages[0].text_content()
    assert "https://news.test/live" in injected
    assert "Merkez bankasi faiz kararini acikladi." in injected


def test_shipped_models_yaml_exposes_web_and_fleet() -> None:
    registry = ModelRegistry.from_file("config/models.yaml")
    assert registry.resolve("web").id == "web"
    assert registry.resolve("web-search").id == "web"
    assert registry.resolve("research").id == "web"
    assert registry.resolve("fleet").id == "fleet"


def test_ask_enforces_max_prompt_chars_and_daily_limit() -> None:
    app = create_app(
        make_settings(
            fleet_enabled=True,
            models_file="config/models.yaml",
            groq_api_key="g1",
            groq_model="openai/gpt-oss-120b",
            ask_max_prompt_chars=50,
            ask_daily_limit=2,
        )
    )
    with TestClient(app) as client:
        echo = _EchoFleetProvider("groq-1")
        client.app.state.completion_service.fleet = FleetRouter([echo], ["groq-1"])

        # 50 karakter ustu erken 400 alir, sayaci/filoyu tuketmez.
        too_long = client.post(
            "/v1/ask",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"prompt": "x" * 51},
        )
        assert too_long.status_code == 400

        ok1 = client.post(
            "/v1/ask",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"prompt": "soru 1"},
        )
        ok2 = client.post(
            "/v1/ask",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"prompt": "soru 2"},
        )
        assert ok1.status_code == 200
        assert ok2.status_code == 200

        # 3. istek gunluk 2 limitine takilir (429) ve saglayiciya gitmez.
        limited = client.post(
            "/v1/ask",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={"prompt": "soru 3"},
        )
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "ask_daily_limit_reached"
        assert len(echo.requests) == 2

        admin_resp = client.get(
            "/v1/admin/providers",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
        )
        assert admin_resp.status_code == 200
        budget = admin_resp.json()["ask_budget"]
        assert budget["used_today"] == 2
        assert budget["remaining_today"] == 0
        assert budget["rejected_today"] == 2


@pytest.mark.asyncio
async def test_telegram_web_and_kullanim_commands() -> None:
    sent: list[dict[str, object]] = []
    wrapper_posts: list[dict[str, object]] = []

    def telegram_handler(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    def wrapper_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/chat/completions":
            body = json.loads(req.content)
            wrapper_posts.append(body)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "Web ozeti"}}]},
            )
        if req.url.path == "/v1/admin/providers":
            return httpx.Response(
                200,
                json={
                    "providers": [
                        {
                            "name": "groq-1",
                            "model": "openai/gpt-oss-120b",
                            "configured": True,
                            "available": True,
                            "daily_attempts": 4,
                            "successes": 4,
                            "failures": 0,
                        }
                    ],
                    "web_search": {
                        "enabled": True,
                        "providers": [{"name": "exa-1", "daily_attempts": 2}],
                    },
                    "ask_budget": {
                        "used_today": 3,
                        "daily_limit": 15,
                        "chars_today": 4200,
                        "max_prompt_chars": 7500,
                    },
                },
            )
        return httpx.Response(404)

    settings = TelegramSettings(
        _env_file=None,
        telegram_bot_token="bot-tok",
        wrapper_api_key="wrap-key",
        wrapper_base_url="https://wrapper.test",
        telegram_allowed_chat_ids="42",
    )
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test",
            transport=httpx.MockTransport(wrapper_handler),
        ) as wrapper,
    ):
        bot = TelegramBot(settings, telegram, wrapper)
        await bot.handle_message({"chat": {"id": 42}, "text": "/web Bugun ne oldu?"})
        await bot.handle_message({"chat": {"id": 42}, "text": "/kullanim"})

    assert wrapper_posts[0]["model"] == "web"
    assert sent[0]["text"] == "Web ozeti"
    usage_text = str(sent[1]["text"])
    assert "GROQ-1 [openai/gpt-oss-120b]" in usage_text
    assert "3/15 mesaj" in usage_text
    assert "bugün 2 sorgu" in usage_text
