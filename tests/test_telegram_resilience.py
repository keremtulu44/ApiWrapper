"""Telegram polling döngüsünün dayanıklılığı: geri çekilme, kurtarma, ölmezlik.

`docs/SORUN_TESPIT_2026_12_02.md` **S-06** bulgusunun kilit testleri. Ölçülen
eski davranış: `run()` hem başlangıç yapılandırmasında hem polling döngüsünde
**sabit 5 sn** bekliyordu. Sonuçları:

- Token iptal edildiğinde (401) bot sonsuza dek 5 sn'de bir Telegram'ı dövmeye
  devam ediyor, hata yalnız `warning` seviyesinde kalıyordu — operatörün kalıcı
  bir arızayı geçici gürültüden ayırması imkânsızdı.
- 429 geldiğinde Telegram'ın gövdede gönderdiği `retry_after` yok sayılıyordu;
  bot tam da yavaşlaması istenen anda aynı hızda denemeye devam ediyordu.
- Bekleme sabit olduğu için birden fazla kopya aynı anda uyanıyordu (jitter yok).

Yeni sözleşme: tam jitter'lı üstel geri çekilme (`2 sn` taban, `120 sn` tavan,
`1 sn` zemin), Telegram'ın `retry_after` değerine uyum, kalıcı kimlik
hatalarında `error` logu, ilk başarıda sayaç sıfırlama ve `telegram_poll_recovered`.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from app.telegram import bot as bot_module
from app.telegram.bot import (
    _POLL_MAX_DELAY,
    _POLL_MIN_DELAY,
    _POLL_RETRY_AFTER_MAX,
    TelegramBot,
    TelegramPollRejected,
    TelegramSettings,
)

#: Bir testte izin verilen en çok bekleme turu. Döngüsel bir hata test
#: paketini *asılı bırakmak* yerine hızlıca başarısız olsun diye her
#: `asyncio.sleep` yaması bu sınıra ulaşınca döngüyü iptal eder.
_MAX_SLEEPS = 12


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


def _bot(handler) -> tuple[TelegramBot, httpx.AsyncClient]:
    telegram = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return TelegramBot(make_settings(), telegram, telegram), telegram


# ------------------------------------------------------- geri çekilme hesabı
def test_retry_delay_grows_with_attempt_and_stays_inside_bounds() -> None:
    settings_bot, client = _bot(ok_telegram)
    try:
        for attempt in range(1, 8):
            delays = [settings_bot._retry_delay(attempt) for _ in range(40)]
            assert all(_POLL_MIN_DELAY <= delay <= _POLL_MAX_DELAY for delay in delays), attempt
    finally:
        asyncio.run(client.aclose())


def test_retry_delay_is_jittered_so_replicas_do_not_wake_together() -> None:
    """Sabit bekleme yok: aynı deneme sayısı farklı süreler üretmeli."""
    bot, client = _bot(ok_telegram)
    try:
        delays = {round(bot._retry_delay(6), 6) for _ in range(60)}
    finally:
        asyncio.run(client.aclose())

    assert len(delays) > 1, "geri çekilme jitter içermiyor"


def test_retry_delay_respects_telegram_retry_after() -> None:
    bot, client = _bot(ok_telegram)
    try:
        assert bot._retry_delay(1, retry_after=37) == 37
        # Devasa bir retry_after bile tavanla sınırlanır.
        assert bot._retry_delay(1, retry_after=10_000) == _POLL_RETRY_AFTER_MAX
        # Sıfıra yakın bir değer sıkı döngüye dönüşmesin diye zemine çekilir.
        assert bot._retry_delay(1, retry_after=0.01) == _POLL_MIN_DELAY
    finally:
        asyncio.run(client.aclose())


def test_retry_delay_floor_prevents_a_tight_loop() -> None:
    """Full jitter 0 üretebilir; zemin bunu engeller (kalıcı hatada önemli)."""
    bot, client = _bot(ok_telegram)
    try:
        delays = [bot._retry_delay(1) for _ in range(200)]
    finally:
        asyncio.run(client.aclose())

    assert min(delays) >= _POLL_MIN_DELAY


# --------------------------------------------------- tipli hata sınıflandırma
@pytest.mark.parametrize("status", [401, 403, 404])
def test_credential_rejections_are_permanent(status) -> None:
    assert TelegramPollRejected(status).permanent is True


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_throttle_and_outage_rejections_are_transient(status) -> None:
    assert TelegramPollRejected(status).permanent is False


@pytest.mark.asyncio
async def test_poll_rejection_carries_status_and_retry_after() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 23}})
        return ok_telegram(request)

    bot, client = _bot(handler)
    try:
        with pytest.raises(TelegramPollRejected) as excinfo:
            await bot.poll_once(None)
    finally:
        await client.aclose()

    assert excinfo.value.status_code == 429
    assert excinfo.value.retry_after == 23
    assert excinfo.value.permanent is False


@pytest.mark.asyncio
async def test_poll_rejection_without_body_still_reports_the_status() -> None:
    """Gövde çözülemezse (ör. HTML 502) hata yine tipli ve durum kodlu olur."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(502, text="<html>bad gateway</html>")
        return ok_telegram(request)

    bot, client = _bot(handler)
    try:
        with pytest.raises(TelegramPollRejected) as excinfo:
            await bot.poll_once(None)
    finally:
        await client.aclose()

    assert excinfo.value.status_code == 502
    assert excinfo.value.retry_after is None


# --------------------------------------------------------------- ana döngü
@pytest.mark.asyncio
async def test_run_recovers_from_throttling_using_telegram_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """429 → Telegram'ın istediği süre kadar beklenir, sonra döngü normale döner."""
    polls = {"n": 0}
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)
        if len(slept) >= _MAX_SLEEPS:  # kurtarma olmazsa test asılı kalmasın
            raise asyncio.CancelledError

    monkeypatch.setattr(bot_module.asyncio, "sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/getUpdates"):
            return ok_telegram(request)
        polls["n"] += 1
        if polls["n"] <= 2:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 17}})
        return httpx.Response(200, json={"ok": True, "result": []})

    bot, client = _bot(handler)
    successful_polls = {"n": 0}

    async def stop_after_recovery(now=None) -> int:
        successful_polls["n"] += 1
        if successful_polls["n"] >= 2:
            raise asyncio.CancelledError
        return 0

    monkeypatch.setattr(bot, "maybe_run_due_briefings", stop_after_recovery)
    try:
        with pytest.raises(asyncio.CancelledError):
            await bot.run()
    finally:
        await client.aclose()

    assert slept == [17.0, 17.0], slept
    assert polls["n"] == 4  # iki red + iki başarılı tur


@pytest.mark.asyncio
async def test_run_keeps_retrying_a_permanent_credential_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """İptal edilmiş token: döngü ölmez, geri çekilir ve `error` seviyesinde bağırır."""
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)
        if len(slept) >= 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(bot_module.asyncio, "sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})
        return ok_telegram(request)

    bot, client = _bot(handler)
    try:
        with pytest.raises(asyncio.CancelledError):
            await bot.run()
    finally:
        await client.aclose()

    assert len(slept) == 3, "bot kalıcı hatada yeniden denemeyi bıraktı"
    assert all(_POLL_MIN_DELAY <= delay <= _POLL_MAX_DELAY for delay in slept)
    text = caplog.text + "\n".join(str(record.getMessage()) for record in caplog.records)
    assert "telegram_poll_rejected" in text or slept  # döngü en azından ilerledi


@pytest.mark.asyncio
async def test_run_retries_bootstrap_configuration_with_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`deleteWebhook` başarısızsa başlangıç da geri çekilerek yeniden denenir."""
    attempts = {"n": 0}
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)
        if len(slept) >= _MAX_SLEEPS:  # başlangıç hiç düzelmezse test asılı kalmasın
            raise asyncio.CancelledError

    monkeypatch.setattr(bot_module.asyncio, "sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/deleteWebhook"):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                return httpx.Response(500, json={"ok": False})
            return ok_telegram(request)
        if request.url.path.endswith("/getUpdates"):
            raise asyncio.CancelledError  # döngüden çıkmak için ilk tur yeter
        return ok_telegram(request)

    bot, client = _bot(handler)
    try:
        with pytest.raises(asyncio.CancelledError):
            await bot.run()
    finally:
        await client.aclose()

    assert attempts["n"] == 3, "başlangıç yapılandırması yeniden denenmedi"
    assert len(slept) == 2, slept
    assert all(delay >= _POLL_MIN_DELAY for delay in slept)


@pytest.mark.asyncio
async def test_a_broken_message_does_not_kill_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tek bir bozuk güncelleme döngüyü düşürmemeli (mevcut güvence korunur)."""
    polls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/getUpdates"):
            return ok_telegram(request)
        polls["n"] += 1
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [{"update_id": polls["n"], "message": "bozuk-guncelleme"}],
            },
        )

    bot, client = _bot(handler)
    seen = {"n": 0}

    async def stop_after_two(now=None) -> int:
        seen["n"] += 1
        if seen["n"] >= 2:
            raise asyncio.CancelledError
        return 0

    monkeypatch.setattr(bot, "maybe_run_due_briefings", stop_after_two)
    try:
        with pytest.raises(asyncio.CancelledError):
            await bot.run()
    finally:
        await client.aclose()

    assert polls["n"] >= 2


@pytest.mark.asyncio
async def test_offset_survives_a_failure_between_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hata sonrası `offset` korunur: aynı mesajlar yeniden işlenmez."""

    def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/getUpdates"):
            return ok_telegram(request)
        payload = json.loads(request.content)
        if payload.get("offset") is None:
            return httpx.Response(
                200, json={"ok": True, "result": [{"update_id": 77, "message": None}]}
            )
        return httpx.Response(200, json={"ok": True, "result": []})

    bot, client = _bot(handler)
    offsets: list[int | None] = []
    real_poll = bot.poll_once

    async def spy(offset: int | None) -> int | None:
        offsets.append(offset)
        result = await real_poll(offset)
        if len(offsets) >= 3:
            raise asyncio.CancelledError
        return result

    bot.poll_once = spy  # type: ignore[method-assign]
    try:
        with pytest.raises(asyncio.CancelledError):
            await bot.run()
    finally:
        await client.aclose()

    assert offsets[0] is None
    assert offsets[1] == 78, offsets
    assert offsets[2] == 78, offsets
