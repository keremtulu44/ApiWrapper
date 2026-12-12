"""Bildirim politikası: dış sistemin (`/v1/ask`) istekleri ve yerel olaylar.

Kural: karşı sisteme yalnız "problem" denir, ayrıntı operatöre gider — ama olay
başına **tek** mesajla. Süren arızada gelen istekler sayılır, düzelince tek bir
özet yazılır.
"""

from __future__ import annotations

from app.services.alerting import (
    AlertPolicy,
    AskResult,
    TelegramAlerter,
    format_event,
    human_duration,
)


def ask_failure(code: str = "upstream_quota_reached", status: int | None = 429, **kwargs):
    return AskResult(ok=False, status_code=status, code=code, **kwargs)


def ok() -> AskResult:
    return AskResult(ok=True, status_code=200)


# ------------------------------------------------------------ ilk mesaj
def test_ask_failure_message_tells_the_operator_what_the_caller_was_not_told():
    policy = AlertPolicy(repeat_seconds=21600)
    text = policy.evaluate(
        ask_failure(
            details=(
                'Upstream cevabı: HTTP 429 · {"error":"daily spend limit reached"}',
                "İstek req_abc · işlem 3 sn",
            )
        ),
        now=0.0,
    )

    assert text is not None
    lines = text.splitlines()
    assert lines[0].endswith('dış istek cevaplanamadı; karşı sisteme "problem" döndü.')
    assert lines[1].startswith("Ne oldu: ") and lines[1].endswith("[upstream_quota_reached]")
    assert lines[2] == "Tür: GEÇİCİ sayılır — önce bekleyin, dokunmayın."
    assert lines[3].startswith("Yapılacak: ")
    assert 'Upstream cevabı: HTTP 429 · {"error":"daily spend limit reached"}' in lines
    assert "İstek req_abc · işlem 3 sn" in lines
    # Son satır yalnız zaman damgası: wrapper'ın iç durum kodu burada yazılmaz
    # (upstream'in gerçek cevabı zaten ayrıntı satırında).
    assert lines[-1].endswith(" UTC") and "HTTP" not in lines[-1]


def test_auth_failure_is_marked_permanent_and_rate_limit_temporary():
    permanent = AlertPolicy().evaluate(ask_failure("", 401), now=0.0)
    temporary = AlertPolicy().evaluate(ask_failure("upstream_rate_limited", 429), now=0.0)

    assert permanent is not None and temporary is not None
    assert "Tür: KALICI — elle müdahale gerekir." in permanent
    assert permanent.startswith("🔴")
    assert "Tür: GEÇİCİ" in temporary
    assert temporary.startswith("⚠️")




# ------------------------------------------------- olay başına tek mesaj
def test_requests_during_an_incident_are_counted_not_announced():
    policy = AlertPolicy(repeat_seconds=21600)
    assert policy.evaluate(ask_failure(), now=0.0) is not None

    for second in range(1, 40):
        assert policy.evaluate(ask_failure(), now=float(second * 60)) is None

    assert policy.state.ask_problems == 40
    assert policy.state.total_alerts == 1


def test_recovery_reports_how_many_callers_fell_back():
    policy = AlertPolicy(repeat_seconds=21600)
    policy.evaluate(ask_failure(), now=0.0)
    policy.evaluate(ask_failure(), now=60.0)
    policy.evaluate(ask_failure(), now=120.0)

    text = policy.evaluate(ok(), now=900.0)

    assert text is not None
    assert "yeniden çalışıyor" in text
    assert "Önceki arıza: upstream_quota_reached" in text
    assert "Süre: 15 dk" in text
    assert 'Arıza boyunca "problem" cevabı alan dış istek: 3' in text
    # Sayaç sıfırlandı; sağlıklı istekler sessiz.
    assert policy.state.ask_problems == 0
    assert policy.evaluate(ok(), now=960.0) is None


def test_sustained_incident_sends_one_message_and_one_reminder():
    """Süren arızada her istek mesaj üretmez; yalnız sayılır."""
    policy = AlertPolicy(repeat_seconds=3600)
    assert policy.evaluate(ask_failure(), now=0.0) is not None
    assert policy.evaluate(ask_failure(), now=1800.0) is None
    reminder = policy.evaluate(ask_failure(), now=3600.0)

    assert reminder is not None and "arıza sürüyor" in reminder


def test_reminder_after_the_repeat_interval_carries_the_running_count():
    policy = AlertPolicy(repeat_seconds=3600)
    policy.evaluate(ask_failure(), now=0.0)
    policy.evaluate(ask_failure(), now=600.0)

    reminder = policy.evaluate(ask_failure(), now=3600.0)

    assert reminder is not None
    assert "arıza sürüyor" in reminder
    assert 'Şimdiye dek "problem" cevabı alan dış istek: 3' in reminder


def test_a_different_failure_is_announced_and_the_count_carries_on():
    policy = AlertPolicy(repeat_seconds=21600)
    policy.evaluate(ask_failure("upstream_quota_reached", 429), now=0.0)
    changed = policy.evaluate(ask_failure("upstream_unauthorized", 502), now=60.0)

    assert changed is not None and "[upstream_unauthorized]" in changed
    recovered = policy.evaluate(ok(), now=120.0)
    assert recovered is not None
    assert 'dış istek: 2' in recovered


def test_ask_result_defaults():
    result = AskResult(ok=False, status_code=503, code="x")
    assert result.details == ()
    assert result.key == "x"


# ------------------------------------------------------------ yerel olay
class Recorder(TelegramAlerter):
    def __init__(self) -> None:
        super().__init__("123:test-token", 42)
        self.sent: list[tuple[str, str | None]] = []

    async def send(self, text: str, *, label: str | None = None) -> bool:
        self.sent.append((text, label))
        return True


def test_format_event_explains_a_local_problem():
    text = format_event("rate_limit_exceeded", 429, ("İstek req_abc · işlem 0 sn",))
    lines = text.splitlines()
    assert 'karşı sisteme "problem" döndü' in lines[0]
    assert lines[1].endswith("[rate_limit_exceeded]")
    assert lines[2].startswith("Yapılacak: ")
    assert "İstek req_abc · işlem 0 sn" in lines
    assert lines[-1].endswith(" UTC")


async def test_local_events_are_throttled_per_kind():
    alerter = Recorder()

    first = await alerter.notify_event("rate_limit_exceeded", "hız sınırı", now=0.0)
    second = await alerter.notify_event("rate_limit_exceeded", "hız sınırı", now=10.0)
    third = await alerter.notify_event("rate_limit_exceeded", "hız sınırı", now=3599.0)
    other = await alerter.notify_event("client_closed_request", "istemci kapattı", now=20.0)
    later = await alerter.notify_event("rate_limit_exceeded", "hız sınırı", now=3600.0)

    assert first == "hız sınırı"
    assert second is None and third is None
    assert other == "istemci kapattı"  # başka tür kendi sayacını kullanır
    assert later is not None
    assert "aynı türden 2 olay daha oldu" in later
    assert [label for _, label in alerter.sent] == [
        "rate_limit_exceeded",
        "client_closed_request",
        "rate_limit_exceeded",
    ]


async def test_local_events_do_not_open_an_incident():
    """Yerel olay arıza kaydı açmaz: ardından gelen sağlıklı istek "düzeldi" demez."""
    alerter = Recorder()
    await alerter.notify_event("rate_limit_exceeded", "hız sınırı", now=0.0)

    assert alerter.policy.state.active_key is None
    assert await alerter.notify(ok()) is None
    assert len(alerter.sent) == 1


async def test_notify_sends_only_when_the_policy_says_so():
    alerter = Recorder()
    assert await alerter.notify(ask_failure()) is not None
    assert await alerter.notify(ask_failure()) is None
    assert await alerter.notify(ok()) is not None
    assert len(alerter.sent) == 2


def test_human_duration():
    assert human_duration(0) == "0 sn"
    assert human_duration(45.9) == "45 sn"
    assert human_duration(300) == "5 dk"
    assert human_duration(3 * 3600) == "3 sa"


# ------------------------------------------------------ hesap başına kayıt












def test_messages_carry_no_account_bookkeeping():
    """Filo tek bir sağlayıcı havuzudur: metinlerde hesap/yuva satırı yoktur."""
    policy = AlertPolicy(repeat_seconds=100)

    failure = policy.evaluate(ask_failure(), now=0.0)
    reminder = policy.evaluate(ask_failure(), now=101.0)
    recovered = policy.evaluate(ok(), now=200.0)

    for text in (failure, reminder, recovered):
        assert text is not None and "Hesap" not in text
    assert recovered.startswith("✅ ApiWrapper — sağlayıcı filosu yeniden çalışıyor.")
