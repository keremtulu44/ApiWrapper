"""İstemci parametre hatalarının hoşgörüsü: bozuk parametre isteği düşürmez.

`docs/SORUN_TESPIT_2026_12_02.md` **S-04** bulgusunun kilit testleri. Ölçülen
eski davranış: `temperature=2.5`, `top_p=5`, `n=3`, `response_format="json"`
(dize), 9 `stop` dizisi ve `seed="abc"` istekleri **422/400 ile düşüyordu** —
yani `base_url` ve anahtarı doğru olan bir istemci yalnız bir örnekleme
parametresini yanlış yazdığı için hiç cevap alamıyordu.

Yeni sözleşme: değer kabul edilebilir aralığa **kırpılır**, `request_params_coerced`
loglanır ve istek cevaplanır. Şema ihlalleri (eksik `messages`, `model` alanının
hiç olmaması, `messages`'ın liste olmaması) reddedilmeye devam eder.
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest
from tests.conftest import TEST_API_KEY, make_settings

AUTH = {"authorization": f"Bearer {TEST_API_KEY}"}
MSG = {"role": "user", "content": "selam"}


def _sse_resp(text: str = "cevap") -> httpx.Response:
    delta = json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": None}]})
    return httpx.Response(
        200,
        text=(
            f"data: {delta}\n\n"
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        ),
        headers={"content-type": "text/event-stream"},
    )


@contextlib.contextmanager
def _served(seen: list[dict] | None = None):
    """Taklit edilmiş tek yuvalı filoyla çalışan istemci üretir."""
    app = create_app(
        make_settings(
            target_agent_only=True,
            fleet_enabled=True,
            models_file="config/models.yaml",
            groq_api_key="g1",
            request_queue_enabled=False,
        )
    )

    async def handler(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(req.content))
        return _sse_resp()

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with TestClient(app, raise_server_exceptions=False) as test_client:
            app.state.completion_service.fleet = FleetRouter(
                [
                    OpenAICompatProvider(
                        name="groq-1",
                        base_url="https://groq.test/v1",
                        api_key="k",
                        model="openai/gpt-oss-120b",
                        client=client,
                    )
                ],
                ["groq-1"],
            )
            yield test_client
    finally:
        # TestClient döngüsü ayrı iş parçacığındadır; burada döngü yoktur.
        with contextlib.suppress(Exception):
            asyncio.run(client.aclose())


# ------------------------------------------------------------------ şema
@pytest.mark.parametrize(
    ("field", "sent", "expected"),
    [
        ("temperature", 9, 2.0),
        ("temperature", 2.5, 2.0),
        ("temperature", -1, 0.0),
        ("temperature", "0.7", 0.7),  # dize olarak gelmiş sayı
        ("temperature", "high", None),  # hiç sayı değil: düşer, istek cevaplanır
        ("top_p", 5, 1.0),
        ("top_p", -0.5, 0.0),
        ("presence_penalty", 99, 2.0),
        ("frequency_penalty", -99, -2.0),
        ("n", 3, 1),
        ("n", 0, 1),
        ("max_tokens", 0, 1),
        ("max_tokens", -5, 1),
        ("max_completion_tokens", 0, 1),
        ("seed", "abc", None),
        ("seed", "42", 42),
    ],
)
def test_out_of_range_numbers_are_clamped_not_rejected(field, sent, expected) -> None:
    request = ChatCompletionRequest(model="fleet", messages=[MSG], **{field: sent})

    assert getattr(request, field) == expected


def test_valid_numbers_are_left_untouched() -> None:
    request = ChatCompletionRequest(
        model="fleet", messages=[MSG], temperature=0.7, top_p=0.9, n=1, max_tokens=256
    )

    assert (request.temperature, request.top_p, request.n, request.max_tokens) == (
        0.7,
        0.9,
        1,
        256,
    )


def test_stop_list_is_truncated_to_eight() -> None:
    request = ChatCompletionRequest(
        model="fleet", messages=[MSG], stop=[f"s{i}" for i in range(20)]
    )

    assert request.stop == [f"s{i}" for i in range(8)]
    assert request.stop_sequences() == [f"s{i}" for i in range(8)]


def test_empty_stop_values_are_dropped() -> None:
    assert ChatCompletionRequest(model="fleet", messages=[MSG], stop=[]).stop is None
    assert ChatCompletionRequest(model="fleet", messages=[MSG], stop="").stop is None
    assert ChatCompletionRequest(model="fleet", messages=[MSG], stop="END").stop == "END"


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        ("json", {"type": "json_object"}),
        ("JSON", {"type": "json_object"}),
        ("json_object", {"type": "json_object"}),
        ("text", {"type": "text"}),
        ("", None),
        ("tamamen-bozuk", None),  # tanınmıyor: düşer, istek cevaplanır
        ({"type": "json_object"}, {"type": "json_object"}),  # doğru biçim korunur
        (42, None),
    ],
)
def test_response_format_string_is_coerced(sent, expected) -> None:
    """Çok yaygın istemci hatası: `response_format: "json"` (dize, nesne değil)."""
    request = ChatCompletionRequest(model="fleet", messages=[MSG], response_format=sent)

    assert request.response_format == expected


@pytest.mark.parametrize("sent", ["yes", "true", "1", 1, True, "on"])
def test_stream_truthy_strings_are_accepted(sent) -> None:
    assert ChatCompletionRequest(model="fleet", messages=[MSG], stream=sent).stream is True


@pytest.mark.parametrize("sent", ["no", "false", "0", 0, False, ""])
def test_stream_falsy_strings_are_accepted(sent) -> None:
    assert ChatCompletionRequest(model="fleet", messages=[MSG], stream=sent).stream is False


# ------------------------------------------------------------- uçtan uca
@pytest.mark.parametrize(
    "extra",
    [
        {"temperature": 2.5},
        {"temperature": -3},
        {"top_p": 5},
        {"n": 3},
        {"max_tokens": 0},
        {"stop": [f"s{i}" for i in range(20)]},
        {"response_format": "json"},
        {"seed": "abc"},
        {"presence_penalty": 99},
        # Hepsi bir arada: tamamen bozuk bir istemci gövdesi. `stop` dizileri
        # cevabın içinde geçen bir harf olmamalı, yoksa yerel kesme (doğru
        # davranış) yanıtı kısaltır.
        {
            "temperature": 9,
            "top_p": 42,
            "n": 5,
            "max_tokens": -1,
            "stop": ["DUR"] * 30,
            "response_format": "json",
            "seed": "yok",
        },
    ],
)
def test_broken_params_are_answered_end_to_end(extra) -> None:
    """Sınır dışı parametre taşıyan istek 422/400 almaz; filodan cevaplanır."""
    with _served() as client:
        payload = {"model": "fleet", "messages": [MSG], **extra}
        response = client.post("/v1/chat/completions", headers=AUTH, json=payload)

    assert response.status_code == 200, extra
    assert response.json()["choices"][0]["message"]["content"] == "cevap"


def test_clamped_values_are_what_reaches_the_provider() -> None:
    """Sağlayıcıya giden gövde kırpılmış değerleri taşır (sessiz kayıp yok)."""
    seen: list[dict] = []
    with _served(seen) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=AUTH,
            json={
                "model": "fleet",
                "messages": [MSG],
                "temperature": 9,
                "top_p": 42,
                "response_format": "json",
            },
        )

    assert response.status_code == 200
    assert seen, "sağlayıcıya istek gitmedi"
    assert seen[0]["temperature"] == 2.0
    assert seen[0]["top_p"] == 1.0
    assert seen[0]["response_format"] == {"type": "json_object"}


def test_stream_coercion_produces_a_real_sse_stream() -> None:
    """`stream: "yes"` (dize) akışı gerçekten açar ve gövde `[DONE]` ile biter."""
    with _served() as client:
        response = client.post(
            "/v1/chat/completions",
            headers=AUTH,
            json={"model": "fleet", "messages": [MSG], "stream": "yes"},
        )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    lines = [line for line in response.text.splitlines() if line.startswith("data:")]
    assert lines[-1].strip() == "data: [DONE]"
    joined = "".join(lines)
    assert "cevap" in joined


def test_schema_violations_are_still_rejected() -> None:
    """Hoşgörü parametrelerle sınırlıdır: gövde OpenAI biçiminde olmalıdır."""
    with _served() as client:
        cases = [
            ({"model": "fleet"}, 422),  # messages yok
            ({"model": "fleet", "messages": "x"}, 422),  # messages liste değil
            ({"messages": [MSG]}, 422),  # model alanı hiç yok
            ({"model": "fleet", "messages": [{"role": "hacker", "content": "x"}]}, 422),
            ({"model": "fleet", "messages": []}, 400),  # boş liste: iş kuralı
        ]
        for payload, expected in cases:
            response = client.post("/v1/chat/completions", headers=AUTH, json=payload)
            assert response.status_code == expected, payload


def test_unsupported_param_error_policy_still_wins() -> None:
    """`UNSUPPORTED_PARAMS=error` diyen operatörün seçimi kırpmanın üstündedir.

    Kırpma **aralığı** düzeltir; bu politika ise parametrenin hiç
    gönderilmemesini ister. İkisi çelişmez: politika `error` iken `temperature`
    varlığı 400 üretmeye devam eder.
    """
    app = create_app(
        make_settings(
            target_agent_only=False,
            models_file="tests/data/models.yaml",
            unsupported_params="error",
            request_queue_enabled=False,
        )
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=AUTH,
            json={"model": "test-model", "messages": [MSG], "temperature": 9},
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
