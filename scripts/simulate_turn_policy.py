#!/usr/bin/env python3
"""Tur politikası simülasyonu — "3-5 dakikalık iş 20 tura bölünüyor" kanıtı.

Gerçek orkestratörü, sahte bir Agent ve **sahte bir saat** ile çalıştırır:

* ``eski``      : mikro tur birleştirme KAPALI; ajan her adımda erken dönüyor
* ``yeni``      : birleştirme açık; aynı ajan aynı işi daha az turda bitiriyor
* ``paket``     : düzgün ajan; tur başına 90 dakikalık tek iş paketi
* ``çalışmayan``: hiç araç çalıştırmayan ajan (dürtme freni: tur başına 1 dürtme)

Çıktı: senaryo başına tur sayısı, ajan çağrısı, karar sayısı ve duvar saati.

Kullanım::

    python scripts/simulate_turn_policy.py
"""

from __future__ import annotations

import asyncio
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
)

#: Karşılaştırmanın ortak paydası: 12 küçük adımdan oluşan tek bir iş.
JOB_STEPS = 12

MICRO_REPLY = "Dosyayı açtım; sırada stil dosyası var."
PACKAGE_REPLY = (
    "Üç sayfa yazıldı, veri katmanı bağlandı. curl http://localhost:8000/ 200 döndü; "
    "pytest 14 passed, exit_code=0."
)


class FakeClock:
    """Yalnız sahte ajan çalışırken ilerleyen saat (gerçek bekleme yok)."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TimeShim:
    """`orchestrator.time` yerine geçen, yalnız `monotonic`'i ezen vekil."""

    def __init__(self, clock: FakeClock) -> None:
        import time as real_time

        self._real = real_time
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock.monotonic()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


@dataclass
class ScriptedAgent:
    """Adım adım davranış: her çağrıda ne kadar süre çalışır, kaç araç kullanır."""

    clock: FakeClock
    steps: list[tuple[float, str, int]]
    calls: int = 0
    prompts: list[str] = field(default_factory=list)
    config: Any = field(
        default_factory=lambda: SimpleNamespace(chat_id="sim-chat", target_domain="sim.test")
    )

    def account_identity(self) -> str:
        return "agent-sim"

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
            id=f"sim-{self.calls}", role="assistant", text=reply, tools=tools
        )


@dataclass
class Result:
    name: str
    turns: int
    calls: int
    continuations: int
    minutes: float
    status: str
    #: 12 adımlık ortak işi bitirmek için kaç tur / kaç çağrı gerekti.
    turns_for_job: int | None = None
    calls_for_job: int | None = None


async def _run(
    name: str,
    *,
    steps: list[tuple[float, str, int]],
    max_turns: int,
    continuations: int,
) -> Result:
    clock = FakeClock()
    agent = ScriptedAgent(clock=clock, steps=steps)

    original_time = orch_mod.time
    original_continuations = orch_mod.MICRO_TURN_MAX_CONTINUATIONS
    original_sleep = AutopilotOrchestrator._sleep_interruptible

    async def _no_wait(_self: Any, _seconds: float) -> bool:  # pragma: no cover - sim
        return True

    orch_mod.time = TimeShim(clock)  # type: ignore[assignment]
    orch_mod.MICRO_TURN_MAX_CONTINUATIONS = continuations
    AutopilotOrchestrator._sleep_interruptible = _no_wait  # type: ignore[method-assign]
    try:
        orch = AutopilotOrchestrator(
            config=AutopilotConfig(
                project_idea="Simülasyon projesi",
                max_turns=max_turns,
                gap_min_seconds=0.0,
                gap_max_seconds=0.0,
                local_decisions=True,
                enable_handoff_report=False,
                state_file=Path(f"/tmp/turn-policy-{name}.json"),
            ),
            agent=agent,  # type: ignore[arg-type]
            max_bridge=LocalMaxBridge(),
        )
        state = await orch.run()
    finally:
        orch_mod.time = original_time  # type: ignore[assignment]
        orch_mod.MICRO_TURN_MAX_CONTINUATIONS = original_continuations
        AutopilotOrchestrator._sleep_interruptible = original_sleep  # type: ignore[method-assign]

    cumulative = 0
    turns_for_job: int | None = None
    calls_for_job: int | None = None
    for record in state.turns:
        cumulative += 1 + record.continuations
        if cumulative >= JOB_STEPS:
            turns_for_job = record.turn
            calls_for_job = cumulative
            break

    return Result(
        name=name,
        turns=len(state.turns),
        calls=agent.calls,
        continuations=sum(t.continuations for t in state.turns),
        minutes=sum(t.duration_seconds for t in state.turns) / 60.0,
        status=state.status,
        turns_for_job=turns_for_job,
        calls_for_job=calls_for_job,
    )


async def main() -> None:
    # Parçalayan ajan: 12 mikro adım × 40 sn ≈ 8 dakikalık iş, her adım 1 dosya;
    # iş bitince büyük ve kanıtlı yanıt döner (gerçek ajan gibi).
    lazy_steps = [(40.0, MICRO_REPLY, 1) for _ in range(JOB_STEPS)]
    lazy_steps += [(600.0, PACKAGE_REPLY, 5)] * 12

    # Düzgün ajan: her turda 90 dakikalık iş paketi (1-2 saat normaldir).
    package_steps = [(5_400.0, PACKAGE_REPLY, 6) for _ in range(3)]

    # Hiç çalışmayan ajan: araç yok, yalnız "tamam" diyor.
    dead_steps = [(20.0, "Tamam, hazır.", 0)]

    results = [
        await _run(
            "eski (birleştirme yok)", steps=lazy_steps, max_turns=12, continuations=0
        ),
        await _run(
            "yeni (birleştirme açık)", steps=lazy_steps, max_turns=12, continuations=4
        ),
        await _run(
            "yeni + 90 dk iş paketi", steps=package_steps, max_turns=3, continuations=4
        ),
        await _run(
            "yeni + hiç çalışmayan ajan", steps=dead_steps, max_turns=12, continuations=4
        ),
    ]

    print(
        f"{'senaryo':30} {'tur':>4} {'ajan çağrısı':>13} {'birleştirme':>12} "
        f"{'12 adım/tur':>12} {'iş (dk)':>8}  durum"
    )
    print("-" * 104)
    for item in results:
        job = "-" if item.turns_for_job is None else str(item.turns_for_job)
        print(
            f"{item.name:30} {item.turns:4d} {item.calls:13d} "
            f"{item.continuations:12d} {job:>12} {item.minutes:8.1f}  {item.status}"
        )

    old, new = results[0], results[1]
    if old.turns_for_job and new.turns_for_job:
        saved = 100 * (old.turns_for_job - new.turns_for_job) / old.turns_for_job
        print(
            f"\nAynı 12 adımlık iş: {old.turns_for_job} tur/{old.calls_for_job} çağrı → "
            f"{new.turns_for_job} tur/{new.calls_for_job} çağrı "
            f"(%{saved:.0f} daha az tur, ajan işi aynı)."
        )
    print(
        "90 dakikalık iş paketi tek turda: "
        f"{results[2].turns} tur / {results[2].calls} çağrı / "
        f"{results[2].continuations} dürtme."
    )


if __name__ == "__main__":
    asyncio.run(main())
