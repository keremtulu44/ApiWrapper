"""Render blueprint ve liveness/readiness ayrımı regresyonları."""

from __future__ import annotations

from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from app.api.v1.health import _deployment_issues
from app.core.config import MODEL_FIELDS, Settings
from app.main import create_app
from app.services.model_registry import ModelEntry, ModelRegistry
from tests.conftest import make_settings


def test_liveness_stays_up_while_default_development_config_is_not_ready():
    app = create_app(Settings(_env_file=None, models_file="tests/data/models.yaml"))
    with TestClient(app) as client:
        liveness = client.get("/healthz")
        readiness = client.get("/readyz")

    assert liveness.status_code == 200
    assert liveness.json() == {"status": "ok"}
    assert readiness.status_code == 503
    issues = set(readiness.json()["issues"])
    assert {
        "fleet_provider_missing",
        "default_development_api_key",
    } <= issues
    assert "fleet_disabled" not in issues
    assert "sk-local-dev-key" not in readiness.text


def test_one_free_provider_is_enough_for_readiness():
    """Hedef-site kimlik bilgisi yok; tek ücretsiz sağlayıcı yeterli."""
    settings = make_settings(
        api_keys=["sk-production"],
        fleet_enabled=True,
        groq_api_key="groq-secret",
        groq_model="free-model",
    )
    registry = ModelRegistry.from_file("config/models.yaml")
    assert _deployment_issues(settings, registry) == []


def test_readyz_accepts_complete_configuration_and_is_rate_limit_exempt():
    settings = make_settings(
        rate_limit_enabled=True,
        rate_limit_rpm=1,
        rate_limit_burst=1,
    )
    with TestClient(create_app(settings)) as client:
        responses = [client.get("/readyz") for _ in range(3)]
    assert [response.status_code for response in responses] == [200, 200, 200]
    assert responses[0].json() == {"status": "ok"}


def test_readiness_reports_a_missing_fleet_provider():
    settings = make_settings(
        fleet_enabled=True,
        groq_api_key="",
        nvidia_api_key="",
        cloudflare_api_key="",
        gemini_api_key="",
        openrouter_api_key="",
    )
    registry = ModelRegistry.from_file("tests/data/models.yaml")
    assert "fleet_provider_missing" in _deployment_issues(settings, registry)


def test_readiness_reports_a_disabled_fleet():
    settings = make_settings(fleet_enabled=False)
    registry = ModelRegistry.from_file("tests/data/models.yaml")
    issues = _deployment_issues(settings, registry)
    assert "fleet_disabled" in issues
    assert "fleet_provider_missing" in issues


def test_readiness_still_rejects_a_placeholder_default_model():
    settings = make_settings()
    registry = ModelRegistry(
        [ModelEntry(id="default", upstream_id="REPLACE_WITH_UPSTREAM_MODEL_ID")]
    )
    issues = _deployment_issues(settings, registry)
    assert "default_upstream_model_placeholder" in issues


def test_shipped_model_exposes_fleet_with_legacy_aliases():
    registry = ModelRegistry.from_file("config/models.yaml")
    entry = registry.resolve("fleet")
    assert entry.upstream_id == "fleet"
    assert registry.resolve("max") is entry
    assert registry.resolve("max-auto") is entry
    assert registry.resolve("free") is entry
    assert registry.resolve(None) is entry


def test_render_blueprint_is_single_instance_free_plan_and_secret_free():
    data = yaml.safe_load(Path("render.yaml").read_text())
    assert len(data["services"]) == 1
    service = data["services"][0]
    assert service["type"] == "web"
    assert service["runtime"] == "docker"
    # Operatör kararı (19 Kasım 2026): blueprint canlı servisin gerçek planını
    # yazar. Free plan hareketsizlikte uyur; servisi dışarıdaki zamanlayıcı
    # (cron-job.org) uyanık tutar (docs/RENDER.md §7).
    assert service["plan"] == "free"
    assert service["numInstances"] == 1
    assert service["healthCheckPath"] == "/readyz"
    assert service["dockerfilePath"] == "./Dockerfile"

    env = {item["key"]: item for item in service["envVars"]}
    assert env["API_KEYS"]["sync"] is False
    assert "value" not in env["API_KEYS"]
    assert env["AUTH_DISABLED"]["value"] == "false"
    assert env["FLEET_ENABLED"]["value"] == "true"
    assert env["PROVIDER_ORDER"]["value"] == (
        "groq-1,nvidia-1,cloudflare-1,gemini-1,"
        "groq-2,nvidia-2,cloudflare-2,gemini-2"
    )
    for key in (
        "GROQ_API_KEY",
        "GROQ_API_KEY_2",
        "NVIDIA_API_KEY",
        "NVIDIA_API_KEY_2",
        "CLOUDFLARE_API_KEY",
        "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_API_KEY_2",
        "CLOUDFLARE_ACCOUNT_ID_2",
        "GEMINI_API_KEY",
        "GEMINI_API_KEY_2",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_ALLOWED_CHAT_IDS",
        "TELEGRAM_ALERT_CHAT_ID",
    ):
        assert env[key]["sync"] is False
        assert "value" not in env[key]
    # Model adlarının tek kaynağı koddur; panelde ikinci bir kaynak görünmesin.
    assert not {name.upper() for name in MODEL_FIELDS} & env.keys()
    # Hedef-site oturumu, cURL ve reCAPTCHA tamamen Blueprint'ten çıkarıldı.
    assert not {
        "UPSTREAM_CURL",
        "TARGET_DOMAIN",
        "UPSTREAM_COOKIE",
        "UPSTREAM_ACCESS_TOKEN",
        "UPSTREAM_STREAM_PATH",
        "UPSTREAM_EXTRA_HEADERS",
        "RECAPTCHA_PROVIDER",
        "RECAPTCHA_SITE_KEY",
        "RECAPTCHA_VERSION",
        "RECAPTCHA_ACTION",
        "RECAPTCHA_BROWSER_TIMEOUT",
        "AUTOPILOT_STATE_DIR",
    } & env.keys()


def test_main_dockerfile_has_no_browser_stack_and_uses_lock_subset():
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    assert "playwright install" not in dockerfile
    assert '".[tokens,browser]"' not in dockerfile
    assert "libx11" not in dockerfile
    assert "--subset" in dockerfile


def test_telegram_worker_dockerfile_starts_bot_without_a_start_command():
    dockerfile = Path("Dockerfile.telegram").read_text(encoding="utf-8")
    assert 'CMD ["python", "-m", "app.telegram.bot"]' in dockerfile
    assert "uvicorn" not in dockerfile
    assert "playwright install" not in dockerfile


def test_unwritable_state_dir_is_reported_instead_of_silent_data_loss(tmp_path):
    """`STATE_DIR` yazılamıyorsa `/readyz` sessiz kalmaz."""
    blocker = tmp_path / "dosya"
    blocker.write_text("x", encoding="utf-8")  # klasör yerine dosya: mkdir patlar
    settings = make_settings(state_dir=str(blocker / "alt"))
    issues = _deployment_issues(settings, ModelRegistry([]))
    assert "state_dir_not_writable" in issues


def test_empty_state_dir_falls_back_to_tmp_instead_of_memory_only(monkeypatch):
    """Boş `STATE_DIR` kalıcılığı tamamen kapatmamalı (Render free uykusu)."""
    from app.core.config import DEFAULT_STATE_DIR

    # `conftest.py` testleri izole etmek için `STATE_DIR` env'ini geçici bir
    # klasöre çeker; burada env'siz davranışı görmek için onu kaldırıyoruz.
    monkeypatch.delenv("STATE_DIR", raising=False)
    assert make_settings().state_dir == DEFAULT_STATE_DIR
    assert make_settings(state_dir="   ").state_dir == DEFAULT_STATE_DIR


def test_explicit_state_dir_is_preserved():
    assert make_settings(state_dir="/var/data").state_dir == "/var/data"
    assert make_settings(state_dir="~/data").state_dir.endswith("/data")


def test_writable_state_dir_is_accepted(tmp_path):
    target = tmp_path / "runs"
    settings = make_settings(state_dir=str(target))
    issues = _deployment_issues(settings, ModelRegistry([]))
    assert "state_dir_not_writable" not in issues
    assert target.is_dir()  # kalıcılık klasörü hazır


def test_openrouter_only_fleet_satisfies_readyz():
    settings = make_settings(
        fleet_enabled=True,
        groq_api_key="",
        nvidia_api_key="",
        cloudflare_api_key="",
        gemini_api_key="",
        openrouter_api_key="sk-or-v1-test",
    )
    issues = _deployment_issues(settings, ModelRegistry([]))
    assert "fleet_provider_missing" not in issues


def test_render_blueprint_includes_extended_fleet_and_web_env_vars():
    data = yaml.safe_load(Path("render.yaml").read_text(encoding="utf-8"))
    service = data["services"][0]
    env = {item["key"]: item for item in service["envVars"]}
    for key in (
        "OPENROUTER_API_KEY",
        "OPENROUTER_API_KEY_2",
        "EXA_API_KEY",
        "TAVILY_API_KEY",
        "SERPER_API_KEY",
        "ASK_DAILY_LIMIT",
        "ASK_MAX_PROMPT_CHARS",
        "ASK_MAX_OUTPUT_TOKENS",
        "STATE_DIR",
    ):
        assert env[key]["sync"] is False
        assert "value" not in env[key]


def test_briefing_tr_tz_falls_back_when_zoneinfo_missing(monkeypatch):
    from datetime import timedelta
    from zoneinfo import ZoneInfoNotFoundError

    from app.telegram import briefing

    def _missing(_name: str):
        raise ZoneInfoNotFoundError("Europe/Istanbul")

    monkeypatch.setattr(briefing, "ZoneInfo", _missing)
    tz = briefing._load_tr_tz()
    assert tz.utcoffset(None) == timedelta(hours=3)
