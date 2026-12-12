"""Testlerin `.env` ve ortam değişkenlerinden yalıtıldığından emin olur.

Geliştiricinin depo kökündeki `.env` dosyası (`AUTH_DISABLED`, `API_KEYS`,
`FLEET_ENABLED`, …) `Settings` tarafından okunduğu için test ayarlarının üzerine
sızıyor ve testler yalnızca `.env`'i olmayan makinelerde geçiyordu. Bu testler o
sızıntıyı kilitler.
"""

from __future__ import annotations

import os

from app.core.config import Settings


def test_settings_ignores_env_file_during_tests():
    assert Settings.model_config.get("env_file") is None


def test_settings_does_not_pick_up_developer_environment():
    """conftest, Settings alanlarına denk gelen ortam değişkenlerini temizlemiştir.

    Bu yüzden testlerdeki `Settings` her makinede aynı varsayılanları görür.
    """
    settings = Settings(_env_file=None, fleet_timeout_seconds=12.5)
    assert settings.fleet_timeout_seconds == 12.5
    assert settings.auth_disabled is False
    assert settings.rate_limit_enabled is True
    assert settings.groq_api_key == ""


def test_make_settings_is_hermetic():
    """Aynı çağrı, makinedeki .env ne olursa olsun aynı sonucu vermeli."""
    from tests.conftest import make_settings

    first = make_settings()
    second = make_settings()
    assert first.fleet_timeout_seconds == second.fleet_timeout_seconds
    assert first.provider_order == second.provider_order
    assert first.auth_disabled is False
    assert first.api_keys == ["sk-test-key"]


def test_known_leaky_keys_are_not_in_the_environment():
    """conftest, Settings alan adlarına denk gelen ortam değişkenlerini temizler."""
    for field in ("AUTH_DISABLED", "API_KEYS", "FLEET_ENABLED", "GROQ_API_KEY"):
        assert os.environ.get(field) is None, field


def test_settings_ignores_a_dotenv_left_in_the_repo(tmp_path, monkeypatch):
    """Geliştiricinin `.env` dosyası testleri etkilememeli.

    Sorun tam olarak buydu: depo kökündeki `.env` (AUTH_DISABLED, API_KEYS,
    FLEET_ENABLED…) `Settings`'e sızıp 40+ testi bozuyordu.
    """
    env = tmp_path / ".env"
    env.write_text(
        "AUTH_DISABLED=true\n"
        "API_KEYS=sk-gercek-anahtar\n"
        "FLEET_ENABLED=false\n"
        "GROQ_API_KEY=gsk-gercek\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    settings = Settings(_env_file=None, fleet_timeout_seconds=12.5)

    assert settings.fleet_timeout_seconds == 12.5
    assert settings.auth_disabled is False
    assert settings.fleet_enabled is True
    assert settings.groq_api_key == ""
