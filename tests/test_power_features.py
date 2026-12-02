"""Görev-bazlı model yönlendirmesi, kalıcı bütçe, URL okuyucu, /not, hafıza ve vision testleri."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.providers.base import BaseProvider, ProviderError
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest, ChatMessage
from app.schemas.upstream import EventType, StreamEvent
from app.services.ask_budget import AskBudgetTracker
from app.services.model_registry import ModelRegistry
from app.services.url_reader import (
    UrlReadError,
    extract_readable_text,
    fetch_url_text,
    validate_public_url,
)
from app.telegram.bot import TelegramBot, TelegramSettings
from app.telegram.notes import NoteStore
from tests.conftest import TEST_API_KEY, make_settings


class _TaggedProvider(BaseProvider):
    def __init__(self, name: str, *, fail_status: int | None = None) -> None:
        self.name = name
        self.fail_status = fail_status
        self.requests: list[ChatCompletionRequest] = []

    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
        self.requests.append(request)
        if self.fail_status is not None:
            raise ProviderError(
                self.name,
                f"boom {self.fail_status}",
                status_code=self.fail_status,
                retryable=True,
            )
        yield StreamEvent(EventType.TEXT, text=f"from:{self.name}")
        yield StreamEvent(EventType.FINISH, finish_reason="stop")

    async def shutdown(self) -> None:
        return None


def test_task_models_exist_in_shipped_registry() -> None:
    registry = ModelRegistry.from_file("config/models.yaml")
    assert registry.resolve("fast").id == "fast"
    assert registry.resolve("hizli").id == "fast"
    assert registry.resolve("deep").id == "deep"
    assert registry.resolve("derin").id == "deep"
    assert registry.resolve("code").id == "code"
    assert registry.resolve("kod").id == "code"
    assert registry.resolve("vision").id == "vision"
    assert registry.resolve("gorsel").id == "vision"


def test_vision_and_image_attachments_route_only_to_multimodal_slots() -> None:
    app = create_app(
        make_settings(
            target_agent_only=True,
            fleet_enabled=True,
            models_file="config/models.yaml",
            groq_api_key="g1",
            groq_model="openai/gpt-oss-120b",
        )
    )
    with TestClient(app) as client:
        groq = _TaggedProvider("groq-1")
        nvidia = _TaggedProvider("nvidia-1")
        gemini = _TaggedProvider("gemini-1")
        openrouter = _TaggedProvider("openrouter-1")
        client.app.state.completion_service.fleet = FleetRouter(
            [groq, nvidia, gemini, openrouter],
            ["groq-1", "nvidia-1", "gemini-1", "openrouter-1"],
        )

        # `model="vision"` yalniz multimodal yuvaya gider.
        r1 = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={
                "model": "vision",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Nedir bu?"},
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/jpeg;base64,AA=="},
                            },
                        ],
                    }
                ],
            },
        )
        assert r1.status_code == 200
        assert r1.json()["choices"][0]["message"]["content"] == "from:gemini-1"
        assert groq.requests == []
        assert nvidia.requests == []

        # `model="fleet"` bile olsa `image_url` varsa yine text-only yuvaya dusmez.
        r2 = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={
                "model": "fleet",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Oku"},
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64,AA=="},
                            },
                        ],
                    }
                ],
            },
        )
        assert r2.status_code == 200
        assert r2.json()["choices"][0]["message"]["content"] == "from:gemini-1"
        assert groq.requests == []


def test_fast_model_prefers_speed_slots_and_fails_over() -> None:
    app = create_app(
        make_settings(
            target_agent_only=True,
            fleet_enabled=True,
            models_file="config/models.yaml",
            groq_api_key="g1",
            groq_model="openai/gpt-oss-120b",
        )
    )
    with TestClient(app) as client:
        groq1 = _TaggedProvider("groq-1", fail_status=429)
        cf1 = _TaggedProvider("cloudflare-1")
        gemini1 = _TaggedProvider("gemini-1")
        client.app.state.completion_service.fleet = FleetRouter(
            [gemini1, cf1, groq1],
            ["gemini-1", "cloudflare-1", "groq-1"],
        )

        resp = client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            json={
                "model": "fast",
                "messages": [{"role": "user", "content": "Hizli cevap"}],
            },
        )
        assert resp.status_code == 200
        # `fast` sirasi: groq-1 (429) -> cloudflare-1 (basari)
        assert resp.json()["choices"][0]["message"]["content"] == "from:cloudflare-1"
        assert len(groq1.requests) == 1
        assert len(gemini1.requests) == 0


def test_ask_budget_persists_across_restarts(tmp_path) -> None:
    state_file = tmp_path / "ask_budget.json"
    req = ChatCompletionRequest(
        model="fleet",
        messages=[ChatMessage(role="user", content="merhaba")],
    )
    t1 = AskBudgetTracker(daily_limit=3, max_prompt_chars=500, state_file=state_file)
    assert t1.check_and_record(req) is False
    assert t1.check_and_record(req) is False

    # Yeniden baslatma simülasyonu
    t2 = AskBudgetTracker(daily_limit=3, max_prompt_chars=500, state_file=state_file)
    assert t2.used_today == 2
    assert t2.check_and_record(req) is True  # 3/3 >= %80
    with pytest.raises(Exception) as exc_info:
        t2.check_and_record(req)
    assert "ask_daily_limit_reached" in str(getattr(exc_info.value, "code", ""))


def test_url_reader_blocks_ssrf_and_extracts_html() -> None:
    for bad in (
        "http://127.0.0.1/admin",
        "http://localhost:8000/",
        "http://192.168.1.1/status",
        "ftp://example.com/a",
        "file:///etc/passwd",
    ):
        with pytest.raises(UrlReadError):
            validate_public_url(bad, resolve_dns=False)

    title, text, truncated = extract_readable_text(
        "<html><head><title>Test &amp; Sayfa</title>"
        "<script>secret()</script></head>"
        "<body><nav>menu</nav><h1>Baslik</h1><p>Gercek icerik.</p></body></html>"
    )
    assert title == "Test & Sayfa"
    assert "secret" not in text
    assert "menu" not in text
    assert "Baslik" in text
    assert "Gercek icerik." in text
    assert truncated is False


@pytest.mark.asyncio
async def test_fetch_url_text_blocks_private_redirect() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://127.0.0.1:9000/secret"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(UrlReadError):
            await fetch_url_text(
                "https://93.184.216.34/start",
                client=client,
                resolve_dns=False,
            )


@pytest.mark.asyncio
async def test_telegram_history_notes_read_url_and_photo(tmp_path, monkeypatch) -> None:
    sent: list[dict[str, object]] = []
    chat_posts: list[dict[str, object]] = []

    def telegram_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/getFile"):
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "photos/p1.png"}}
            )
        if "/file/bot" in req.url.path:
            return httpx.Response(200, content=b"pngbytes")
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    def wrapper_handler(req: httpx.Request) -> httpx.Response:
        payload = json.loads(req.content)
        chat_posts.append(payload)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": f"Yanit-{len(chat_posts)}",
                        }
                    }
                ]
            },
        )

    async def fake_fetch(url: str, **_kwargs):
        from app.services.url_reader import ExtractedPage

        return ExtractedPage(
            url=url,
            title="Ornek Sayfa",
            text="FastAPI hizli ve modern bir Python web catisidir.",
            truncated=False,
        )

    monkeypatch.setattr("app.telegram.bot.fetch_url_text", fake_fetch)

    settings = TelegramSettings(
        _env_file=None,
        telegram_bot_token="bot-tok",
        wrapper_api_key="wrap-key",
        wrapper_base_url="https://wrapper.test",
        telegram_allowed_chat_ids="42",
    )
    notes = NoteStore(state_file=tmp_path / "notes.json")
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test",
            transport=httpx.MockTransport(wrapper_handler),
        ) as wrapper,
    ):
        bot = TelegramBot(settings, telegram, wrapper, notes=notes)

        # 1. ve 2. normal sohbet mesaji hafizayi korur; /yeni sifirlar
        await bot.handle_message({"chat": {"id": 42}, "text": "Ilk soru"})
        await bot.handle_message({"chat": {"id": 42}, "text": "Devam sorusu"})
        assert chat_posts[0]["messages"] == [{"role": "user", "content": "Ilk soru"}]
        assert chat_posts[1]["messages"] == [
            {"role": "user", "content": "Ilk soru"},
            {"role": "assistant", "content": "Yanit-1"},
            {"role": "user", "content": "Devam sorusu"},
        ]

        await bot.handle_message({"chat": {"id": 42}, "text": "/yeni"})
        await bot.handle_message({"chat": {"id": 42}, "text": "Temiz baslangic"})
        assert chat_posts[2]["messages"] == [{"role": "user", "content": "Temiz baslangic"}]

        # /not ekle + ara + sor + kalicilik
        await bot.handle_message({"chat": {"id": 42}, "text": "/not ekle Sunucu portu 8080"})
        await bot.handle_message({"chat": {"id": 42}, "text": "/not ara 8080"})
        await bot.handle_message({"chat": {"id": 42}, "text": "/not sor Port kac?"})
        assert "Sunucu portu 8080" in str(chat_posts[3]["messages"][1]["content"])

        # /oku <url>
        await bot.handle_message(
            {"chat": {"id": 42}, "text": "/oku https://example.com/docs Ozetle"}
        )
        assert "Ornek Sayfa" in str(chat_posts[4]["messages"][1]["content"])

        # Fotograf -> model="vision" + image_url
        await bot.handle_message(
            {
                "chat": {"id": 42},
                "photo": [{"file_id": "p1", "file_size": 100}],
                "caption": "Hatayi oku",
            }
        )
        assert chat_posts[5]["model"] == "vision"
        parts = chat_posts[5]["messages"][0]["content"]
        assert parts[0]["text"] == "Hatayi oku"
        assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")

    reloaded_notes = NoteStore(state_file=tmp_path / "notes.json")
    assert len(reloaded_notes.list_notes(42)) == 1
