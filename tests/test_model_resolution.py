"""Dış isteklerin `model` dizesi dayanıklılığı ve filo modeli vitrini.

Bu dosya `docs/SORUN_TESPIT_2026_12_02.md` içindeki **S-01** (tanınmayan model
adı isteği düşürüyordu) ve **S-02** (akışlı istekte aynı hata `200 + boş gövde`
üretiyordu) bulgularının kilit testleridir. Kural: `base_url` ve API anahtarı
doğru olan bir istemci, `model` alanına ne yazarsa yazsın **cevap alır**.

Sağlayıcı çağrıları `httpx.MockTransport` ile taklit edilir: testler gerçek ağa
çıkmaz, ama yuva adları üretim ayarlarıyla birebir aynıdır (ikişer hesap).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Iterator, Sequence

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.errors import ModelNotFoundError
from app.main import create_app
from app.providers import build_fleet_router, fleet_model_slots
from app.providers.base import BaseProvider
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest, ChatMessage
from app.services.completion_service import CompletionService
from app.services.model_registry import ModelEntry, ModelRegistry
from tests.conftest import TEST_API_KEY, make_settings

MODELS_FILE = "config/models.yaml"

#: Üretim düzeniyle aynı yuva listesi: 4 sağlayıcı, ikişer hesap.
SLOTS: tuple[tuple[str, str], ...] = (
    ("groq-1", "openai/gpt-oss-120b"),
    ("groq-2", "openai/gpt-oss-20b"),
    ("nvidia-1", "meta/llama-3.3-70b-instruct"),
    ("nvidia-2", "deepseek-ai/deepseek-v4-flash"),
    ("cloudflare-1", "@cf/zai-org/glm-4.7-flash"),
    ("cloudflare-2", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
    ("gemini-1", "gemini-3.8-flash"),
    ("gemini-2", "gemini-3.5-flash-lite"),
)

AUTH = {"authorization": f"Bearer {TEST_API_KEY}"}


def _sse_resp(text: str) -> httpx.Response:
    delta = json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": None}]})
    return httpx.Response(
        200,
        text=(
            f"data: {delta}\n\n"
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n\n'
            "data: [DONE]\n\n"
        ),
        headers={"content-type": "text/event-stream"},
    )


def _sse_lines(body: str) -> list[str]:
    """SSE gövdesinin `data:` satırları (`[DONE]` ham haliyle dahil)."""
    return [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]


def _sse_payloads(body: str) -> list[dict]:
    """`[DONE]` dışındaki `data:` satırlarının çözülmüş hali."""
    return [json.loads(line) for line in _sse_lines(body) if line != "[DONE]"]


def _fleet_app(**overrides):
    """İkişer hesaplı tam filoyla kurulu uygulama (sağlayıcılar sonra taklit edilir)."""
    opts = {
        "target_agent_only": True,
        "fleet_enabled": True,
        "models_file": MODELS_FILE,
        "groq_api_key": "g1",
        "groq_api_key_2": "g2",
        "nvidia_api_key": "n1",
        "nvidia_api_key_2": "n2",
        "cloudflare_api_key": "c1",
        "cloudflare_account_id": "acc1",
        "cloudflare_api_key_2": "c2",
        "cloudflare_account_id_2": "acc2",
        "gemini_api_key": "m1",
        "gemini_api_key_2": "m2",
        "request_queue_enabled": False,
    }
    opts.update(overrides)
    return create_app(make_settings(**opts))


def _close_all(clients: Sequence[httpx.AsyncClient]) -> None:
    """Taklit istemcilerini kapatır (TestClient'ın döngüsü ayrı iş parçacığındadır)."""
    for client in clients:
        with contextlib.suppress(Exception):
            asyncio.run(client.aclose())


def _mock_providers(
    reply: str, seen: list[str] | None = None
) -> tuple[list[BaseProvider], list[httpx.AsyncClient]]:
    """Üretim yuva adlarıyla birebir aynı, ağa çıkmayan sağlayıcılar üretir."""
    providers: list[BaseProvider] = []
    clients: list[httpx.AsyncClient] = []
    for name, model in SLOTS:
        async def handler(req: httpx.Request, _name: str = name) -> httpx.Response:
            if seen is not None:
                seen.append(_name)
            return _sse_resp(reply)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        clients.append(client)
        providers.append(
            OpenAICompatProvider(
                name=name,
                base_url=f"https://{name}.test/v1",
                api_key="k",
                model=model,
                client=client,
            )
        )
    return providers, clients


@contextlib.contextmanager
def _served_app(
    reply: str = "filo cevaplandi", seen: list[str] | None = None
) -> Iterator[tuple[TestClient, object]]:
    """Uygulamayı **taklit edilmiş** filoyla açar: `(client, app)`.

    Yuva adları ve model kimlikleri üretim ayarlarıyla aynıdır; böylece kayıt
    defterinin açılışta ürettiği `pin` değerleri taklit edilen yönlendiriciyle
    birebir uyuşur. `seen` verilirse hangi yuvanın cevapladığı sırayla yazılır.
    """
    app = _fleet_app()
    providers, clients = _mock_providers(reply, seen)
    try:
        with TestClient(app, raise_server_exceptions=False) as test_client:
            app.state.completion_service.fleet = FleetRouter(
                providers, [name for name, _ in SLOTS]
            )
            yield test_client, app
    finally:
        _close_all(clients)


def _chat(model: object) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "selam"}]}


# ------------------------------------------------------------------ birim
def test_lenient_resolution_prefers_exact_and_alias_matches() -> None:
    registry = ModelRegistry.from_file(MODELS_FILE)

    assert registry.resolve_lenient("fleet").strategy == "exact"
    assert registry.resolve_lenient("FLEET").strategy == "exact"
    assert registry.resolve_lenient("  max  ").entry.id == "fleet"
    assert registry.resolve_lenient('"fleet"').entry.id == "fleet"
    for name in ("fleet", "max", "FLEET", "web-search", "hizli"):
        assert registry.resolve_lenient(name).fallback_applied is False


@pytest.mark.parametrize(
    ("requested", "expected", "strategy"),
    [
        # Sağlayıcı öneki soyulur ve kalan parça kayıt defterinde bulunur.
        ("openai/fleet", "fleet", "provider_model"),
        ("groq/web", "web", "provider_model"),
        # Görev anahtar kelimesi: istemcinin niyeti profile eşlenir.
        ("gpt-4o-mini", "fast", "task_keyword"),
        ("gemini-2.5-flash", "fast", "task_keyword"),
        ("llama-3.2-1b-lite", "fast", "task_keyword"),
        ("deepseek-r1", "deep", "task_keyword"),
        ("o1-preview", "deep", "task_keyword"),
        ("o3-reasoning", "deep", "task_keyword"),
        ("claude-3-5-sonnet-web-search", "web", "task_keyword"),
        ("some-coder-model", "code", "task_keyword"),
        ("gpt-4-vision", "vision", "task_keyword"),
        ("groq/fast-model", "fast", "task_keyword"),
        # Hiçbir ipucu yoksa varsayılan kayıt cevaplar: istek asla düşmez.
        ("gpt-4o", "fleet", "default"),
        ("claude-3-5-sonnet-20241022", "fleet", "default"),
        ("tamamen-uydurma-bir-ad", "fleet", "default"),
        # Boş/boşluklu ad varsayılana düşer (OpenAI SDK bazen boş dize yollar).
        ("", "fleet", "exact"),
        ("   ", "fleet", "exact"),
    ],
)
def test_lenient_resolution_always_lands_on_an_entry(
    requested: str, expected: str, strategy: str
) -> None:
    registry = ModelRegistry.from_file(MODELS_FILE)

    resolution = registry.resolve_lenient(requested)

    assert resolution.entry.id == expected
    assert resolution.strategy == strategy


def test_short_task_keywords_only_match_whole_tokens() -> None:
    """`o1`/`r1`/`ara` gibi kısa anahtarlar alt dize olarak aranmaz.

    Aksi halde `video1` → `deep` ve `karaoke` → `web` gibi yanlış eşlemeler olurdu.
    """
    registry = ModelRegistry.from_file(MODELS_FILE)

    assert registry.resolve_lenient("video1-generator").entry.id == "fleet"
    assert registry.resolve_lenient("karaoke-model").entry.id == "fleet"
    assert registry.resolve_lenient("paradox").entry.id == "fleet"
    assert registry.resolve_lenient("o1").entry.id == "deep"
    assert registry.resolve_lenient("r1").entry.id == "deep"
    assert registry.resolve_lenient("ara").entry.id == "web"


def test_strict_policy_keeps_openai_compatible_404() -> None:
    registry = ModelRegistry.from_file(MODELS_FILE)

    with pytest.raises(ModelNotFoundError) as excinfo:
        registry.resolve_lenient("gpt-4o", policy="error")

    assert excinfo.value.code == "model_not_found"
    assert excinfo.value.status_code == 404


def test_resolve_lenient_is_cached_and_cache_survives_new_entries() -> None:
    registry = ModelRegistry.from_file(MODELS_FILE)

    first = registry.resolve_lenient("brand-new-model")
    assert first.strategy == "default"
    assert registry.resolve_lenient("brand-new-model") is first  # önbellek aynı nesne

    # Yeni bir ad eski "tanınmıyor" kararını geçersiz kılar.
    registry.add(ModelEntry(id="brand-new-model", upstream_id="x"))
    assert registry.resolve_lenient("brand-new-model").strategy == "exact"


def test_fleet_model_registration_groups_slots_and_adds_families() -> None:
    registry = ModelRegistry.from_file(MODELS_FILE)

    added = registry.register_fleet_models(
        [
            ("groq-1", "openai/gpt-oss-120b", "groq"),
            ("groq-2", "openai/gpt-oss-120b", "groq"),
            ("nvidia-1", "meta/llama-3.3-70b-instruct", "nvidia"),
        ]
    )

    # 2 gerçek model + 2 aile (groq, nvidia) = 4 yeni kayıt.
    assert added == 4
    same_model = registry.resolve_lenient("openai/gpt-oss-120b").entry
    assert same_model.pinned_slots() == {"groq-1", "groq-2"}
    assert registry.resolve_lenient("groq").entry.pinned_slots() == {"groq-1", "groq-2"}
    assert registry.resolve_lenient("meta/llama-3.3-70b-instruct").entry.pin == "nvidia-1"
    assert "openai/gpt-oss-120b" in registry.listed_ids()


def test_fleet_registration_never_clobbers_operator_entries() -> None:
    registry = ModelRegistry.from_file(MODELS_FILE)

    registry.register_fleet_models([("groq-1", "fleet", "groq"), ("groq-1", "web", "groq")])

    # Operatörün `config/models.yaml` tanımı önceliklidir: pin eklenmez.
    assert registry.resolve_lenient("fleet").entry.pin == ""
    assert registry.resolve_lenient("web").entry.pin == ""


def test_unlisted_entries_resolve_but_stay_out_of_the_showcase() -> None:
    registry = ModelRegistry.from_file(MODELS_FILE)

    registry.register_fleet_models([("groq-1", "openai/gpt-oss-120b", "groq")], listed=False)

    assert "openai/gpt-oss-120b" not in registry.listed_ids()
    assert registry.resolve_lenient("openai/gpt-oss-120b").entry.pin == "groq-1"


def test_fleet_model_slots_reads_the_live_router() -> None:
    settings = make_settings(
        fleet_enabled=True,
        target_agent_only=True,
        groq_api_key="g1",
        groq_model="openai/gpt-oss-120b",
        nvidia_api_key="n1",
    )

    slots = fleet_model_slots(build_fleet_router(settings))

    assert ("groq-1", "openai/gpt-oss-120b", "groq") in slots
    assert ("nvidia-1", settings.nvidia_model, "nvidia") in slots
    assert fleet_model_slots(None) == []


# ------------------------------------------------- uçtan uca: S-01 cevaplanır
def test_unknown_model_is_answered_on_the_chat_endpoint() -> None:
    with _served_app() as (client, _app):
        response = client.post("/v1/chat/completions", headers=AUTH, json=_chat("gpt-4o"))

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "filo cevaplandi"
    assert response.json()["model"] == "fleet"
    assert response.headers["x-apiwrapper-model"] == "fleet"
    assert response.headers["x-apiwrapper-model-requested"] == "gpt-4o"
    assert response.headers["x-apiwrapper-model-strategy"] == "default"


def test_known_model_emits_no_fallback_headers() -> None:
    with _served_app() as (client, _app):
        response = client.post("/v1/chat/completions", headers=AUTH, json=_chat("fleet"))

    assert response.status_code == 200
    assert "x-apiwrapper-model" not in response.headers


def test_unknown_model_is_answered_on_the_legacy_completions_endpoint() -> None:
    with _served_app() as (client, _app):
        response = client.post(
            "/v1/completions",
            headers=AUTH,
            json={"model": "text-davinci-003", "prompt": "selam"},
        )

    assert response.status_code == 200
    assert response.json()["object"] == "text_completion"
    assert response.headers["x-apiwrapper-model-strategy"] == "default"


def test_unknown_model_is_answered_on_the_ask_endpoint() -> None:
    # `/v1/ask` satırları sözleşme gereği yalnız ASCII yazar (`ensure_ascii=True`),
    # bu yüzden taklit cevap da ASCII seçilir.
    with _served_app(reply="fleet answered") as (client, _app):
        response = client.post(
            "/v1/ask", headers=AUTH, json={"prompt": "durum?", "model": "claude-3-opus"}
        )

    assert response.status_code == 200
    assert '"status":"done"' in response.text
    assert "fleet answered" in response.text


def test_missing_model_field_is_still_a_schema_error() -> None:
    """`model` alanı hiç yoksa OpenAI şeması gereği 422 döner (gövde geçersiz).

    Boş **dize** cevaplanır (yukarıda), eksik **alan** istemcinin şema hatasıdır.
    """
    with _served_app() as (client, _app):
        response = client.post(
            "/v1/chat/completions",
            headers=AUTH,
            json={"messages": [{"role": "user", "content": "selam"}]},
        )

    assert response.status_code == 422
    assert response.json()["error"]["param"] == "model"


# --------------------------------------------- uçtan uca: S-02 akış gövdesi
def test_stream_with_unknown_model_emits_a_complete_sse_body() -> None:
    """S-02 kilidi: akış **asla** `200 + boş gövde` dönmez.

    Eski davranışta `registry.resolve()` üreticinin `try` bloğunun dışında
    fırlıyordu: Starlette 200 başlıklarını gönderdikten sonra üretici ilk
    `__anext__`'te düştüğü için istemci rol parçası, hata olayı ve `[DONE]`
    olmadan boş bir gövde alıyordu (ölçüldü, 2 Aralık 2026).
    """
    with _served_app() as (client, _app), client.stream(
        "POST",
        "/v1/chat/completions",
        headers=AUTH,
        json={
            **_chat("gpt-4o"),
            "stream": True,
            "stream_options": {"include_usage": True},
        },
    ) as response:
        body = b"".join(response.iter_bytes()).decode("utf-8")
        strategy = response.headers.get("x-apiwrapper-model-strategy")
        status = response.status_code

    assert status == 200
    assert body.strip(), "akış gövdesi boş olamaz"
    assert strategy == "default"
    assert _sse_lines(body)[-1] == "[DONE]"
    chunks = _sse_payloads(body)
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"  # rol parçası
    assert any(c["choices"] and c["choices"][0]["delta"].get("content") for c in chunks)
    assert any(c["choices"] and c["choices"][0].get("finish_reason") == "stop" for c in chunks)
    assert any(c.get("usage") for c in chunks)  # include_usage
    assert not any("error" in c for c in chunks)


def test_stream_with_strict_policy_returns_a_clean_404_before_the_stream() -> None:
    """Katı politikada akış isteği de **okunabilir** bir hata alır: `200 + boş gövde` yok.

    Red, SSE başlatılmadan düz HTTP 404 JSON olarak döner (OpenAI'nin kendi
    davranışıyla aynı). S-02'nin ölçülen arızası tam olarak bu boş gövdeydi.
    """
    app = _fleet_app(unknown_model_policy="error")
    with TestClient(app, raise_server_exceptions=False) as client, client.stream(
        "POST",
        "/v1/chat/completions",
        headers=AUTH,
        json={**_chat("ghost"), "stream": True},
    ) as response:
        body = b"".join(response.iter_bytes()).decode("utf-8")
        status = response.status_code
        content_type = response.headers["content-type"]

    assert status == 404
    assert body.strip(), "katı reddin akışı da boş gövde dönemez"
    assert content_type.startswith("application/json")
    assert json.loads(body)["error"]["code"] == "model_not_found"


async def test_stream_guard_turns_a_resolution_crash_into_an_sse_error() -> None:
    """S-02'nin savunma katmanı: üretici ilk `yield`'den önce düşerse gövde boş kalmaz.

    Uç katmanı modeli zaten önceden çözer (bu yüzden HTTP üzerinden bu yol
    tetiklenemez); test servisin **kendi** korumasını doğrudan üreticiyi
    tüketerek sınar: çözümleme içeride patlasa bile istemci hata olayı +
    `[DONE]` alır, bağlantı sessizce kapanmaz.
    """
    app = _fleet_app()
    with TestClient(app, raise_server_exceptions=False) as _client:
        service: CompletionService = app.state.completion_service

        def boom(model: object, admission: object = None):
            raise ModelNotFoundError("cozumleme patladi", param="model")

        service.resolve_model = boom  # type: ignore[method-assign]
        request = ChatCompletionRequest(
            model="fleet",
            messages=[ChatMessage(role="user", content="selam")],
            stream=True,
        )
        chunks = [part async for part in service.stream_completion(request)]

    body = "".join(chunks)
    assert body.strip(), "gövde boş kalamaz"
    assert _sse_lines(body)[-1] == "[DONE]"
    errors = [p["error"] for p in _sse_payloads(body) if "error" in p]
    assert errors, f"hata olayı bekleniyordu, gövde: {body!r}"
    assert errors[0]["code"] == "model_not_found"


def test_request_id_header_is_sanitized_before_being_echoed() -> None:
    """Yankılanan `X-Request-ID` da arındırılır: yanıt başlığı enjeksiyonu olmaz."""
    with _served_app() as (client, _app):
        response = client.get("/health", headers={"x-request-id": "abc\u0001def"})

    assert response.status_code == 200
    echoed = response.headers["x-request-id"]
    assert "\n" not in echoed and "\r" not in echoed
    assert "\x01" not in echoed


def test_stream_with_invalid_messages_also_ends_with_done() -> None:
    """Akış öncesi reddin her türü (yalnız model değil) `[DONE]` ile biter."""
    with _served_app() as (client, _app), client.stream(
        "POST",
        "/v1/chat/completions",
        headers=AUTH,
        json={"model": "fleet", "messages": [], "stream": True},
    ) as response:
        body = b"".join(response.iter_bytes()).decode("utf-8")

    assert _sse_lines(body)[-1] == "[DONE]"
    assert any("error" in p for p in _sse_payloads(body))


def test_legacy_completions_stream_with_unknown_model_ends_with_done() -> None:
    with _served_app() as (client, _app), client.stream(
        "POST",
        "/v1/completions",
        headers=AUTH,
        json={"model": "text-davinci-003", "prompt": "selam", "stream": True},
    ) as response:
        body = b"".join(response.iter_bytes()).decode("utf-8")

    assert _sse_lines(body)[-1] == "[DONE]"
    assert not any("error" in p for p in _sse_payloads(body))


# ---------------------------------------------------- düşmanca/bozuk girdiler
@pytest.mark.parametrize(
    "model",
    [
        "fleet\nX-Injected: 1",  # başlık enjeksiyonu denemesi
        "x" * 4000,  # çok uzun ad
        "modell\u00e4\u00f6\u00fc\u015f\u011f\u0131",  # Latin-1 dışı karakterler
        "<script>alert(1)</script>",
        "../../../etc/passwd",
        "@cf/olmayan-bir-model",
        "42",
        "null",
        "*",
        "fleet;DROP TABLE models",
        "\tfleet\r\n",  # normalize edilince `fleet` olur: birebir eşleşir
        "@cf/zai-org/glm-4.7-flash",  # kayıtlı gerçek model: birebir eşleşir
    ],
)
def test_hostile_model_strings_never_break_the_response(model: str) -> None:
    """Hiçbir `model` girdisi 5xx ya da boş akış üretmez; hepsi cevaplanır."""
    with _served_app() as (client, _app):
        plain = client.post("/v1/chat/completions", headers=AUTH, json=_chat(model))
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers=AUTH,
            json={**_chat(model), "stream": True},
        ) as streamed:
            body = b"".join(streamed.iter_bytes()).decode("utf-8", errors="replace")

    assert plain.status_code == 200, model
    assert plain.json()["choices"][0]["message"]["content"], model
    # Şeffaflık başlığı yalnız ad tanınmadığında üretilir; üretildiyse HTTP'nin
    # Latin-1 sınırına indirilmiş olmalıdır (yanıt kodlama yüzünden patlamasın).
    for name in ("x-apiwrapper-model", "x-apiwrapper-model-requested"):
        if name in plain.headers:
            assert plain.headers[name].isascii(), model
            assert "\n" not in plain.headers[name], model
            assert "\r" not in plain.headers[name], model
    assert _sse_lines(body)[-1] == "[DONE]", model
    assert not any("error" in p for p in _sse_payloads(body)), model


def test_non_ascii_requested_model_is_reported_safely_in_headers() -> None:
    """Latin-1 dışı karakterler başlıkta `?`'ye iner; yanıt yine de 200 döner."""
    exotic = "model-\u0130\u015f\u00e7i-\u4f60\u597d"
    with _served_app() as (client, _app):
        response = client.post("/v1/chat/completions", headers=AUTH, json=_chat(exotic))

    assert response.status_code == 200
    header = response.headers["x-apiwrapper-model-requested"]
    assert header.isascii()
    assert header.encode("latin-1")  # HTTP başlık kodlaması patlamaz


# ------------------------------------------------ gerçek model adı → sabitleme
def test_real_provider_model_name_pins_the_request_to_its_slots() -> None:
    seen: list[str] = []
    with _served_app(reply="nvidia cevaplandi", seen=seen) as (client, _app):
        response = client.post(
            "/v1/chat/completions", headers=AUTH, json=_chat("meta/llama-3.3-70b-instruct")
        )

    assert response.status_code == 200
    assert seen and set(seen) == {"nvidia-1"}, f"istek yanlış yuvaya gitti: {seen}"
    assert response.json()["model"] == "meta/llama-3.3-70b-instruct"


def test_model_shared_by_two_accounts_balances_between_them() -> None:
    """Aynı model iki hesapta tanımlıysa istek ikisi arasında round-robin döner."""
    app = _fleet_app(
        groq_model="openai/gpt-oss-120b", groq_model_2="openai/gpt-oss-120b"
    )
    seen: list[str] = []
    providers, clients = _mock_providers("groq cevaplandi", seen)
    groq_only = [p for p in providers if p.name.startswith("groq")]
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            app.state.completion_service.fleet = FleetRouter(
                groq_only, ["groq-1", "groq-2"]
            )
            for _ in range(4):
                response = client.post(
                    "/v1/chat/completions", headers=AUTH, json=_chat("openai/gpt-oss-120b")
                )
                assert response.status_code == 200
    finally:
        _close_all(clients)

    assert set(seen) == {"groq-1", "groq-2"}, f"iki hesap da kullanılmalıydı: {seen}"


def test_provider_family_name_routes_within_that_family() -> None:
    seen: list[str] = []
    with _served_app(seen=seen) as (client, _app):
        response = client.post("/v1/chat/completions", headers=AUTH, json=_chat("gemini"))

    assert response.status_code == 200
    assert seen and set(seen) <= {"gemini-1", "gemini-2"}, f"aile dışına çıktı: {seen}"


def test_pinned_slot_that_cannot_take_images_relaxes_to_multimodal() -> None:
    """Görsel taşıyamayan bir yuvaya sabitlenmiş istek **yine de** cevaplanır.

    Cevap garantisi pin'den önceliklidir: istek multimodal yuvalara kayar.
    """
    seen: list[str] = []
    image_body = {
        "model": "meta/llama-3.3-70b-instruct",  # nvidia-1: multimodal değil
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "bu nedir?"},
                    {"type": "image_url", "image_url": {"url": "https://x.test/a.png"}},
                ],
            }
        ],
    }
    with _served_app(seen=seen) as (client, _app):
        response = client.post("/v1/chat/completions", headers=AUTH, json=image_body)

    assert response.status_code == 200
    assert seen and set(seen) <= {"gemini-1", "gemini-2"}, f"multimodal yuvaya kaymadı: {seen}"


# ------------------------------------------------------------------- vitrin
def test_provider_family_and_real_models_are_listed_in_the_showcase() -> None:
    with _served_app() as (client, _app):
        listed = client.get("/v1/models", headers=AUTH)

    ids = {item["id"] for item in listed.json()["data"]}
    cards = {item["id"]: item for item in listed.json()["data"]}
    assert {"fleet", "web", "fast", "deep", "code", "vision"} <= ids
    assert {"groq", "nvidia", "cloudflare", "gemini"} <= ids
    assert "openai/gpt-oss-120b" in ids
    assert "meta/llama-3.3-70b-instruct" in ids
    assert cards["groq"]["owned_by"] == "groq"


def test_unlisted_fleet_models_still_answer_requests() -> None:
    """`EXPOSE_FLEET_MODELS=false`: vitrin daralır, **cevap garantisi kalır**."""
    app = _fleet_app(expose_fleet_models=False)
    providers, clients = _mock_providers("gizli model cevaplandi")
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            app.state.completion_service.fleet = FleetRouter(
                providers, [name for name, _ in SLOTS]
            )
            listed = client.get("/v1/models", headers=AUTH)
            ids = {item["id"] for item in listed.json()["data"]}
            assert "openai/gpt-oss-120b" not in ids  # vitrinde yok
            assert {"fleet", "web", "fast", "deep", "code", "vision"} <= ids

            response = client.post(
                "/v1/chat/completions", headers=AUTH, json=_chat("openai/gpt-oss-120b")
            )
            assert response.status_code == 200  # ama istek cevaplanır
            assert (
                response.json()["choices"][0]["message"]["content"]
                == "gizli model cevaplandi"
            )
    finally:
        _close_all(clients)
