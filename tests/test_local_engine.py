"""Max'sız yerel karar motoru (`app/autopilot/local_engine.py`) testleri.

Kullanıcı sözleşmesi: "bedava API ajan yürürken basit bir sorundan durması
kabul edilemez" ve "Max karar motoru kökten iptal edildi". Bu dosya iki şeyi
kanıtlar:

1. Karar üretimi hiçbir dış LLM/köprüye bağımlı değil (yerel, deterministik).
2. Koşu her koşulda **ilerler**: kanıt yoksa zaman aşımıyla, hata varsa
   küçültme talimatıyla; `TAKILDI` hiçbir yerde üretilmez.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.autopilot.local_engine import (
    EVIDENCE_WORDS,
    PHASE_ORDER,
    PHASES,
    LocalDecisionEngine,
    LocalMaxBridge,
    compact,
)
from app.autopilot.max_bridge import MaxBridgeError

# --------------------------------------------------------------------------- #
# 1. Motor temel sözleşmesi
# --------------------------------------------------------------------------- #


def test_kickoff_ahats_stage_one_instruction_with_checklist() -> None:
    engine = LocalDecisionEngine(project_idea="Bütçe paneli")

    decision = engine.kickoff(max_turns=12)

    assert decision.status == "DEVAM"
    assert decision.phase == PHASE_ORDER[0]
    assert "AŞAMA 1/5" in decision.message_to_agent
    # Hiçbir tur daha yapılmadığı için kontrol listesi boş işaretli.
    assert "- [ ]" in decision.updated_memory
    assert "- [x]" not in decision.updated_memory
    # Akşam planı beş aşamanın tamamını görünür biçimde listeler.
    assert decision.evening_plan is not None
    for spec in PHASES:
        assert spec.title in decision.evening_plan


def test_engine_advances_phase_when_evidence_is_present() -> None:
    engine = LocalDecisionEngine(project_idea="Bütçe paneli")
    engine.kickoff(max_turns=20)

    # Aşama 1: ilk turda güçlü kanıt gelirse hemen kapanır (min_turns=1).
    first = engine.next_step(
        completed_turns=1,
        max_turns=20,
        planned_turns=10,
        current_phase=PHASE_ORDER[0],
        agent_reply_text="Uygulamayı çalıştırdım, GET / 200 döndü ve pytest geçti.",
        sandbox_evidence="GET / -> 200 OK",
    )
    assert first.status == "HEDEF_TAMAM"
    assert first.next_goal
    assert engine.phase_key == PHASE_ORDER[1]
    assert "AŞAMA 2/5" in first.message_to_agent

    # Aşama 2'nin min_turns=2'dir: tek turda kanıt yetmez, talimat sürer.
    second = engine.next_step(
        completed_turns=2,
        max_turns=20,
        planned_turns=10,
        current_phase=PHASE_ORDER[1],
        agent_reply_text="Veri katmanı eklendi: kalıcı JSON dosyası",
        sandbox_evidence="data.json yazıldı",
    )
    assert second.status == "DEVAM"
    assert second.message_to_agent

    third = engine.next_step(
        completed_turns=3,
        max_turns=20,
        planned_turns=10,
        current_phase=PHASE_ORDER[1],
        agent_reply_text="API ucu ve kayıt akışı eklendi, uçtan uca denendi",
        sandbox_evidence="POST /api/items -> 200",
    )
    assert third.status == "HEDEF_TAMAM"
    assert engine.phase_key == PHASE_ORDER[2]


def test_engine_never_gets_stuck_when_evidence_never_arrives() -> None:
    """Kanıt hiç gelmese bile aşamalar zaman aşımıyla ilerler (koşu durmaz)."""
    engine = LocalDecisionEngine(project_idea="Sessiz ajan")
    engine.kickoff(max_turns=40)

    seen_phases: list[str] = []
    statuses: list[str] = []
    for turn in range(1, 30):
        decision = engine.next_step(
            completed_turns=turn,
            max_turns=40,
            planned_turns=10,
            current_phase=engine.phase_key,
            agent_reply_text="denedim ama henüz bir çıktı yok",
            sandbox_evidence="",
        )
        statuses.append(decision.status)
        seen_phases.append(engine.phase_key)

    assert "TAKILDI" not in statuses
    # Zaman aşımı ilerlemesi en az 3 aşamayı geçmiş olmalı.
    assert PHASE_ORDER[3] in seen_phases


def test_engine_completes_after_last_phase_when_budget_is_used() -> None:
    engine = LocalDecisionEngine(project_idea="Teslim")
    engine.kickoff(max_turns=24)

    decision = None
    for turn in range(1, 40):
        decision = engine.next_step(
            completed_turns=turn,
            max_turns=24,
            planned_turns=6,
            current_phase=engine.phase_key,
            agent_reply_text="her şey çalışıyor, 200 OK, deploy edildi",
            sandbox_evidence="docker build -> success; GET /health -> 200",
        )
        if decision.status == "TAMAMLANDI":
            break

    assert decision is not None
    assert decision.status == "TAMAMLANDI"
    assert decision.message_to_agent == ""
    assert engine.phase_key == PHASE_ORDER[-1]


def test_engine_marks_partial_progress_honestly() -> None:
    """Kanıtsız geçilen aşama hafızada "kısmi" olarak işaretlenir."""
    engine = LocalDecisionEngine(project_idea="Dürüstlük")
    engine.kickoff(max_turns=30)

    partial_seen = False
    for turn in range(1, 25):
        decision = engine.next_step(
            completed_turns=turn,
            max_turns=30,
            planned_turns=20,
            current_phase=engine.phase_key,
            agent_reply_text="yaptım",
            sandbox_evidence="",
        )
        if "kısmi tamamlandı" in decision.evaluation:
            partial_seen = True
            break

    assert partial_seen, "Kanıtsız ilerleme 'kısmi' olarak raporlanmalı"


def test_engine_forbids_ask_user_when_agent_is_blocked() -> None:
    engine = LocalDecisionEngine(project_idea="Onay penceresi")
    engine.kickoff(max_turns=10)

    decision = engine.next_step(
        completed_turns=1,
        max_turns=10,
        planned_turns=6,
        current_phase=PHASE_ORDER[0],
        agent_reply_text="ask_user ile onay istedim",
        sandbox_evidence="ETKİLEŞİM ENGELİ: approval dialog",
        has_blocker=True,
    )

    assert decision.status == "DEVAM"
    assert "ask_user yasak" in decision.message_to_agent


def test_engine_sync_adopts_phase_after_resume() -> None:
    engine = LocalDecisionEngine(project_idea="Devam")

    engine.sync(current_phase="3_DENEYIM_VE_CILA")

    assert engine.phase_key == "3_DENEYIM_VE_CILA"
    decision = engine.next_step(
        completed_turns=8,
        max_turns=20,
        planned_turns=10,
        current_phase="3_DENEYIM_VE_CILA",
        agent_reply_text="cila uygulandı",
        sandbox_evidence="",
    )
    assert decision.phase == "3_DENEYIM_VE_CILA"


@pytest.mark.asyncio
async def test_local_bridge_refuses_to_call_max() -> None:
    bridge = LocalMaxBridge()

    assert bridge.account_identities() == frozenset()
    with pytest.raises(MaxBridgeError):
        await bridge.complete(system_prompt="s", user_prompt="u")


def test_helpers_and_evidence_words_are_exposed() -> None:
    assert compact("  çok   fazla\nboşluk  ", 100) == "çok fazla boşluk"
    assert compact("x" * 300, 20).endswith("…")
    assert EVIDENCE_WORDS, "kanıt sözcükleri doküman/test için dışa açık olmalı"


# --------------------------------------------------------------------------- #
# 2. Orkestratör entegrasyonu: yerel modda dış çağrı YOK, koşu yürür
# --------------------------------------------------------------------------- #


class _ExplodingBridge:
    """Yerel modda bu köprü HİÇ çağrılmamalı; çağrılırsa test patlar."""

    async def startup(self) -> None:  # pragma: no cover - savunma
        raise AssertionError("yerel modda Max köprüsü kurulmamalı")

    async def shutdown(self) -> None:
        return None

    def account_identity(self) -> str:
        return ""

    def account_identities(self) -> frozenset[str]:
        return frozenset()

    async def connect(self, **kwargs: Any) -> Any:  # pragma: no cover
        raise AssertionError("yerel modda Max köprüsü çağrılmamalı")

    async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        raise AssertionError("yerel modda Max'a hiç sorulmamalı")


@pytest.mark.asyncio
async def test_orchestrator_local_mode_runs_without_any_max_call(
    tmp_path: Path,
) -> None:
    from app.autopilot.orchestrator import AutopilotConfig, AutopilotOrchestrator
    from tests.test_autopilot import _FlakyAgent

    notes: list[str] = []

    class _Alerter:
        enabled = True

        async def send(self, text: str, label: str = "") -> None:
            notes.append(text)

    async def _no_wait(_self: Any, _seconds: float) -> bool:
        return True

    original = AutopilotOrchestrator._sleep_interruptible
    AutopilotOrchestrator._sleep_interruptible = _no_wait  # type: ignore[method-assign]
    try:
        orch = AutopilotOrchestrator(
            config=AutopilotConfig(
                project_idea="Yerel karar modu",
                max_turns=3,
                gap_min_seconds=0.0,
                gap_max_seconds=0.0,
                local_decisions=True,
                state_file=tmp_path / "local-mode.json",
            ),
            agent=_FlakyAgent(failures=0),
            max_bridge=_ExplodingBridge(),  # type: ignore[arg-type]
            alerter=_Alerter(),  # type: ignore[arg-type]
        )
        state = await orch.run()
    finally:
        AutopilotOrchestrator._sleep_interruptible = original  # type: ignore[method-assign]

    assert state.decision_mode == "local"
    assert state.status in {"completed", "max_turns_reached"}
    assert len(state.turns) >= 1
    assert all(turn.sent_to_agent for turn in state.turns)
    assert all("AŞAMA" in turn.sent_to_agent for turn in state.turns)
    assert "hata ile durdu" not in "\n".join(notes)


@pytest.mark.asyncio
async def test_local_mode_accepts_goals_without_waiting_for_approval(
    tmp_path: Path,
) -> None:
    """Aşama bitişi `HEDEF_TAMAM` → hedef geçmişine yazılır, onay beklenmez."""
    from app.autopilot.orchestrator import AutopilotConfig, AutopilotOrchestrator
    from tests.test_autopilot import _FlakyAgent

    messages: list[str] = []

    class _Alerter:
        enabled = True

        async def send(self, text: str, label: str = "") -> None:
            messages.append(text)

    async def _no_wait(_self: Any, _seconds: float) -> bool:
        return True

    original = AutopilotOrchestrator._sleep_interruptible
    AutopilotOrchestrator._sleep_interruptible = _no_wait  # type: ignore[method-assign]
    try:
        orch = AutopilotOrchestrator(
            config=AutopilotConfig(
                project_idea="Hedef kabulü",
                max_turns=8,
                gap_min_seconds=0.0,
                gap_max_seconds=0.0,
                local_decisions=True,
                state_file=tmp_path / "local-goals.json",
            ),
            agent=_FlakyAgent(failures=0),
            max_bridge=LocalMaxBridge(),
            alerter=_Alerter(),  # type: ignore[arg-type]
        )
        # Ajan her turda güçlü kanıt üretiyor ("GET / 200 döndü"): aşamalar kapanır.
        state = await orch.run()
    finally:
        AutopilotOrchestrator._sleep_interruptible = original  # type: ignore[method-assign]

    # Onay beklenmeden hedef kabulü kayda geçti ve Telegram'a yazıldı.
    assert state.goal_history, "Hedef kabulü kayda geçmeli"
    assert state.goal_cycle >= 2
    joined = "\n".join(messages)
    assert "Hedef 1 kabul edildi" in joined
    assert "Ürün sahibi onayı beklenmeden" in joined
    # Aşama gerçekten ilerledi.
    assert state.current_phase != PHASE_ORDER[0]


@pytest.mark.asyncio
async def test_simple_max_errors_do_not_stop_local_run(tmp_path: Path) -> None:
    """429 / boş yanıt / model yok: yerel modda koşu yine de tur üretir."""
    from app.autopilot.orchestrator import AutopilotConfig, AutopilotOrchestrator
    from tests.test_autopilot import _FlakyAgent

    class _QuotaBridge:
        """Her çağrıda 429 fırlatır (yerel modda çağrılmamalı)."""

        async def startup(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

        def account_identity(self) -> str:
            return "quota"

        def account_identities(self) -> frozenset[str]:
            return frozenset({"quota"})

        async def connect(self, **kwargs: Any) -> Any:
            raise MaxBridgeError("429 Too Many Requests")

        async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
            raise MaxBridgeError("429 Too Many Requests")

    async def _no_wait(_self: Any, _seconds: float) -> bool:
        return True

    original = AutopilotOrchestrator._sleep_interruptible
    AutopilotOrchestrator._sleep_interruptible = _no_wait  # type: ignore[method-assign]
    try:
        orch = AutopilotOrchestrator(
            config=AutopilotConfig(
                project_idea="Kota hatası",
                max_turns=2,
                gap_min_seconds=0.0,
                gap_max_seconds=0.0,
                local_decisions=True,
                max_cooldown_schedule=(0.01,),
                max_bridge_patience_seconds=0.0,
                state_file=tmp_path / "local-quota.json",
            ),
            agent=_FlakyAgent(failures=0),
            max_bridge=_QuotaBridge(),  # type: ignore[arg-type]
        )
        state = await orch.run()
    finally:
        AutopilotOrchestrator._sleep_interruptible = original  # type: ignore[method-assign]

    assert state.status not in {"failed", "stopped"}
    assert state.turns
    assert all("TAKILDI" not in turn.sent_to_agent for turn in state.turns)


# --------------------------------------------------------------------------- #
# 3. Restart sonrası `/devam`: yerel modda hiçbir ek servis gerekmez
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_resume_from_disk_needs_no_max_service_in_local_mode(
    tmp_path: Path,
) -> None:
    """Süreç yeniden başladıysa `stopped` koşu `/devam` ile yerel motorda sürer.

    Eski davranış: diskten geri yüklenen koşu için süreç içi `max` servisi
    şarttı; yoksa "sürdürmek için süreç içi max servisi gerekli" hatası
    veriyordu. Restart'ın olağan olduğu ortamda bu basit bir engeldi.
    """
    import json

    from app.autopilot.agent_client import AgentSessionClient
    from app.autopilot.manager import AutopilotManager
    from app.autopilot.orchestrator import AutopilotRunState
    from tests.test_autopilot import _build_windows_cmd_input_curl

    agent_curl = _build_windows_cmd_input_curl(sub="slot1-keeper")
    chat_id = AgentSessionClient.from_curl(agent_curl).config.chat_id
    state = AutopilotRunState(
        run_id="auto_localresume",
        chat_id=chat_id,
        project_idea="Restart sonrası sürdürme",
        status="stopped",
        current_turn=2,
        max_turns=6,
        decision_mode="local",
        current_phase="2_YARATICI_DERINLIK",
    )
    (tmp_path / f"{state.run_id}.json").write_text(
        json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8"
    )

    manager = AutopilotManager(state_dir=tmp_path)

    # `in_process_service=None`: diskten gelen yerel koşu için servis gerekmez.
    resumed = manager.resume_run(
        state.run_id,
        agent_curl=agent_curl,
        max_mode="local",
    )
    assert resumed is not None
    assert resumed.decision_mode == "local"

    managed = manager._runs[resumed.run_id]
    # Ayar-kontrolü: karar motoru gerçekten yerel.
    assert managed.orchestrator.config.local_decisions is True
    assert managed.orchestrator._local_engine is not None
    assert managed.orchestrator._local_engine.phase_key == "2_YARATICI_DERINLIK"
    # Koşu gerçekten çalışmaya başladı; temiz kapat.
    manager.stop_run(resumed.run_id, force=True)
    await asyncio.gather(managed.task, return_exceptions=True)


@pytest.mark.asyncio
async def test_local_mode_skips_same_account_guard(tmp_path: Path) -> None:
    """Yerel modda Max oturumu yok: aynı-hesap çakışma koruması engellemez.

    Aksi hâlde kullanıcı tek Google hesabıyla çalışırken koşu hiç başlamıyordu
    ("Agent cURL'ü ile Max cURL'ü AYNI Google hesabına ait"). Yerel motorda Max
    köprüsü hiç kurulmadığı için bu çakışma fiziksel olarak imkânsızdır.
    """
    from app.autopilot.orchestrator import AutopilotConfig, AutopilotOrchestrator
    from tests.test_autopilot import _FlakyAgent

    class _SameAccountBridge:
        async def startup(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

        def account_identity(self) -> str:
            return "agent-flaky-sub"  # ajanla AYNI hesap

        def account_identities(self) -> frozenset[str]:
            return frozenset({"agent-flaky-sub"})

        async def connect(self, **kwargs: Any) -> Any:
            return SimpleNamespace(last_assistant_message=None, has_pending_turn=False)

        async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
            raise MaxBridgeError("yerel modda çağrılmamalı")

    async def _no_wait(_self: Any, _seconds: float) -> bool:
        return True

    original = AutopilotOrchestrator._sleep_interruptible
    AutopilotOrchestrator._sleep_interruptible = _no_wait  # type: ignore[method-assign]
    try:
        orch = AutopilotOrchestrator(
            config=AutopilotConfig(
                project_idea="Aynı hesap",
                max_turns=1,
                gap_min_seconds=0.0,
                gap_max_seconds=0.0,
                local_decisions=True,
                state_file=tmp_path / "same-account.json",
            ),
            agent=_FlakyAgent(failures=0),
            max_bridge=_SameAccountBridge(),  # type: ignore[arg-type]
        )
        state = await orch.run()
    finally:
        AutopilotOrchestrator._sleep_interruptible = original  # type: ignore[method-assign]

    assert state.status not in {"failed", "stopped"}
    assert state.turns


# --------------------------------------------------------------------------- #
# 4. Teslim raporu: tek uzun mesaj, ~8000 karakter tavanı, dış bağımlılık yok
# --------------------------------------------------------------------------- #


def test_clamp_report_keeps_short_reports_and_marks_long_ones() -> None:
    from app.autopilot.orchestrator import REPORT_MAX_CHARS, _clamp_report

    short = "başlık\nsatır 1\nsatır 2"
    assert _clamp_report(short) == short

    long_text = "\n".join(f"satır {i} " + "x" * 40 for i in range(600))
    clamped = _clamp_report(long_text, limit=2000)

    assert len(clamped) <= 2000 + len("\n… (rapor kısaltıldı; ayrıntı için /durum ve /rapor)")
    assert "rapor kısaltıldı" in clamped
    assert REPORT_MAX_CHARS == 8000
    # Son satır yarım bırakılmaz.
    assert all(len(line) >= 5 for line in clamped.splitlines()[:-1])


def test_local_report_body_uses_goals_evidence_and_pending_items() -> None:
    """Rapor Max/LLM'e sormadan, gerçek tur kayıtlarından kurulur."""
    from app.autopilot.orchestrator import (
        AutopilotConfig,
        AutopilotOrchestrator,
        AutopilotTurnRecord,
    )

    orch = AutopilotOrchestrator(
        config=AutopilotConfig(project_idea="Rapor", max_turns=4, local_decisions=True),
        agent=SimpleNamespace(
            account_identity=lambda: "a",
            config=SimpleNamespace(chat_id="c1", target_domain="proje.test"),
        ),
        max_bridge=LocalMaxBridge(),
    )
    orch.state.goal_history = [
        {"cycle": "1", "goal": "Çekirdek akışı kur", "evidence": "GET / 200 döndü"}
    ]
    orch.state.turns = [
        AutopilotTurnRecord(
            turn=1,
            phase=PHASE_ORDER[0],
            max_status="HEDEF_TAMAM",
            max_evaluation="ok",
            sent_to_agent="talimat",
            agent_message_id="m1",
            agent_reply_text="yaptım",
            sandbox_evidence="pytest -> 5 passed",
            tool_count=1,
            bash_count=1,
            error_tool_count=0,
            duration_seconds=1.0,
            completed_at="2026-12-01T00:00:00Z",
        )
    ]
    orch.state.memory_summary = "- [x] Aşama 1\n- [ ] 🧪 Doğrulama & sunucu — bekliyor"

    body = orch._local_report_body()

    assert "Kabul edilen hedefler" in body
    assert "Çekirdek akışı kur" in body
    assert "pytest -> 5 passed" in body
    assert "Kalan işler" in body


@pytest.mark.asyncio
async def test_completion_report_is_single_message_within_char_cap(
    tmp_path: Path,
) -> None:
    """Bitişte gelen teslim mesajı tek uzun mesaj ve 8000 karakteri aşmaz."""
    from app.autopilot.orchestrator import (
        REPORT_MAX_CHARS,
        AutopilotConfig,
        AutopilotOrchestrator,
    )
    from tests.test_autopilot import _FlakyAgent

    sent: list[str] = []

    class _Alerter:
        enabled = True

        async def send(self, text: str, label: str = "") -> None:
            sent.append(text)

    async def _no_wait(_self: Any, _seconds: float) -> bool:
        return True

    original = AutopilotOrchestrator._sleep_interruptible
    AutopilotOrchestrator._sleep_interruptible = _no_wait  # type: ignore[method-assign]
    try:
        orch = AutopilotOrchestrator(
            config=AutopilotConfig(
                project_idea="Rapor boyutu",
                max_turns=3,
                gap_min_seconds=0.0,
                gap_max_seconds=0.0,
                local_decisions=True,
                enable_handoff_report=False,  # rapor yerelde kurulur, bekleme yok
                state_file=tmp_path / "report.json",
            ),
            agent=_FlakyAgent(failures=0),
            max_bridge=LocalMaxBridge(),
            alerter=_Alerter(),  # type: ignore[arg-type]
        )
        state = await orch.run()
    finally:
        AutopilotOrchestrator._sleep_interruptible = original  # type: ignore[method-assign]

    report = "\n".join(sent)
    assert state.status in {"completed", "max_turns_reached"}
    assert report
    # Telegram parçaları ayrı ayrı sayılır: toplam rapor tavanı aşılmamalı.
    assert len(report) <= REPORT_MAX_CHARS + 200
    assert "Teslim Özeti" in report


# --------------------------------------------------------------------------- #
# 5. Bağlantı (connect) kesintisi: koşu `failed` değil, sabırla dener / `stopped`
# --------------------------------------------------------------------------- #


class _ConnectOutageAgent:
    """`connect()` çağrısı ağ hatası veren ajan (DNS/5xx senaryosu)."""

    def __init__(self, failures: int = 1) -> None:
        from app.upstream.exceptions import UpstreamNetworkError

        self._err = UpstreamNetworkError
        self.remaining = failures
        self.connect_calls = 0
        self.config = SimpleNamespace(chat_id="chat-connect", target_domain="proje.test")

    def account_identity(self) -> str:
        return "agent-connect-sub"

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def connect(self, **kwargs: Any) -> Any:
        self.connect_calls += 1
        if self.remaining > 0:
            self.remaining -= 1
            raise self._err("Agent durum ağ hatası: Name or service not known")
        return SimpleNamespace(last_assistant_message=None, has_pending_turn=False)

    async def send_and_wait(self, text: str, *, on_delta: Any = None) -> Any:
        from app.autopilot.events_parser import AgentMessage

        return AgentMessage(
            id=f"m{self.connect_calls}",
            role="assistant",
            text="Sunucu 0.0.0.0:8000 üzerinde çalışıyor; GET / 200 döndü.",
            tools=[],
        )


@pytest.mark.asyncio
async def test_connect_outage_is_retried_and_run_continues(tmp_path: Path) -> None:
    """Canlı doğrulamada görülen kusur: connect ağ hatası koşuyu `failed` yapıyordu."""
    from app.autopilot.orchestrator import AutopilotConfig, AutopilotOrchestrator

    notes: list[str] = []

    async def _no_wait(_self: Any, _seconds: float) -> bool:
        return True

    original = AutopilotOrchestrator._sleep_interruptible
    AutopilotOrchestrator._sleep_interruptible = _no_wait  # type: ignore[method-assign]
    try:
        agent = _ConnectOutageAgent(failures=2)
        orch = AutopilotOrchestrator(
            config=AutopilotConfig(
                project_idea="Bağlantı kesintisi",
                max_turns=1,
                gap_min_seconds=0.0,
                gap_max_seconds=0.0,
                local_decisions=True,
                state_file=tmp_path / "connect-outage.json",
            ),
            agent=agent,  # type: ignore[arg-type]
            max_bridge=LocalMaxBridge(),
            on_progress=lambda _st, note: notes.append(note),
        )
        state = await orch.run()
    finally:
        AutopilotOrchestrator._sleep_interruptible = original  # type: ignore[method-assign]

    assert agent.connect_calls >= 3
    assert state.status not in {"failed", "stopped"}
    assert state.turns
    assert "Agent oturumuna bağlanılamadı" in "\n".join(notes)


@pytest.mark.asyncio
async def test_connect_outage_stops_resumable_not_failed(tmp_path: Path) -> None:
    """Sabır bütçesi yoksa bile koşu `stopped` + `/devam` olur (kırmızı alarm yok)."""
    from app.autopilot.orchestrator import AutopilotConfig, AutopilotOrchestrator

    alerts: list[str] = []

    class _Alerter:
        enabled = True

        async def send(self, text: str, label: str = "") -> None:
            alerts.append(text)

    async def _no_wait(_self: Any, _seconds: float) -> bool:
        return True

    original = AutopilotOrchestrator._sleep_interruptible
    AutopilotOrchestrator._sleep_interruptible = _no_wait  # type: ignore[method-assign]
    try:
        orch = AutopilotOrchestrator(
            config=AutopilotConfig(
                project_idea="Kalıcı DNS hatası",
                max_turns=1,
                gap_min_seconds=0.0,
                gap_max_seconds=0.0,
                local_decisions=True,
                agent_patience_seconds=0.0,  # sabır bütçesi kapalı → hemen dur
                state_file=tmp_path / "connect-dead.json",
            ),
            agent=_ConnectOutageAgent(failures=99),  # type: ignore[arg-type]
            max_bridge=LocalMaxBridge(),
            alerter=_Alerter(),  # type: ignore[arg-type]
        )
        state = await orch.run()
    finally:
        AutopilotOrchestrator._sleep_interruptible = original  # type: ignore[method-assign]

    assert state.status == "stopped"
    assert "/devam" in state.stop_reason
    joined = "\n".join(alerts)
    assert "hata ile durdu" not in joined
    assert "duraklatıldı" in joined
