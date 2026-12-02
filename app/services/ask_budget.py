"""`/v1/ask` dış sistem istekleri için günlük kota ve karakter zarfı takibi."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.core.errors import APIWrapperError, InvalidRequestError
from app.schemas.openai import ChatCompletionRequest


@dataclass(slots=True)
class AskBudgetTracker:
    """UTC günlük dış istek sayacı ve karakter zarfı denetçisi.

    Varsayılan limitler 0'dır (sınırsız / yalnız küresel sınır geçerli).
    Örneğin `ASK_DAILY_LIMIT=15` ve `ASK_MAX_PROMPT_CHARS=7500` verildiğinde,
    dış sistemden gelen isteklerin günlük adedini ve mesaj başına karakter
    sınırını sağlayıcı kotası tüketmeden önce denetler. `state_file` verilirse
    sayaçları diske kaydedip restart sonrası aynı UTC günü için geri yükler.
    """

    daily_limit: int = 0
    max_prompt_chars: int = 0
    state_file: Path | None = None
    day: str = ""
    used_today: int = 0
    chars_today: int = 0
    rejected_today: int = 0
    warned_80_today: bool = False

    def __post_init__(self) -> None:
        self._load()

    def _load(self) -> None:
        if self.state_file is None or not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        today = datetime.now(timezone.utc).date().isoformat()
        if raw.get("day") != today:
            return
        self.day = today
        self.used_today = max(0, int(raw.get("used_today") or 0))
        self.chars_today = max(0, int(raw.get("chars_today") or 0))
        self.rejected_today = max(0, int(raw.get("rejected_today") or 0))
        self.warned_80_today = bool(raw.get("warned_80_today"))

    def _save(self) -> None:
        if self.state_file is None:
            return
        payload = {
            "day": self.day,
            "used_today": self.used_today,
            "chars_today": self.chars_today,
            "rejected_today": self.rejected_today,
            "warned_80_today": self.warned_80_today,
        }
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.state_file)
        except OSError:
            pass

    def _roll_day(self) -> None:
        today = datetime.now(timezone.utc).date().isoformat()
        if self.day != today:
            self.day = today
            self.used_today = 0
            self.chars_today = 0
            self.rejected_today = 0
            self.warned_80_today = False
            self._save()

    @staticmethod
    def prompt_chars(chat_request: ChatCompletionRequest) -> int:
        return sum(len(message.text_content()) for message in chat_request.messages)

    def check_and_record(self, chat_request: ChatCompletionRequest) -> bool:
        """Karakter ve günlük adet sınırını kontrol et; uygunsa sayaca yaz.

        Günlük limitin %80 eşiğine gün içinde ilk kez ulaşıldığında ``True``
        döner (çağıran operatör Telegram'ına tek seferlik uyarı gönderebilir).
        """
        self._roll_day()
        chars = self.prompt_chars(chat_request)
        if self.max_prompt_chars > 0 and chars > self.max_prompt_chars:
            self.rejected_today += 1
            self._save()
            raise InvalidRequestError(
                f"Prompt exceeds ASK_MAX_PROMPT_CHARS ({chars} > {self.max_prompt_chars}).",
                param="prompt",
            )
        if self.daily_limit > 0 and self.used_today >= self.daily_limit:
            self.rejected_today += 1
            self._save()
            raise APIWrapperError(
                f"Daily /v1/ask limit reached ({self.used_today}/{self.daily_limit}).",
                status_code=429,
                err_type="rate_limit_error",
                code="ask_daily_limit_reached",
            )
        self.used_today += 1
        self.chars_today += chars

        warned_now = False
        if self.daily_limit > 0 and not self.warned_80_today:
            threshold = math.ceil(self.daily_limit * 0.8)
            if self.used_today >= threshold:
                self.warned_80_today = True
                warned_now = True
        self._save()
        return warned_now

    def snapshot(self) -> dict[str, object]:
        self._roll_day()
        return {
            "day_utc": self.day,
            "used_today": self.used_today,
            "daily_limit": self.daily_limit or None,
            "remaining_today": (
                max(0, self.daily_limit - self.used_today)
                if self.daily_limit > 0
                else None
            ),
            "chars_today": self.chars_today,
            "max_prompt_chars": self.max_prompt_chars or None,
            "rejected_today": self.rejected_today,
            "warned_80_today": self.warned_80_today,
        }
