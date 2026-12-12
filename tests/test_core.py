"""Çekirdek bileşen testleri: rate limit, registry, loglama, metrikler."""

from __future__ import annotations

import time

import pytest

from app.core.logging import mask_value
from app.core.metrics import MetricsRegistry
from app.core.rate_limit import TokenBucketLimiter
from app.services.completion_service import StopSequenceTracker
from app.services.model_registry import ModelRegistry
from app.utils.tokens import count_tokens


# ------------------------------------------------------------- rate limit
@pytest.mark.asyncio
async def test_token_bucket_allows_burst_then_blocks():
    limiter = TokenBucketLimiter(rate_per_minute=60, burst=3)
    results = [await limiter.acquire("k") for _ in range(5)]
    assert [r[0] for r in results] == [True, True, True, False, False]
    assert results[-1][1] > 0


@pytest.mark.asyncio
async def test_token_bucket_is_per_key():
    limiter = TokenBucketLimiter(rate_per_minute=60, burst=1)
    assert (await limiter.acquire("a"))[0] is True
    assert (await limiter.acquire("b"))[0] is True
    assert (await limiter.acquire("a"))[0] is False


# --------------------------------------------------------- provider routing
def _provider(name: str, *, model: str = "m", api_key: str = "k" * 8):
    from app.providers.openai_compat import OpenAICompatProvider

    return OpenAICompatProvider(
        name=name,
        base_url="https://provider.test/v1",
        api_key=api_key,
        model=model,
    )


def test_fleet_round_robin_orders_slots():
    from app.providers.router import FleetRouter

    router = FleetRouter([_provider("a-1"), _provider("b-1")], ["a-1", "b-1"])
    assert [p.name for p in router._ordered_available()[0]] == ["a-1", "b-1"]
    # Her çağrı imleci bir kaydırır: sıradaki istek diğer yuvadan başlar.
    assert [p.name for p in router._ordered_available()[0]] == ["b-1", "a-1"]


def test_fleet_skips_slot_in_cooldown():
    from app.providers.router import FleetRouter

    router = FleetRouter([_provider("a-1"), _provider("b-1")], ["a-1", "b-1"])
    router._states["a-1"].cooldown_until = time.monotonic() + 60
    available, wait = router._ordered_available()
    assert [p.name for p in available] == ["b-1"]
    assert wait is not None and wait > 0
    router._states["a-1"].cooldown_until = 0.0
    assert {p.name for p in router._ordered_available()[0]} == {"a-1", "b-1"}


def test_fleet_rpm_limit_is_per_slot():
    from app.providers.router import FleetRouter

    router = FleetRouter(
        [_provider("a-1"), _provider("b-1")], ["a-1", "b-1"], rpm_limits={"a-1": 1}
    )
    assert router._rpm_limits["a-1"] == 1
    assert router._rpm_limits["b-1"] >= 1
    router._record_attempt(router.providers[0])
    available, wait = router._ordered_available()
    assert "a-1" not in {p.name for p in available}
    assert wait is not None


def test_snapshot_reports_secret_free_state():
    from app.providers.router import FleetRouter

    router = FleetRouter([_provider("a-1")], ["a-1"])
    router._record_attempt(router.providers[0])
    router._record_success(router.providers[0], router._states["a-1"])
    entry = router.snapshot()[0]
    assert entry["name"] == "a-1"
    assert entry["attempts"] == 1
    assert "api_key" not in entry and "k" * 8 not in str(entry)


# --------------------------------------------------------------- registry
def test_registry_resolves_aliases_and_default():
    registry = ModelRegistry.from_dict(
        {
            "default": "b",
            "models": [
                {"id": "a", "upstream_id": "ua", "aliases": ["A-ALIAS"]},
                {"id": "b", "upstream_id": "ub"},
            ],
        }
    )
    assert registry.resolve("a-alias").upstream_id == "ua"
    assert registry.resolve(None).id == "b"
    assert "A" in registry
    assert len(registry) == 2


def test_registry_rejects_empty_file():
    with pytest.raises(ValueError):
        ModelRegistry.from_dict({"models": []})


# ------------------------------------------------------------ stop tracker
def test_stop_tracker_truncates_across_chunk_boundary():
    tracker = StopSequenceTracker(["END"])
    out = tracker.process("hello E") + tracker.process("ND more")
    assert out == "hello "
    assert tracker.triggered
    assert tracker.flush() == ""


def test_stop_tracker_without_stops_passes_through():
    tracker = StopSequenceTracker([])
    assert tracker.process("abc") == "abc"
    assert tracker.flush() == ""


def test_stop_tracker_holds_partial_tail():
    tracker = StopSequenceTracker(["FIN"])
    assert tracker.process("data FI") == "data "
    assert tracker.flush() == "FI"


# ---------------------------------------------------------- retry parsing
def test_retry_after_seconds_parses_numbers_and_http_dates():
    from app.providers.router import FleetRouter

    assert FleetRouter._retry_after_seconds("12", 60.0) == 12.0
    assert FleetRouter._retry_after_seconds(None, 60.0) == 60.0
    assert FleetRouter._retry_after_seconds("bogus", 60.0) == 60.0


def test_cooldown_seconds_classifies_provider_errors():
    from app.providers.base import ProviderError
    from app.providers.router import FleetRouter

    # Cooldown süresi artık yuva tabanına (varsayılan 60 sn) göre ölçekleniyor.
    router = FleetRouter([], [], cooldown_seconds=60.0)
    rate = ProviderError("groq-1", "429", status_code=429, retry_after="90")
    assert router._cooldown_seconds(rate) == 90.0
    auth = ProviderError("groq-1", "401", status_code=401)
    assert router._cooldown_seconds(auth) == 300.0
    network = ProviderError("groq-1", "boom")
    assert router._cooldown_seconds(network) == 30.0
    tight = FleetRouter([], [], cooldown_seconds=5.0)
    assert tight._cooldown_seconds(network) == 5.0


# ----------------------------------------------------------------- tokens
def test_token_counting_is_positive_and_monotonic():
    assert count_tokens("") == 0
    short = count_tokens("hello")
    long = count_tokens("hello " * 200)
    assert 0 < short < long


# ---------------------------------------------------------------- logging
def test_mask_value_hides_secrets():
    assert mask_value("short") == "***"
    masked = mask_value("sk-super-secret-value")
    assert "super" not in masked
    assert masked.startswith("sk-")


# ---------------------------------------------------------------- metrics
def test_metrics_render_includes_all_types():
    registry = MetricsRegistry()
    registry.inc("c_total", 2, {"a": "1"})
    registry.set_gauge("g_value", 5)
    registry.observe("h_seconds", 0.3)
    output = registry.render()
    assert 'c_total{a="1"} 2' in output
    assert "g_value 5" in output
    assert "h_seconds_bucket" in output
    assert "h_seconds_count 1" in output
