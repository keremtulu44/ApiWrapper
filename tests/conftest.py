"""Ortak test fixture'ları."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.telegram.bot import TelegramSettings

# Testler her makinede aynı sonucu vermeli. `Settings` varsayılan olarak depo
# kökündeki `.env` dosyasını VE ortam değişkenlerini okur; geliştiricinin `.env`'i
# (örn. API_KEYS, AUTH_DISABLED, PROVIDER_ORDER) test ayarlarının üzerine sızıp
# testleri bozuyordu. İkisi de burada kapatılır.
Settings.model_config["env_file"] = None
Settings.model_config["env_ignore_empty"] = True
for _field in Settings.model_fields:
    os.environ.pop(_field.upper(), None)

# Gömülü Telegram botu da ayrı Settings sınıfını okur; geliştiricinin gerçek
# tokenıyla testlerde ağa çıkmasını ve aynı env'lerden etkilenmesini önle.
TelegramSettings.model_config["env_file"] = None
TelegramSettings.model_config["env_ignore_empty"] = True
for _field in TelegramSettings.model_fields:
    os.environ.pop(_field.upper(), None)

TEST_API_KEY = "sk-test-key"


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Her test kendi durum klasörünü kullanır.

    `STATE_DIR` kodda `/tmp/apiwrapper-state` varsayılanına sahip; testler bu
    dizini paylaşırsa `/v1/ask` günlük sayacı ve filo kota defteri testler
    arasında birikir ("43/2" gibi anlamsız 429'lar). Testler bu yüzden kendi
    geçici klasörüne yazar; açıkça `state_dir=...` veren testler etkilenmez.
    """
    # Varsayılanı FieldInfo üzerinden değiştirmek işe yaramaz (Pydantic şemayı
    # sınıf oluşturulurken dondurur); env değişkeni init argümanından sonra
    # geldiği için açıkça `state_dir=...` veren testler etkilenmez.
    monkeypatch.setenv("STATE_DIR", str(tmp_path / "state"))

#: Testlerde filo yuvaları sahte anahtarlarla "configured" görünür; gerçek ağa
#: çıkılmaz (`respx` her testte kullanılır veya `fleet_enabled=False`).
_FAKE_FLEET_KEYS: dict[str, str] = {
    "groq_api_key": "gsk-" + "test" * 8,
    "nvidia_api_key": "nvapi-" + "test" * 8,
    "cloudflare_api_key": "cftest",
    "cloudflare_account_id": "acct123",
    "gemini_api_key": "gtest",
    "openrouter_api_key": "or-test",
}


def make_settings(**overrides) -> Settings:
    base: dict[str, object] = {
        "api_keys": [TEST_API_KEY],
        "rate_limit_enabled": False,
        "metrics_require_auth": False,
        "ask_default_model": "",
        "log_json": True,
        "log_level": "WARNING",
        "models_file": "tests/data/models.yaml",
        "fleet_timeout_seconds": 5.0,
        **_FAKE_FLEET_KEYS,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


def make_bare_settings(**overrides) -> Settings:
    """Filo anahtarı olmayan (``/readyz`` 503) çıplak kurulum."""
    base: dict[str, object] = {
        "api_keys": ["sk-production"],
        "rate_limit_enabled": False,
        "metrics_require_auth": False,
        "models_file": "tests/data/models.yaml",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    app = create_app(settings)
    with TestClient(app) as test_client:
        test_client.headers.update({"Authorization": f"Bearer {TEST_API_KEY}"})
        yield test_client


@pytest.fixture
def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_API_KEY}"}


#: Filo sağlayıcılarının sohbet uçları (hepsi OpenAI-uyumlu). Testler tek bir
#: düzenli ifadeyle mock'lar; yönlendirici her istekte başka yuvadan başlayabilir.
PROVIDER_URL_REGEX = r"https://[^/]+/(?:.*/)?chat/completions"


def sse_stream(*chunks: str, finish_reason: str = "stop", usage: dict | None = None) -> bytes:
    """OpenAI uyumlu SSE gövdesi üretir (sağlayıcı yanıtı taklidi)."""
    lines: list[str] = []
    for chunk in chunks:
        payload = {
            "choices": [{"index": 0, "delta": {"content": chunk}, "finish_reason": None}]
        }
        # `ensure_ascii=True`: gerçek sağlayıcılar da U+2028/U+2029 gibi satır
        # sonu olarak yorumlanan karakterleri kaçışla gönderir.
        lines.append("data: " + json.dumps(payload))
        lines.append("")
    final = {
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        "usage": usage or {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }
    lines.append("data: " + json.dumps(final))
    lines.append("")
    lines.append("data: [DONE]")
    lines.append("")
    return ("\n".join(lines) + "\n").encode("utf-8")


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:  # noqa: ARG001
    """GitHub Actions'ta kırılan testleri PR'ın "annotations" bölümüne de yazar.

    CI logunu indirmeden (ya da indiremeyen bir ortamdan) hangi testin hangi
    Python sürümünde, neden kırıldığı okunabilsin diye. Yerelde hiçbir şey
    yazmaz. GitHub adım başına en çok 10 hata notu gösterir: ilki bütün kırık
    testlerin listesidir, sonrakiler ilk dokuzunun ayrıntısı.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    reports = [
        *terminalreporter.stats.get("failed", []),
        *terminalreporter.stats.get("error", []),
    ]
    if not reports:
        return

    def escape(text: str) -> str:
        return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")

    names = "\n".join(report.nodeid for report in reports)
    terminalreporter.write_line(
        f"::error title=pytest - {len(reports)} kırık test::{escape(names[:3500])}"
    )
    for report in reports[:9]:
        crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
        head = (getattr(crash, "message", "") or "")[:1800]
        text = getattr(report, "longreprtext", "") or str(getattr(report, "longrepr", ""))
        body = f"{head}\n...\n{text[-1500:]}" if head else text[-3000:]
        title = report.nodeid.replace(",", " ").replace("::", " › ")[:200]
        terminalreporter.write_line(f"::error title={title}::{escape(body)}")
