"""`POST /v1/ask` sözleşmesi: `wait` / `done` / `problem` (filo `respx` ile taklit edilir).

Zamanlamaya ve istemci kopmasına dayanan davranışlar gerçek soket üzerinde
`tests/test_power_features.py` içinde sınanır; burada içerik ve durum mantığı var.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.api.v1.ask import AskRequest, build_chat_request
from app.core.config import Settings
from app.core.errors import InvalidRequestError
from app.main import create_app
from app.services.alerting import TelegramAlerter
from tests.conftest import (
    PROVIDER_URL_REGEX,
    TEST_API_KEY,
    make_settings,
    sse_stream,
)

#: Kota penceresi dolduğunda sağlayıcının döndürdüğü 429 gövdesi.
QUOTA_BODY = b'{"error":"rate limit reached for requests"}'


def fleet_route(router=respx):
    return router.post(url__regex=PROVIDER_URL_REGEX)


def ok_response(*chunks: str) -> httpx.Response:
    return httpx.Response(200, content=sse_stream(*(chunks or ("Merhaba", " dünya"))))


def ask(client: TestClient, payload: dict | None = None, **kwargs):
    """İsteği atar; (HTTP cevabı, `data:` satırlarının çözülmüş hali) döndürür."""
    response = client.post(
        "/v1/ask", json=payload if payload is not None else {"prompt": "soru"}, **kwargs
    )
    lines = [
        json.loads(line[5:].strip())
        for line in response.text.splitlines()
        if line.startswith("data:")
    ]
    return response, lines


def make_client(**overrides) -> Iterator[TestClient]:
    app = create_app(make_settings(**overrides))
    with TestClient(app) as test_client:
        test_client.headers.update({"Authorization": f"Bearer {TEST_API_KEY}"})
        yield test_client


@pytest.fixture
def fast_client() -> Iterator[TestClient]:
    """İşaret süreleri kısaltılmış istemci (30 sn / 15 sn yerine 50 ms / 50 ms)."""
    yield from make_client(ask_first_wait_seconds=0.05, ask_wait_interval_seconds=0.05)


class RecordingAlerter(TelegramAlerter):
    """Gerçek bildirim politikası; yalnız Telegram'a gönderim yerine kayıt tutar."""

    def __init__(self) -> None:
        super().__init__("123:test-token", 42, repeat_seconds=21600)
        self.sent: list[str] = []

    async def send(self, text: str, *, label: str | None = None) -> bool:
        self.sent.append(text)
        return True


def attach_alerter(client: TestClient) -> RecordingAlerter:
    alerter = RecordingAlerter()
    client.app.state.alerter = alerter
    return alerter


def drain(client: TestClient) -> None:
    """Arka plandaki bildirim görevlerinin bitmesini bekler."""
    deadline = time.monotonic() + 2
    while len(client.app.state.tasks) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(client.app.state.tasks) == 0


# ------------------------------------------------------------------- done
@respx.mock
def test_answer_arrives_whole_in_a_single_done_line(client):
    """Metin tek parça gelir; hızlı cevapta hiç `wait` yoktur."""
    fleet_route().mock(return_value=ok_response("Alarm ", "özeti: ", "her şey yolunda."))

    response, lines = ask(client, {"prompt": "durum nedir?"})

    assert response.status_code == 200
    assert [line["status"] for line in lines] == ["done"]
    assert lines[0]["text"] == "Alarm özeti: her şey yolunda."
    assert lines[0]["model"] == "test-model"
    assert lines[0]["id"].startswith("req_")
    assert "wait" not in response.text


@respx.mock
def test_unicode_and_newlines_survive_in_the_single_line(client):
    answer = "satır 1\nsatır 2 😀 ğüşöç"
    fleet_route().mock(return_value=ok_response(answer))

    response, lines = ask(client)

    assert lines[0]["text"] == answer
    # Satır hiçbir okuyucuda bölünmez: gövdenin tamamı ASCII.
    assert response.text.isascii()


@respx.mock
def test_prompt_is_forwarded_to_fleet(client):
    route = fleet_route().mock(return_value=ok_response("tamam"))

    ask(client, {"prompt": "bütçe nasıl gidiyor?"})

    sent = json.loads(route.calls[0].request.content.decode())
    assert sent["messages"] == [{"role": "user", "content": "bütçe nasıl gidiyor?"}]
    assert sent["stream"] is True


@respx.mock
def test_model_can_be_chosen_or_defaulted(client):
    route = fleet_route().mock(return_value=ok_response("tamam"))

    ask(client, {"prompt": "x", "model": "second-model"})

    assert json.loads(route.calls[0].request.content.decode())["model"]


def test_default_model_comes_from_settings():
    settings = make_settings(ask_default_model="fleet")
    request = build_chat_request(AskRequest(prompt="x"), settings)
    assert request.model == "fleet"


@respx.mock
def test_wait_lines_come_first_then_exactly_one_done(fast_client):
    async def slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.25)
        return ok_response()

    fleet_route().mock(side_effect=slow)

    _, lines = ask(fast_client)

    statuses = [line["status"] for line in lines]
    assert statuses.count("done") == 1
    assert statuses[-1] == "done"
    assert "wait" in statuses


@respx.mock
def test_wait_line_carries_only_status_and_elapsed(fast_client):
    async def slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.2)
        return ok_response()

    fleet_route().mock(side_effect=slow)

    _, lines = ask(fast_client)

    waits = [line for line in lines if line["status"] == "wait"]
    assert waits
    assert all(set(line) == {"status", "elapsed"} for line in waits)


# ---------------------------------------------------------------- problem
FAILURES = {
    "quota_429": lambda: httpx.Response(429, content=QUOTA_BODY),
    "rate_429": lambda: httpx.Response(429, content=b'{"error":"prompt failed"}'),
    "auth_401": lambda: httpx.Response(401, content=b'{"error":"unauthorized"}'),
    "server_500": lambda: httpx.Response(500, content=b"internal error"),
    "network": lambda: httpx.ConnectError("connection refused"),
    "timeout": lambda: httpx.ReadTimeout("read timed out"),
}


@pytest.mark.parametrize("failure", sorted(FAILURES))
@respx.mock
def test_every_serious_failure_looks_the_same_from_outside(client, failure):
    """Karşı sistem nedeni görmez: her arıza HTTP 200 + tek `problem` satırıdır."""
    outcome = FAILURES[failure]()
    if isinstance(outcome, Exception):
        fleet_route().mock(side_effect=outcome)
    else:
        fleet_route().mock(return_value=outcome)

    response, lines = ask(client)

    assert response.status_code == 200
    assert len(lines) == 1
    assert lines[0]["status"] == "problem"
    assert set(lines[0]) == {"status", "id"}
    # Gövdede arızanın türünü ele veren hiçbir şey yok. (İstek kimliği rastgele
    # harf/rakamdır; tesadüfen "429" içermesin diye karşılaştırmadan çıkarılır.)
    body = response.text.replace(lines[0]["id"], "").lower()
    assert body.split() == [":", "ok", "data:", '{"status":"problem","id":""}']
    for leak in ("quota", "429", "401", "500", "limit", "upstream", "timeout",
                 "unauthorized", "error"):
        assert leak not in body, leak


@respx.mock
def test_empty_answer_is_a_problem(client):
    """Boş cevap `done` sayılmaz: alarm sistemi boş metinle yetinmesin, yedeğe geçsin."""
    fleet_route().mock(return_value=httpx.Response(200, content=sse_stream()))

    _, lines = ask(client)

    assert [line["status"] for line in lines] == ["problem"]


@respx.mock
def test_whitespace_only_answer_is_a_problem(client):
    fleet_route().mock(return_value=ok_response("  \n", "\t "))

    _, lines = ask(client)

    assert [line["status"] for line in lines] == ["problem"]


@respx.mock
def test_request_deadline_turns_a_hanging_fleet_into_problem():
    """İstek başına süre sınırı (canlıda 180 sn) dolunca beklemek yerine `problem`."""

    async def hang(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return ok_response()

    fleet_route().mock(side_effect=hang)
    for client in make_client(ask_request_timeout_seconds=0.15):
        started = time.monotonic()
        _, lines = ask(client)
        elapsed = time.monotonic() - started

        assert [line["status"] for line in lines] == ["problem"]
        assert elapsed < 2.0


# ------------------------------------------------- çağıranın kendi hataları
def test_missing_prompt_is_rejected_before_any_stream(client):
    response = client.post("/v1/ask", json={})
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert "prompt" in response.json()["error"]["message"]


def test_blank_prompt_is_rejected(client):
    response = client.post("/v1/ask", json={"prompt": "   "})
    assert response.status_code == 400


def test_prompt_and_messages_together_are_rejected(client):
    response = client.post(
        "/v1/ask",
        json={"prompt": "x", "messages": [{"role": "user", "content": "y"}]},
    )
    assert response.status_code == 400


def test_unknown_model_is_rejected_with_404(client):
    response = client.post("/v1/ask", json={"prompt": "x", "model": "ghost"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


def test_api_key_is_required(client):
    response = client.post("/v1/ask", json={"prompt": "x"}, headers={"Authorization": ""})
    assert response.status_code == 401


@respx.mock
def test_callers_own_mistakes_do_not_count_as_an_outage(client):
    """Bozuk istek arıza kaydı açmaz, filoya da ulaşmaz."""
    route = fleet_route().mock(return_value=ok_response())
    alerter = attach_alerter(client)

    client.post("/v1/ask", json={})
    client.post("/v1/ask", json={"prompt": "x", "model": "ghost"})
    drain(client)

    assert route.call_count == 0
    assert alerter.policy.state.active_key is None

    # Arıza kaydı açılmadığı için sonraki sağlıklı istek "düzeldi" demez.
    _, lines = ask(client)
    drain(client)
    assert lines[0]["status"] == "done"
    assert not any("yeniden çalışıyor" in message for message in alerter.sent)


def test_wrong_api_key_is_reported_to_the_operator_once(client):
    """Karşı sistem yanlış anahtarla gelirse her sorusu sessizce yedeğe gider;
    operatör bunu ilk istekte öğrenmeli — ama her istekte değil."""
    alerter = attach_alerter(client)

    for _ in range(3):
        response = client.post(
            "/v1/ask", json={"prompt": "x"}, headers={"Authorization": "Bearer sk-yanlis"}
        )
        assert response.status_code == 401
    drain(client)

    assert len(alerter.sent) == 1
    message = alerter.sent[0]
    assert "REDDEDİLDİ" in message
    assert "[invalid_api_key]" in message
    assert "KURULUM HATASI" in message
    assert "HTTP 401" in message
    assert "ASK_API_KEYS" in message  # ne yapılacağı
    assert "sk-yanlis" not in message  # anahtar mesaja yazılmaz


def test_each_kind_of_rejection_is_reported_separately(client):
    alerter = attach_alerter(client)

    blank = client.post("/v1/ask", json={"prompt": "   "})
    unknown = client.post("/v1/ask", json={"prompt": "x", "model": "ghost"})
    keyless = client.post("/v1/ask", json={"prompt": "x"}, headers={"Authorization": ""})
    drain(client)

    assert (blank.status_code, unknown.status_code, keyless.status_code) == (400, 404, 401)
    assert len(alerter.sent) == 3
    joined = "\n---\n".join(alerter.sent)
    assert "[invalid_request]" in joined
    assert "'prompt' must be a non-empty string" in joined  # sunucunun kendi cevabı
    assert "[model_not_found]" in joined and "ASK_DEFAULT_MODEL" in joined
    assert "[missing_api_key]" in joined
    assert all("REDDEDİLDİ" in message for message in alerter.sent)


def test_repeated_rejections_are_counted_in_the_next_report():
    for client in make_client():
        alerter = attach_alerter(client)
        blank = {"prompt": " "}
        client.post("/v1/ask", json=blank)
        client.post("/v1/ask", json=blank)
        client.post("/v1/ask", json=blank)
        drain(client)
        assert len(alerter.sent) == 1

        # Bir saat geçmiş gibi: aynı tür yeniden yazılır ve aradakileri sayar.
        for code in list(alerter._event_sent_at):
            alerter._event_sent_at[code] -= 3601
        client.post("/v1/ask", json=blank)
        drain(client)

        assert len(alerter.sent) == 2
        assert "aynı türden 2 olay daha oldu" in alerter.sent[1]


@respx.mock
def test_oversized_prompt_is_rejected_before_the_fleet():
    """Uzunluk sınırı akış başlamadan HTTP 413 ile reddedilir."""
    route = fleet_route().mock(return_value=ok_response())
    for client in make_client(max_prompt_chars=20):
        alerter = attach_alerter(client)

        response, lines = ask(client, {"prompt": "x" * 200})
        drain(client)

        assert response.status_code == 413
        assert lines == []
        assert route.call_count == 0
        assert alerter.policy.state.active_key is None
        # Filo arızası değil: yalnız seyreltilmiş bir yerel uyarı yazılır.
        assert len(alerter.sent) == 1
        assert "[payload_too_large]" in alerter.sent[0]


def test_rejections_on_the_chat_endpoint_are_not_reported(client):
    """Bildirim yalnız `/v1/ask` içindir; sohbet ucunun istemcisi hatayı kendi görür."""
    alerter = attach_alerter(client)

    response = client.post(
        "/v1/chat/completions",
        json={"model": "ghost", "messages": [{"role": "user", "content": "x"}]},
    )
    drain(client)

    assert response.status_code == 404
    assert alerter.sent == []


@respx.mock
def test_ask_also_answers_without_the_v1_prefix(client):
    """Taban adres `/v1` ile ya da `/v1`'siz verilmiş olsun, uç bulunur."""
    fleet_route().mock(return_value=ok_response())

    response = client.post("/ask", json={"prompt": "x"})

    assert response.status_code == 200
    assert '"status":"done"' in response.text


# ---------------------------------------------- yalnız /v1/ask için anahtar
ASK_ONLY_KEY = "sk-ask-only-key"


@pytest.fixture
def scoped_client() -> Iterator[TestClient]:
    """`ASK_API_KEYS` tanımlı servis; istemcinin varsayılan anahtarı YOK."""
    app = create_app(make_settings(ask_api_keys=[ASK_ONLY_KEY]))
    with TestClient(app) as test_client:
        yield test_client


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@respx.mock
def test_ask_only_key_works_on_ask(scoped_client):
    fleet_route().mock(return_value=ok_response("tamam"))

    response = scoped_client.post("/v1/ask", json={"prompt": "x"}, headers=bearer(ASK_ONLY_KEY))

    assert response.status_code == 200
    assert '"status":"done"' in response.text


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("POST", "/v1/chat/completions", {"model": "test-model", "messages": []}),
        ("POST", "/v1/completions", {"model": "test-model", "prompt": "x"}),
        ("GET", "/v1/models", None),
        ("GET", "/v1/admin/providers", None),
        ("GET", "/v1/admin/config", None),
    ],
)
def test_ask_only_key_opens_nothing_else(scoped_client, method, path, payload):
    """Karşı sisteme verilen anahtar sohbet ve yönetim uçlarını çağıramaz."""
    response = scoped_client.request(method, path, json=payload, headers=bearer(ASK_ONLY_KEY))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


@respx.mock
def test_regular_keys_keep_working_on_ask(scoped_client):
    fleet_route().mock(return_value=ok_response("tamam"))

    response = scoped_client.post("/v1/ask", json={"prompt": "x"}, headers=bearer(TEST_API_KEY))

    assert response.status_code == 200
    assert '"status":"done"' in response.text


def test_unknown_key_is_still_refused_on_ask(scoped_client):
    response = scoped_client.post("/v1/ask", json={"prompt": "x"}, headers=bearer("sk-yanlis"))
    assert response.status_code == 401


def test_admin_view_shows_how_many_scoped_keys_exist_but_never_the_keys(scoped_client):
    response = scoped_client.get("/v1/admin/providers", headers=bearer(TEST_API_KEY))

    assert response.status_code == 200
    assert ASK_ONLY_KEY not in response.text
    assert ASK_ONLY_KEY not in scoped_client.get(
        "/v1/admin/config", headers=bearer(TEST_API_KEY)
    ).text


def test_ask_only_keys_are_read_from_a_comma_separated_env_value():
    settings = Settings(_env_file=None, ask_api_keys="a, b ,,c")
    assert settings.ask_api_keys == ["a", "b", "c"]
    assert Settings(_env_file=None).ask_api_keys == []


def test_build_chat_request_shapes():
    settings = make_settings()
    plain = build_chat_request(AskRequest(prompt="soru"), settings)
    assert [(m.role, m.content) for m in plain.messages] == [("user", "soru")]
    assert plain.stream is False

    with_system = build_chat_request(AskRequest(prompt="soru", system="kısa yaz"), settings)
    assert [(m.role, m.content) for m in with_system.messages] == [
        ("system", "kısa yaz"),
        ("user", "soru"),
    ]

    from_messages = build_chat_request(
        AskRequest(messages=[{"role": "user", "content": "a"}]), settings
    )
    assert [(m.role, m.content) for m in from_messages.messages] == [("user", "a")]

    with pytest.raises(InvalidRequestError):
        build_chat_request(AskRequest(), settings)


# ------------------------------------------------------- Telegram bildirimi
@respx.mock
def test_operator_gets_the_details_the_caller_does_not(client):
    """Karşı tarafa yalnız `problem`; ne olduğu Telegram'a ayrıntısıyla gider."""
    fleet_route().mock(return_value=httpx.Response(429, content=QUOTA_BODY))
    alerter = attach_alerter(client)

    _, lines = ask(client)
    drain(client)

    assert lines[0]["status"] == "problem"
    assert len(alerter.sent) == 1
    message = alerter.sent[0]
    assert 'karşı sisteme "problem" döndü' in message
    assert "[upstream_rate_limited]" in message
    assert "GEÇTİCİ" not in message  # yalnız GEÇİCİ biçimi yazılır
    assert "HTTP 429" in message
    assert "rate limit reached" in message  # sağlayıcının kendi cevabı
    assert lines[0]["id"] in message


@respx.mock
def test_provider_auth_error_cools_the_slot_and_warns_the_operator(client):
    """Sağlayıcı 401'i: yuva uzun soğumaya alınır, operatöre GEÇİCİ sınıfı yazılır."""
    fleet_route().mock(return_value=httpx.Response(401, content=b'{"error":"invalid key"}'))
    alerter = attach_alerter(client)

    ask(client)
    drain(client)

    assert len(alerter.sent) == 1
    assert "GEÇİCİ" in alerter.sent[0]
    assert "invalid key" in alerter.sent[0]
    cooling = [
        item
        for item in client.app.state.fleet.snapshot()
        if item["cooldown_remaining_seconds"] > 0
    ]
    assert cooling and all(item["cooldown_remaining_seconds"] >= 290 for item in cooling)


@respx.mock
def test_one_message_per_incident_then_a_recovery_with_the_count():
    """Olay başına tek mesaj: süren arızada istekler sayılır, düzelince tek özet gelir."""
    healthy = {"value": False}

    def handler(_request: httpx.Request) -> httpx.Response:
        if healthy["value"]:
            return ok_response("düzeldi")
        return httpx.Response(429, content=QUOTA_BODY)

    fleet_route().mock(side_effect=handler)
    for client in make_client():
        alerter = attach_alerter(client)

        ask(client)  # arıza → mesaj
        ask(client)  # süren arıza → sayılır, mesaj yok
        ask(client)
        drain(client)
        assert len(alerter.sent) == 1

        # Yuvalar soğumada; süre dolunca yeni deneme yapılır.
        for state in client.app.state.fleet._states.values():
            state.cooldown_until = 0.0
        healthy["value"] = True
        _, recovered = ask(client)  # deneme başarılı → "düzeldi"
        drain(client)
        ask(client)  # sağlıklı → sessiz
        drain(client)

        assert recovered[0]["status"] == "done"
        assert len(alerter.sent) == 2
        assert "yeniden çalışıyor" in alerter.sent[1]
        assert '"problem" cevabı alan dış istek: 3' in alerter.sent[1]


@respx.mock
def test_secrets_in_the_provider_body_never_reach_telegram(client):
    token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9Abc123Def456Ghi789Jkl012Mno345"
    fleet_route().mock(
        return_value=httpx.Response(500, content=f"failure for session {token}".encode())
    )
    alerter = attach_alerter(client)

    ask(client)
    drain(client)

    assert len(alerter.sent) == 1
    assert token not in alerter.sent[0]
    assert "[gizlendi]" in alerter.sent[0]


@respx.mock
def test_healthy_requests_send_nothing(client):
    fleet_route().mock(return_value=ok_response())
    alerter = attach_alerter(client)

    for _ in range(3):
        ask(client)
    drain(client)

    assert alerter.sent == []


@respx.mock
def test_without_an_alerter_the_endpoint_still_works(client):
    fleet_route().mock(return_value=httpx.Response(429, content=QUOTA_BODY))
    assert client.app.state.alerter is None  # Telegram token'ı tanımlı değil

    _, lines = ask(client)

    assert lines[0]["status"] == "problem"


# --------------------------------------------------------------- yönetim
@respx.mock
def test_admin_providers_shows_the_fleet_after_a_failure(client):
    fleet_route().mock(return_value=httpx.Response(429, content=QUOTA_BODY))
    ask(client)

    response = client.get("/v1/admin/providers")

    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is True
    cooling = [
        item
        for item in body["providers"]
        if item.get("cooldown_remaining_seconds", 0) > 0
    ]
    assert cooling, "kota hatasından sonra en az bir yuva dinlenmede olmalı"
    assert all(not item["available"] for item in cooling)


def test_admin_providers_requires_the_api_key(client):
    assert client.get("/v1/admin/providers", headers={"Authorization": ""}).status_code == 401


def test_metrics_describe_the_fleet_series(client):
    text = client.get("/metrics").text
    assert "apiwrapper_ask_total" in text
    assert "apiwrapper_upstream_requests_total" in text


# ------------------------------------------- sohbet yolu ile ortak bildirim
@respx.mock
def test_chat_failure_and_ask_share_one_incident(client):
    """Aynı filo arızası iki kaynaktan iki ayrı "arıza" mesajı üretmemeli."""
    fleet_route().mock(return_value=httpx.Response(429, content=QUOTA_BODY))
    alerter = attach_alerter(client)

    chat = client.post(
        "/v1/chat/completions",
        json={"model": "test-model", "messages": [{"role": "user", "content": "selam"}]},
    )
    assert chat.status_code == 429
    assert chat.json()["error"]["code"] == "upstream_rate_limited"

    _, lines = ask(client)
    drain(client)

    assert lines[0]["status"] == "problem"
    # Sohbet ucu arıza kaydı açmaz (istemcisi hatayı kendi görür): tek mesaj `/v1/ask`'ten.
    assert len(alerter.sent) == 1
