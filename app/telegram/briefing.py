"""Telegram `/takip` sabah/akşam otomatik `/web` brifing zamanlayıcısı."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _load_tr_tz() -> tzinfo:
    """`tzdata` bulunmayan minimal Docker imajlarında da TR saatini (UTC+3) ver."""
    try:
        return ZoneInfo("Europe/Istanbul")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=3), "TRT")


TR_TZ: tzinfo = _load_tr_tz()
DEFAULT_BRIEFING_TIMES: tuple[str, ...] = ("09:00", "20:00")
MAX_TOPICS_PER_CHAT = 10
MAX_TOPIC_CHARS = 160
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_schedule_times(raw: str) -> tuple[str, ...]:
    """``09:00,20:00`` veya ``kapali`` girdisini doğrulanmış saat demetine çevirir."""
    cleaned = raw.strip().lower()
    if cleaned in {"kapali", "kapalı", "off", "dur", "yok"}:
        return ()
    parts = [p.strip() for p in re.split(r"[\s,;]+", raw.strip()) if p.strip()]
    if not parts:
        raise ValueError("En az bir saat yazın (ör. `09:00, 20:00`) veya `kapali` deyin.")
    normalized: list[str] = []
    for part in parts:
        match = _TIME_RE.match(part)
        if not match:
            raise ValueError(f"Geçersiz saat biçimi: `{part}` (ör. 09:00 veya 20:30).")
        hh = int(match.group(1))
        mm = int(match.group(2))
        formatted = f"{hh:02d}:{mm:02d}"
        if formatted not in normalized:
            normalized.append(formatted)
    if len(normalized) > 6:
        raise ValueError("Günde en fazla 6 brifing saati tanımlanabilir.")
    return tuple(sorted(normalized))


@dataclass(slots=True)
class ChatBriefingConfig:
    chat_id: int
    topics: list[str] = field(default_factory=list)
    times: list[str] = field(default_factory=lambda: list(DEFAULT_BRIEFING_TIMES))
    last_sent_slots: list[str] = field(default_factory=list)


class BriefingStore:
    """Sohbet başına `/takip` konularını ve zamanlarını tutar."""

    def __init__(self, state_file: Path | None = None) -> None:
        self._state_file = state_file
        self._configs: dict[int, ChatBriefingConfig] = {}
        self._load()

    def _load(self) -> None:
        if self._state_file is None or not self._state_file.exists():
            return
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for key, item in raw.items():
            if not isinstance(item, dict):
                continue
            try:
                chat_id = int(key)
            except ValueError:
                continue
            topics = [
                str(t).strip()
                for t in (item.get("topics") or [])
                if isinstance(t, str) and t.strip()
            ][:MAX_TOPICS_PER_CHAT]
            times = [
                str(t).strip()
                for t in (item.get("times") or [])
                if isinstance(t, str) and _TIME_RE.match(t.strip())
            ]
            last_sent = [
                str(s).strip()
                for s in (item.get("last_sent_slots") or [])
                if isinstance(s, str) and s.strip()
            ][-20:]
            self._configs[chat_id] = ChatBriefingConfig(
                chat_id=chat_id,
                topics=topics,
                times=times,
                last_sent_slots=last_sent,
            )

    def _save(self) -> None:
        if self._state_file is None:
            return
        payload = {
            str(chat_id): {
                "topics": cfg.topics,
                "times": cfg.times,
                "last_sent_slots": cfg.last_sent_slots[-20:],
            }
            for chat_id, cfg in self._configs.items()
            if cfg.topics or cfg.times != list(DEFAULT_BRIEFING_TIMES)
        }
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self._state_file)
        except OSError:
            pass

    def get(self, chat_id: int) -> ChatBriefingConfig:
        cfg = self._configs.get(chat_id)
        if cfg is None:
            cfg = ChatBriefingConfig(chat_id=chat_id)
            self._configs[chat_id] = cfg
        return cfg

    def add_topic(self, chat_id: int, topic: str) -> tuple[bool, str]:
        cleaned = " ".join(topic.split()).strip()
        if not cleaned:
            return False, "Konu boş olamaz. Örnek: `/takip ekle Borsa İstanbul ve altın durumu`"
        if len(cleaned) > MAX_TOPIC_CHARS:
            cleaned = cleaned[:MAX_TOPIC_CHARS].rstrip()
        cfg = self.get(chat_id)
        if any(existing.lower() == cleaned.lower() for existing in cfg.topics):
            return False, f"Bu konu zaten listede: {cleaned}"
        if len(cfg.topics) >= MAX_TOPICS_PER_CHAT:
            return (
                False,
                f"En fazla {MAX_TOPICS_PER_CHAT} takip konusu eklenebilir. "
                "Önce `/takip sil <no>` ile yer açın.",
            )
        cfg.topics.append(cleaned)
        self._save()
        return True, cleaned

    def remove_topic(self, chat_id: int, target: str) -> tuple[bool, str]:
        cfg = self.get(chat_id)
        cleaned = target.strip().lower()
        if cleaned in {"hepsi", "tum", "tümü", "all"}:
            count = len(cfg.topics)
            cfg.topics.clear()
            self._save()
            return True, f"{count} takip konusu temizlendi."
        if not cfg.topics:
            return False, "Kayıtlı takip konusu yok."
        try:
            idx = int(cleaned) - 1
        except ValueError:
            return False, "Silmek için sıra numarası veya `hepsi` yazın (ör. `/takip sil 1`)."
        if idx < 0 or idx >= len(cfg.topics):
            return False, f"Geçersiz numara. 1 ile {len(cfg.topics)} arasında bir numara yazın."
        removed = cfg.topics.pop(idx)
        self._save()
        return True, f"Silindi: {removed}"

    def set_times(self, chat_id: int, raw: str) -> tuple[str, ...]:
        parsed = parse_schedule_times(raw)
        cfg = self.get(chat_id)
        cfg.times = list(parsed)
        self._save()
        return parsed

    def due_chats(self, now: datetime | None = None) -> list[tuple[int, str, list[str]]]:
        """Şu anki dakika için brifing gönderilmesi gereken sohbetleri döndürür."""
        local_now = (now or datetime.now(TR_TZ)).astimezone(TR_TZ)
        hhmm = local_now.strftime("%H:%M")
        slot_key = local_now.strftime("%Y-%m-%d %H:%M")
        due: list[tuple[int, str, list[str]]] = []
        for chat_id, cfg in self._configs.items():
            if not cfg.topics or hhmm not in cfg.times:
                continue
            if slot_key in cfg.last_sent_slots:
                continue
            cfg.last_sent_slots.append(slot_key)
            cfg.last_sent_slots = cfg.last_sent_slots[-20:]
            due.append((chat_id, hhmm, list(cfg.topics)))
        if due:
            self._save()
        return due

    @staticmethod
    def build_briefing_prompt(topics: list[str], label: str = "") -> str:
        joined = "\n".join(f"- {topic}" for topic in topics)
        header = f"({label} brifingi) " if label else ""
        return (
            f"{header}Aşağıdaki takip konularının her biri için en güncel durumu, "
            "son gelişmeleri ve önemli sayıları kısa, net Türkçe maddeler halinde özetle. "
            "Kaynak/tarih belirsizse tahmin yürütme:\n"
            f"{joined}"
        )
