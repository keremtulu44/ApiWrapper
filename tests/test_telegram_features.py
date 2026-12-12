"""Yeni Telegram + API Deposu özellikleri: Whisper sesli not, /takip, şablonlar ve %80 uyarı."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.providers.base import BaseProvider
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType, StreamEvent
from app.services.alerting import TelegramAlerter
from app.telegram.bot import TelegramBot, TelegramSettings
from app.telegram.briefing import TR_TZ, BriefingStore
from tests.conftest import TEST_API_KEY, make_settings


class _CaptureFleetProvider(BaseProvider):
    def __init__(self, name: str = "groq-1") -> None:
        self.name = name
        self.requests: list[ChatCompletionRequest] = []

    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
        self.requests.append(request)
        yield StreamEvent(EventType.TEXT, text="tamam")
        yield StreamEvent(EventType.FINISH, finish_reason="stop")

    async def shutdown(self) -> None:
        return None


def test_ask_emits_80pct_alert_once_and_applies_output_cap() -> None:
    app = create_app(
        make_settings(
            fleet_enabled=True,
            models_file="config/models.yaml",
            groq_api_key="g1",
            groq_model="openai/gpt-oss-120b",
            ask_daily_limit=5,
            ask_max_output_tokens=1500,
            telegram_alerts_enabled=True,
            telegram_bot_token="bot-tok",
            telegram_alert_chat_id="42",
        )
    )
    with TestClient(app) as client:
        echo = _CaptureFleetProvider("groq-1")
        client.app.state.completion_service.fleet = FleetRouter([echo], ["groq-1"])
        alerter = TelegramAlerter("bot-tok", 42)
        notify_mock = AsyncMock()
        alerter.notify_event = notify_mock  # type: ignore[method-assign]
        client.app.state.alerter = alerter

        for idx in range(5):
            resp = client.post(
                "/v1/ask",
                headers={"authorization": f"Bearer {TEST_API_KEY}"},
                json={"prompt": f"istek {idx}"},
            )
            assert resp.status_code == 200

        assert all(req.max_tokens == 1500 for req in echo.requests)
        # %80 esigi (5 * 0.8 = 4) yalniz 1 kez uyari uretir.
        assert notify_mock.await_count == 1
        call_args = notify_mock.await_args
        assert call_args is not None
        assert call_args.args[0] == "ask_budget_80pct"
        assert "4/5" in call_args.args[1]


def test_audio_transcriptions_fails_over_to_second_groq_key() -> None:
    app = create_app(
        make_settings(
            fleet_enabled=True,
            models_file="config/models.yaml",
            groq_api_key="g1",
            groq_api_key_2="g2",
            groq_model="openai/gpt-oss-120b",
        )
    )

    seen_auth: list[str] = []

    def groq_handler(req: httpx.Request) -> httpx.Response:
        seen_auth.append(req.headers.get("authorization", ""))
        if len(seen_auth) == 1:
            return httpx.Response(429, text="rate limit")
        return httpx.Response(200, json={"text": "Merhaba sesli not"})

    with TestClient(app) as client:
        client.app.state.audio_http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(groq_handler)
        )
        resp = client.post(
            "/v1/audio/transcriptions",
            headers={"authorization": f"Bearer {TEST_API_KEY}"},
            files={"file": ("note.ogg", b"ogg-bytes", "audio/ogg")},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["text"] == "Merhaba sesli not"
    assert body["provider"] == "groq-2"
    assert seen_auth == ["Bearer g1", "Bearer g2"]


@pytest.mark.asyncio
async def test_telegram_voice_transcribes_and_summarizes() -> None:
    sent: list[dict[str, object]] = []
    chat_posts: list[dict[str, object]] = []

    def telegram_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/getFile"):
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "voice/v1.ogg"}}
            )
        if "/file/bot" in req.url.path:
            return httpx.Response(200, content=b"fake-ogg-audio")
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    def wrapper_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/audio/transcriptions":
            return httpx.Response(200, json={"text": "Yarin saat onda toplanti var."})
        if req.url.path == "/v1/chat/completions":
            payload = json.loads(req.content)
            chat_posts.append(payload)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"role": "assistant", "content": "• Toplantı 10:00"}}
                    ]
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
        await bot.handle_message(
            {"chat": {"id": 42}, "voice": {"file_id": "v1", "file_size": 100}}
        )

    assert "Yarin saat onda toplanti var." in str(sent[0]["text"])
    assert sent[1]["text"] == "• Toplantı 10:00"
    assert chat_posts[0]["messages"][0]["role"] == "system"


@pytest.mark.asyncio
async def test_telegram_prompt_modes_and_briefing_scheduler(tmp_path) -> None:
    sent: list[dict[str, object]] = []
    chat_posts: list[dict[str, object]] = []

    def telegram_handler(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    def wrapper_handler(req: httpx.Request) -> httpx.Response:
        payload = json.loads(req.content)
        chat_posts.append(payload)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "OK-Yanit"}}]},
        )

    settings = TelegramSettings(
        _env_file=None,
        telegram_bot_token="bot-tok",
        wrapper_api_key="wrap-key",
        wrapper_base_url="https://wrapper.test",
        telegram_allowed_chat_ids="42",
    )
    store = BriefingStore(state_file=tmp_path / "briefings.json")
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test",
            transport=httpx.MockTransport(wrapper_handler),
        ) as wrapper,
    ):
        bot = TelegramBot(settings, telegram, wrapper, briefings=store)

        # Sablon komutlari
        await bot.handle_message({"chat": {"id": 42}, "text": "/cevir Hello world"})
        await bot.handle_message({"chat": {"id": 42}, "text": "/kisalt Uzun metin"})
        assert chat_posts[0]["messages"][0]["role"] == "system"
        assert "çevir" in chat_posts[0]["messages"][0]["content"].lower()
        assert "özetle" in chat_posts[1]["messages"][0]["content"].lower()

        # /takip ekle + saat + simdi + zamanlayici kontrolu
        await bot.handle_message({"chat": {"id": 42}, "text": "/takip ekle Borsa İstanbul"})
        await bot.handle_message({"chat": {"id": 42}, "text": "/takip saat 09:00, 20:00"})
        await bot.handle_message({"chat": {"id": 42}, "text": "/takip simdi"})
        assert chat_posts[2]["model"] == "web"
        assert "Borsa İstanbul" in chat_posts[2]["messages"][0]["content"]

        # Zamanlayici 09:00 TR'de 1 kez calisir, ayni dakikada tekrar etmez
        due_time = datetime(2026, 12, 2, 9, 0, tzinfo=TR_TZ)
        first_run = await bot.maybe_run_due_briefings(now=due_time)
        second_run = await bot.maybe_run_due_briefings(now=due_time)
        assert first_run == 1
        assert second_run == 0
        assert chat_posts[3]["model"] == "web"

    # Diskten yeniden yukleme kaliciligi korur
    reloaded = BriefingStore(state_file=tmp_path / "briefings.json")
    assert reloaded.get(42).topics == ["Borsa İstanbul"]
    assert reloaded.get(42).times == ["09:00", "20:00"]


def test_unified_telegram_command_menu_matches_known_commands() -> None:
    from app.telegram.bot import (
        _KNOWN_BOT_COMMANDS,
        _TELEGRAM_COMMAND_MENU,
        _menu_command_payload,
    )

    assert list(_TELEGRAM_COMMAND_MENU) == _menu_command_payload()
    names = {item["command"] for item in _TELEGRAM_COMMAND_MENU}
    for required in (
        "start",
        "depo",
        "saglayicilar",
        "testapi",
        "web",
        "oku",
        "takip",
        "not",
        "kullanim",
    ):
        assert required in names
    assert "hesaplar" not in names
    for name in names:
        assert f"/{name}" in _KNOWN_BOT_COMMANDS


@pytest.mark.asyncio
async def test_depo_hub_card_and_inline_callbacks(tmp_path) -> None:
    from app.telegram.notes import NoteStore

    sent: list[dict[str, object]] = []
    acks: list[dict[str, object]] = []
    probe_requests: list[dict[str, str]] = []

    def telegram_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if req.url.path.endswith("/answerCallbackQuery"):
            acks.append(body)
        else:
            sent.append(body)
        return httpx.Response(200, json={"ok": True, "result": True})

    def wrapper_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/admin/providers/test":
            probe_requests.append(dict(req.url.params))
            return httpx.Response(
                200,
                json={
                    "tested": 2,
                    "passed": 1,
                    "failed": 1,
                    "reachable": 2,
                    "results": [
                        {
                            "kind": "llm",
                            "name": "groq-1",
                            "model": "openai/gpt-oss-120b",
                            "ok": True,
                            "reachable": True,
                            "routed": True,
                            "elapsed_ms": 321,
                            "detail": "OK",
                        },
                        {
                            "kind": "llm",
                            "name": "cloudflare-1",
                            "model": "@cf/zai-org/glm-4.7-flash",
                            "ok": False,
                            "reachable": True,
                            "routed": False,
                            "status_code": 200,
                            "error_type": "empty_response",
                            "finish_reason": "length",
                            "elapsed_ms": 400,
                        },
                    ],
                },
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
                            "cooldown_seconds": 0,
                            "daily_used": 3,
                            "daily_cap": 1000,
                            "successes": 66,
                            "failures": 8,
                        }
                    ],
                    "web_search": {
                        "enabled": True,
                        "providers": [{"name": "exa-1", "daily_attempts": 1}],
                    },
                    "ask_budget": {
                        "used_today": 2,
                        "daily_limit": 15,
                        "max_prompt_chars": 7500,
                        "chars_today": 140,
                    },
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "Brifing OK"}}]},
        )

    settings = TelegramSettings(
        _env_file=None,
        telegram_bot_token="bot-tok",
        wrapper_api_key="wrap-key",
        wrapper_base_url="https://wrapper.test",
        telegram_allowed_chat_ids="42",
        state_dir=str(tmp_path),
    )
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test",
            transport=httpx.MockTransport(wrapper_handler),
        ) as wrapper,
    ):
        bot = TelegramBot(
            settings,
            telegram,
            wrapper,
            briefings=BriefingStore(state_file=tmp_path / "briefings.json"),
            notes=NoteStore(state_file=tmp_path / "notes.json"),
        )
        bot.briefings.add_topic(42, "Yapay zeka")
        bot.notes.add_note(42, "Not ornegi")

        await bot.handle_message({"chat": {"id": 42}, "text": "/depo"})
        depo_msg = sent[-1]
        assert "API DEPOSU KOMUTA KARTI" in str(depo_msg["text"])
        assert "1/1 yuva hazır" in str(depo_msg["text"])
        assert "reply_markup" in depo_msg
        assert "**" not in str(depo_msg["text"])

        await bot.handle_message({"chat": {"id": 42}, "text": "/testapi groq 1"})
        assert probe_requests == [{"group": "all", "name": "groq-1"}]
        assert any("✅ GROQ-1" in str(m.get("text") or "") for m in sent)
        assert any("⚠️ CLOUDFLARE-1" in str(m.get("text") or "") for m in sent)
        assert any(
            "CLOUDFLARE-1" in str(m.get("text") or "")
            and "aktif filoda değil" in str(m.get("text") or "")
            for m in sent
        )
        assert any(
            "API erişilebilir ama görünür metin yok" in str(m.get("text") or "")
            for m in sent
        )

        for cb_id, cb_data in (
            ("c1", "r:saglayicilar:-"),
            ("c2", "r:kullanim:-"),
            ("c3", "r:takip:-"),
            ("c4", "r:not:-"),
            ("c5", "r:takip_simdi:-"),
            ("c6", "r:yeni:-"),
            ("c7", "r:depo:-"),
        ):
            await bot.handle_callback_query(
                {
                    "id": cb_id,
                    "data": cb_data,
                    "message": {"chat": {"id": 42}},
                }
            )

    assert len(acks) == 7
    texts = [str(m.get("text") or "") for m in sent]
    assert any("Ücretsiz sağlayıcı filosu" in t for t in texts)
    assert any(
        "bugün 3/1000 · toplam başarı 66 · toplam hata 8" in t for t in texts
    )
    assert any("API Deposu Günlük Kullanım Özeti" in t for t in texts)
    assert any("Otomatik /web Brifingi" in t for t in texts)
    assert any("Kişisel Not Kasası" in t for t in texts)
    assert any("Brifing OK" in t for t in texts)
    assert any("Sohbet hafızası sıfırlandı" in t for t in texts)
    for msg in sent:
        assert "**" not in str(msg.get("text") or "")
        assert "`/" not in str(msg.get("text") or "")



@pytest.mark.asyncio
async def test_second_poller_gets_409_and_warns_once_without_spinning() -> None:
    """Aynı token iki süreçte: 409 ayrı olayla loglanır, saniyede bir dönmez.

    Dağıtım denetiminde bulundu: gömülü bot (web servisi) ile ayrı
    `Dockerfile.telegram` worker'ı aynı token'ı kullanırsa ikisi de "çalışıyor"
    görünür, komutlar rastgele birine gider.
    """
    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        if "getUpdates" in str(request.url):
            calls["n"] += 1
            return httpx.Response(409, json={"ok": False, "error_code": 409,
                                             "description": "Conflict"})
        return httpx.Response(200, json={"ok": True, "result": None})

    telegram = httpx.AsyncClient(base_url="https://telegram.test",
                                 transport=httpx.MockTransport(handler))
    wrapper = httpx.AsyncClient(base_url="http://wrapper.test",
                                transport=httpx.MockTransport(handler))
    settings = TelegramSettings(
        _env_file=None,
        telegram_bot_token="123:abc",
        wrapper_base_url="http://wrapper.test",
        wrapper_api_key="k",
        state_dir="",
    )
    bot = TelegramBot(settings, telegram, wrapper)

    with pytest.raises(RuntimeError) as excinfo:
        await bot.poll_once(None)

    assert "conflict" in str(excinfo.value).lower()
    assert calls["n"] == 1
    await telegram.aclose()
    await wrapper.aclose()
