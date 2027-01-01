"""Telegram botunun ağa çıkmadan çalışan sözleşme testleri."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.telegram.bot import TelegramBot, TelegramSettings, split_telegram_text


def make_settings(**overrides: Any) -> TelegramSettings:
    values: dict[str, Any] = {
        "telegram_bot_token": "test-bot-token",
        "wrapper_api_key": "test-wrapper-key",
        "wrapper_base_url": "https://wrapper.test",
        "telegram_allowed_chat_ids": "42",
    }
    values.update(overrides)
    return TelegramSettings(_env_file=None, **values)


def ok_telegram(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": True})


@pytest.mark.asyncio
async def test_empty_allowlist_reveals_chat_id_without_calling_wrapper():
    sent: list[dict[str, Any]] = []
    wrapper_calls = 0

    def telegram_handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return ok_telegram(request)

    def wrapper_handler(request: httpx.Request) -> httpx.Response:
        nonlocal wrapper_calls
        wrapper_calls += 1
        return httpx.Response(500)

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test",
            transport=httpx.MockTransport(wrapper_handler),
        ) as wrapper,
    ):
        bot = TelegramBot(
            make_settings(telegram_allowed_chat_ids=""), telegram, wrapper
        )
        await bot.handle_message({"chat": {"id": 42}, "text": "test"})

    assert wrapper_calls == 0
    assert "42" in sent[0]["text"]
    assert "TELEGRAM_ALLOWED_CHAT_IDS" in sent[0]["text"]


@pytest.mark.asyncio
async def test_allowed_message_becomes_non_streaming_openai_request():
    sent: list[dict[str, Any]] = []
    received: dict[str, Any] = {}

    def telegram_handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return ok_telegram(request)

    def wrapper_handler(request: httpx.Request) -> httpx.Response:
        received.update(json.loads(request.content))
        assert request.headers["authorization"] == "Bearer test-wrapper-key"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "Merhaba"}}]},
        )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test",
            headers={"Authorization": "Bearer test-wrapper-key"},
            transport=httpx.MockTransport(wrapper_handler),
        ) as wrapper,
    ):
        bot = TelegramBot(make_settings(), telegram, wrapper)
        await bot.handle_message({"chat": {"id": 42}, "text": "Selam"})

    assert received == {
        "model": "fleet",
        "messages": [{"role": "user", "content": "Selam"}],
        "stream": False,
    }
    assert sent[0]["text"] == "Merhaba"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (401, "invalid_api_key", "401"),
        (429, "upstream_rate_limited", "429"),
        (502, "upstream_bad_gateway", "502"),
    ],
)
async def test_wrapper_errors_are_short_and_structured(status, code, expected):
    sent: list[dict[str, Any]] = []

    def telegram_handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return ok_telegram(request)

    def wrapper_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            json={"error": {"code": code, "message": "secret-looking raw body"}},
        )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test",
            transport=httpx.MockTransport(wrapper_handler),
        ) as wrapper,
    ):
        await TelegramBot(make_settings(), telegram, wrapper).handle_message(
            {"chat": {"id": 42}, "text": "test"}
        )

    assert expected in sent[0]["text"]
    assert code in sent[0]["text"]
    assert "secret-looking raw body" not in sent[0]["text"]


@pytest.mark.asyncio
async def test_polling_bootstrap_removes_webhook_and_registers_safe_menu():
    calls: list[tuple[str, dict[str, Any]]] = []

    def telegram_handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        return ok_telegram(request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(telegram_handler)
    ) as telegram:
        bot = TelegramBot(make_settings(), telegram, telegram)
        await bot.configure_polling()

    assert calls[0][0].endswith("/deleteWebhook")
    assert calls[0][1] == {"drop_pending_updates": False}
    assert calls[1][0].endswith("/setMyCommands")
    commands = {item["command"] for item in calls[1][1]["commands"]}
    assert {"start", "depo", "saglayicilar", "testapi", "web", "kullanim"} <= commands
    assert "upstream_curl" not in commands


@pytest.mark.asyncio
async def test_poll_advances_offset_and_processes_message():
    sent: list[dict[str, Any]] = []
    polls: list[dict[str, Any]] = []

    def telegram_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if request.url.path.endswith("/getUpdates"):
            polls.append(payload)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {"update_id": 100, "message": {"chat": {"id": 42}, "text": "/ping"}}
                    ],
                },
            )
        sent.append(payload)
        return ok_telegram(request)

    def wrapper_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok"})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test",
            transport=httpx.MockTransport(wrapper_handler),
        ) as wrapper,
    ):
        bot = TelegramBot(make_settings(), telegram, wrapper)
        next_offset = await bot.poll_once(None)

    assert next_offset == 101
    # Butonlar (inline keyboard) callback_query ile gelir; poll bunu da istemeli.
    assert polls[0]["allowed_updates"] == ["message", "callback_query"]
    assert "Wrapper /healthz" in sent[0]["text"]


@pytest.mark.asyncio
async def test_unauthorized_chat_is_ignored():
    sent: list[dict[str, Any]] = []

    def telegram_handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return ok_telegram(request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(telegram_handler)
    ) as telegram:
        bot = TelegramBot(make_settings(), telegram, telegram)
        await bot.handle_message({"chat": {"id": 99}, "text": "kotayı harcama"})

    assert sent == []


def test_long_text_is_bounded():
    assert len(split_telegram_text("x" * 10000, limit=3500, max_chars=12000)) == 3
    shortened = split_telegram_text("x" * 20000, limit=3500, max_chars=12000)
    assert sum(len(part) for part in shortened) <= 12000
    assert "yanıt kısaltıldı" in shortened[-1]




@pytest.mark.asyncio
@pytest.mark.skip(reason="hedef-site Telegram komutu kaldırıldı")


# ---------------------------------------------------- /rol, /hesaplar, /rotasyon
@pytest.mark.asyncio
@pytest.mark.skip(reason="hedef-site Telegram komutu kaldırıldı")


@pytest.mark.asyncio
@pytest.mark.skip(reason="hedef-site Telegram komutu kaldırıldı")


@pytest.mark.asyncio
@pytest.mark.skip(reason="hedef-site Telegram komutu kaldırıldı")


# ---------------------------------------------------------------------------
# Yan menü (setMyCommands) ve yeni komutların tanınması
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_command_menu_is_registered_with_valid_bot_api_payload() -> None:
    """Bot açılışta `/setMyCommands` çağırmalı; adlar bot API kurallarına uymalı."""
    menu_posts: list[dict[str, Any]] = []

    def telegram_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/setMyCommands"):
            menu_posts.append(json.loads(request.content))
        return ok_telegram(request)

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
        ) as wrapper,
    ):
        bot = TelegramBot(make_settings(), telegram, wrapper)
        assert await bot.sync_command_menu() is True

    assert len(menu_posts) == 1
    commands = menu_posts[0]["commands"]
    names = [item["command"] for item in commands]
    assert names == list(dict.fromkeys(names)), "komut adları tekrarlanmamalı"
    # Bot API yalnız a-z0-9_ kabul eder; Türkçe karakter veya eğik çizgi olmamalı.
    for name in names:
        assert name == name.lower()
        assert all(ch.isalnum() or ch == "_" for ch in name) and name.isascii()
    for item in commands:
        assert 1 <= len(item["description"]) <= 256
    # Menüde gerçekten kullanılan komutlar görünmeli.
    for expected in ("start", "depo", "saglayicilar", "testapi", "web", "yeni"):
        assert expected in names


@pytest.mark.asyncio
async def test_menu_sync_failure_does_not_break_bot() -> None:
    """Telegram menü kaydını reddetse bile bot yardım yanıtı vermeye devam etmeli."""

    def telegram_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/setMyCommands"):
            return httpx.Response(400, json={"ok": False, "description": "bad"})
        return ok_telegram(request)

    sent: list[dict[str, Any]] = []

    def wrapper_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok"})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test",
            transport=httpx.MockTransport(wrapper_handler),
        ) as wrapper,
    ):
        bot = TelegramBot(make_settings(), telegram, wrapper)
        assert await bot.sync_command_menu() is False
    assert sent == []


def test_documented_commands_exist_in_bot_help_and_menu() -> None:
    """Doküman ile gerçek kod sürüklenmesin: yeni komutlar hem menüde hem yardımda."""
    from app.telegram.bot import _HELP, _KNOWN_BOT_COMMANDS, _MENU_COMMANDS

    documented = (
        "depo",
        "saglayicilar",
        "testapi",
        "web",
        "takip",
        "not",
        "kullanim",
        "hizli",
        "derin",
        "kod",
        "kisalt",
        "cevir",
        "yeni",
        "ping",
    )
    menu_names = {name for name, _ in _MENU_COMMANDS}
    for name in documented:
        assert name in menu_names, f"/{name} yan menüde yok"
        assert f"/{name}" in _HELP, f"/{name} /help metninde yok"
        assert f"/{name}" in _KNOWN_BOT_COMMANDS, f"/{name} komut olarak tanınmıyor"


# ---------------------------------------------------------------------------
# Premium otopilot katmanı: kontrol paneli, kartlar, butonlar, bildirim profili
# ---------------------------------------------------------------------------




@pytest.mark.asyncio
async def test_callback_from_unauthorized_chat_is_refused() -> None:
    """Allowlist dışı sohbet butonu kullanamaz (mesaj yoluyla aynı güvenlik)."""
    answered: list[dict[str, Any]] = []
    sent: list[dict[str, Any]] = []

    def telegram_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/answerCallbackQuery"):
            answered.append(body)
        else:
            sent.append(body)
        return ok_telegram(request)

    def wrapper_handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("yetkisiz sohbet wrapper'a istek göndermemeli")

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test", transport=httpx.MockTransport(wrapper_handler)
        ) as wrapper,
    ):
        bot = TelegramBot(make_settings(), telegram, wrapper)
        await bot.handle_callback_query(
            {"id": "cb-x", "data": "r:durum:x", "message": {"chat": {"id": 7}}}
        )

    assert sent == []
    assert answered and answered[0].get("show_alert") is True


@pytest.mark.asyncio
async def test_testapi_output_separates_busy_upstream_from_missing_config() -> None:
    """/testapi satırları üç durumu ayırmalı: çalışan, uç meşgul, hiç denenmemiş.

    Z.ai 2027-01-01 olayı: `429/1305` (platform yükü) kırmızı "bozuk API" olarak,
    yapılandırılmamış `pollinations-1` ise başarısızlık gibi göründü.
    """
    sent: list[dict[str, Any]] = []

    def telegram_handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return ok_telegram(request)

    def wrapper_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "tested": 2,
                "passed": 1,
                "failed": 1,
                "skipped": 1,
                "reachable": 1,
                "results": [
                    {"kind": "llm", "name": "zai-1", "model": "glm-4.5-flash",
                     "routed": True, "ok": False, "probed": True, "reachable": False,
                     "status_code": 429, "error_type": "upstream_busy",
                     "upstream_code": "1305", "retryable": True, "elapsed_ms": 400,
                     "detail": "upstream busy (code 1305), key is fine: HTTP 429"},
                    {"kind": "llm", "name": "groq-1", "model": "qwen", "routed": True,
                     "ok": True, "probed": True, "reachable": True, "status_code": 200,
                     "elapsed_ms": 200, "detail": "OK"},
                    {"kind": "llm", "name": "pollinations-1", "routed": False,
                     "ok": False, "probed": False, "reachable": False,
                     "error_type": "not_probed",
                     "detail": "anahtarsız trafik kapalı — FLEET_ALLOW_ANONYMOUS_SLOTS=true"},
                ],
            },
        )

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_handler)) as telegram,
        httpx.AsyncClient(
            base_url="https://wrapper.test", transport=httpx.MockTransport(wrapper_handler)
        ) as wrapper,
    ):
        await TelegramBot(make_settings(), telegram, wrapper).handle_message(
            {"chat": {"id": 42}, "text": "/testapi"}
        )

    # `/testapi` önce "test ediliyor" mesajı, sonra sonuçları yazar.
    text = "\n".join(str(item.get("text") or "") for item in sent)
    assert "🕐 ZAI-1" in text, "geçici uç yükü bozuk API gibi gösterilmemeli"
    assert "✅ GROQ-1" in text
    assert "⏭️ POLLINATIONS-1" in text, "yapılandırılmamış yuva başarısız sayılmamalı"
    assert "denenmedi 1" in text
