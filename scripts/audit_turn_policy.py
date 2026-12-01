#!/usr/bin/env python3
"""Tur politikası **denetimi** — iddia değil ölçüm.

`simulate_turn_policy.py` sayıları verir; bu betik *neyin* gönderildiğini denetler:

1. Ajana giden talimatta iş-paketi sözleşmesi gerçekten var mı?
2. Telegram'a kaç mesaj, hangi uzunlukta, hangi etiketle gidiyor? (4096 sınırı)
3. Tur başına ortalama iş ve süre ne? Uzun turda mesaj patlaması oluyor mu?
4. Eski (bu sürümden önceki) durum dosyaları hâlâ yükleniyor mu? (deploy riski)

Kullanım::

    python scripts/audit_turn_policy.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.autopilot.orchestrator as orch_mod  # noqa: E402
from app.autopilot.events_parser import (  # noqa: E402
    AgentMessage,
    ToolExecutionEvidence,
)
from app.autopilot.local_engine import LocalMaxBridge  # noqa: E402
from app.autopilot.orchestrator import (  # noqa: E402
    AutopilotConfig,
    AutopilotOrchestrator,
    AutopilotRunState,
    AutopilotTurnRecord,
)

TELEGRAM_HARD_LIMIT = 4096
MICRO_REPLY = "Dosyayı açtım; sırada stil dosyası var."
PACKAGE_REPLY = (
    "Üç sayfa yazıldı, veri katmanı bağlandı. curl http://localhost:8000/ 200 döndü; "
    "pytest 14 passed, exit_code=0."
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 5_000.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TimeShim:
    def __init__(self, clock: FakeClock) -> None:
        import time as real_time

        self._real = real_time
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock.monotonic()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


@dataclass
class CapturingAlerter:
    """`TelegramAlerter` yerine geçen kayıt cihazı (ağ yok)."""

    enabled: bool = True
    messages: list[tuple[str, str]] = field(default_factory=list)

    async def send(self, text: str, label: str | None = None) -> bool:
        self.messages.append((label or "", text))
        return True


@dataclass
class ScriptedAgent:
    clock: FakeClock
    steps: list[tuple[float, str, int]]
    calls: int = 0
    prompts: list[str] = field(default_factory=list)
    config: Any = field(
        default_factory=lambda: SimpleNamespace(chat_id="audit", target_domain="audit.test")
    )

    def account_identity(self) -> str:
        return "agent-audit"

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def connect(self, **_kwargs: Any) -> Any:
        return SimpleNamespace(last_assistant_message=None, has_pending_turn=False)

    async def send_and_wait(self, text: str, *, on_delta: Any = None) -> AgentMessage:
        self.calls += 1
        self.prompts.append(text)
        index = min(self.calls - 1, len(self.steps) - 1)
        seconds, reply, tool_count = self.steps[index]
        self.clock.advance(seconds)
        tools = [
            ToolExecutionEvidence(
                tool_name="write_file", summary=f"src/dosya-{self.calls}-{i}.tsx"
            )
            for i in range(tool_count)
        ]
        return AgentMessage(
            id=f"audit-{self.calls}", role="assistant", text=reply, tools=tools
        )


@dataclass
class Audit:
    name: str
    turns: int
    calls: int
    continuations: int
    wall_minutes: float
    telegram: list[tuple[str, str]]
    first_prompt: str
    prompts: list[str]
    tool_counts: list[int]
    durations: list[float]

    @property
    def lengths(self) -> list[int]:
        return [len(text) for _label, text in self.telegram]


async def _run(
    name: str,
    *,
    steps: list[tuple[float, str, int]],
    max_turns: int,
) -> Audit:
    clock = FakeClock()
    agent = ScriptedAgent(clock=clock, steps=steps)
    alerter = CapturingAlerter()

    original_time = orch_mod.time
    original_sleep = AutopilotOrchestrator._sleep_interruptible

    async def _no_wait(_self: Any, _seconds: float) -> bool:
        return True

    orch_mod.time = TimeShim(clock)  # type: ignore[assignment]
    AutopilotOrchestrator._sleep_interruptible = _no_wait  # type: ignore[method-assign]
    try:
        orch = AutopilotOrchestrator(
            config=AutopilotConfig(
                project_idea="Denetim projesi",
                max_turns=max_turns,
                gap_min_seconds=0.0,
                gap_max_seconds=0.0,
                local_decisions=True,
                enable_handoff_report=False,
                state_file=Path(f"/tmp/audit-{name.replace(' ', '-')}.json"),
            ),
            agent=agent,  # type: ignore[arg-type]
            max_bridge=LocalMaxBridge(),
            alerter=alerter,  # type: ignore[arg-type]
        )
        state = await orch.run()
    finally:
        orch_mod.time = original_time  # type: ignore[assignment]
        AutopilotOrchestrator._sleep_interruptible = original_sleep  # type: ignore[method-assign]

    return Audit(
        name=name,
        turns=len(state.turns),
        calls=agent.calls,
        continuations=sum(t.continuations for t in state.turns),
        wall_minutes=sum(t.duration_seconds for t in state.turns) / 60.0,
        telegram=alerter.messages,
        first_prompt=agent.prompts[0] if agent.prompts else "",
        prompts=agent.prompts,
        tool_counts=[t.tool_count for t in state.turns],
        durations=[t.duration_seconds for t in state.turns],
    )


def _check_state_backward_compatibility() -> tuple[bool, str]:
    """Bu sürümden ÖNCE yazılmış durum dosyası hâlâ yüklenebiliyor mu?"""
    legacy = {
        "run_id": "auto_legacy",
        "chat_id": "chat",
        "project_idea": "eski koşu",
        "status": "stopped",
        "current_turn": 1,
        "max_turns": 24,
        "turns": [
            {
                "turn": 1,
                "phase": "1_VIZYON_VE_CEKIRDEK",
                "max_status": "DEVAM",
                "max_evaluation": "e",
                "sent_to_agent": "talimat",
                "agent_message_id": "m1",
                "agent_reply_text": "yanıt",
                "sandbox_evidence": "kanıt",
                "tool_count": 3,
                "bash_count": 1,
                "error_tool_count": 0,
                "duration_seconds": 61.0,
                "completed_at": "2026-11-30T20:00:00Z",
            }
        ],
    }
    try:
        state = AutopilotRunState.from_dict(legacy)
    except Exception as exc:  # noqa: BLE001 - denetim çıktısı için
        return False, f"{type(exc).__name__}: {exc}"
    record = state.turns[0]
    ok = (
        isinstance(record, AutopilotTurnRecord)
        and record.continuations == 0
        and record.tool_count == 3
    )
    return ok, "continuations=0 ile yüklendi" if ok else "alanlar bozuldu"


async def main() -> int:
    scenarios = [
        await _run(
            "kısa adımlar (eski şikâyet)",
            steps=[(40.0, MICRO_REPLY, 1)] * 12,
            max_turns=4,
        ),
        await _run(
            "90 dk iş paketi",
            steps=[(5_400.0, PACKAGE_REPLY, 6)] * 3,
            max_turns=3,
        ),
        await _run(
            "hiç çalışmayan ajan",
            steps=[(20.0, "Tamam hazır.", 0)],
            max_turns=3,
        ),
    ]

    print("=" * 96)
    print("1) AJANA GİDEN TALİMAT (ilk tur) — iş paketi sözleşmesi var mı?")
    print("=" * 96)
    first = scenarios[0].first_prompt
    checks = {
        "iş paketi ifadesi": "iş paketidir" in first,
        "20-90 dk kapsam": "20-90 dakikalık" in first,
        "1-2 saat serbest": "1-2 saat" in first,
        "kanıt zorunlu": "Kanıt zorunlu" in first,
        "ask_user yasağı": "ask_user" in first.lower(),
        "doğrulama komutu şartı": "doğrulama komutu" in first,
    }
    for label, passed in checks.items():
        print(f"  {'✅' if passed else '❌'} {label}")
    print(f"\n  Talimat uzunluğu: {len(first)} karakter")
    print("  --- ilk 12 satır ---")
    for line in first.splitlines()[:12]:
        print(f"  | {line}")

    print()
    print("=" * 96)
    print("2) TELEGRAM: mesaj sayısı, uzunluk, sınır")
    print("=" * 96)
    print(
        f"{'senaryo':26} {'tur':>4} {'çağrı':>6} {'nudge':>6} {'mesaj':>6} "
        f"{'ort krkt':>9} {'en uzun':>8} {'süre (dk)':>10}"
    )
    print("-" * 96)
    for item in scenarios:
        lengths = item.lengths
        avg = sum(lengths) / len(lengths) if lengths else 0
        longest = max(lengths) if lengths else 0
        nudges = sum(1 for prompt in item.prompts if "AYNI TURDA DEVAM" in prompt)
        print(
            f"{item.name:26} {item.turns:4d} {item.calls:6d} {nudges:6d} "
            f"{len(lengths):6d} {avg:9.0f} {longest:8d} {item.wall_minutes:10.1f}"
        )
        assert longest < TELEGRAM_HARD_LIMIT, "Telegram 4096 sınırı aşıldı!"

    print()
    print("2b) TELEGRAM ÖRNEKLERİ (ilk 2 mesaj, 90 dk senaryosu)")
    for label, text in scenarios[1].telegram[:2]:
        print(f"  [etiket={label or '-'}] {len(text)} karakter")
        for line in text.splitlines()[:6]:
            print(f"  | {line}")
        print("  ---")

    print()
    print("2c) AYNI TURDA DEVAM (nudge) mesajı")
    sample_nudge = next(
        (prompt for prompt in scenarios[0].prompts if "AYNI TURDA DEVAM" in prompt), ""
    )
    if sample_nudge:
        print(f"  uzunluk: {len(sample_nudge)} karakter · tur sayılmıyor, talimat hatırlatılıyor")
        for line in sample_nudge.splitlines()[:4]:
            print(f"  | {line}")
    else:
        print("  (bu senaryoda nudge gerekmedi)")

    print()
    print("3) TUR BAŞINA İŞ")
    for item in scenarios:
        if not item.turns:
            continue
        tools = sum(item.tool_counts)
        print(
            f"  {item.name:26} tur başına "
            f"{sum(item.durations) / item.turns / 60:5.0f} dk · "
            f"{tools / item.turns:4.1f} dosya/komut dokunuşu · "
            f"turda {item.continuations / item.turns:.1f} birleştirme"
        )

    print()
    print("4) DAĞITIM RİSKİ: eski durum dosyası uyumu")
    ok, detail = _check_state_backward_compatibility()
    print(f"  {'✅' if ok else '❌'} {detail}")
    print(f"\n  örnek eski kayıt: {json.dumps({'continuations': 'yok'})}")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
