"""Filo sağlayıcı akışının iç olay şemaları (`StreamEvent`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EventType(str, Enum):
    """Sağlayıcıdan gelen iç olay türleri (OpenAI SSE'sinin iç karşılığı)."""

    TEXT = "text"
    START = "start"
    DATA = "data"
    MESSAGE_ANNOTATION = "message_annotation"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    REASONING = "reasoning"
    ERROR = "error"
    STEP_FINISH = "step_finish"
    FINISH = "finish"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class StreamEvent:
    """Ayrıştırılmış tek bir upstream akış olayı."""

    type: EventType
    text: str = ""
    raw_code: str = ""
    data: Any = None
    finish_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)

    @property
    def is_terminal(self) -> bool:
        return self.type in (EventType.FINISH, EventType.ERROR)
