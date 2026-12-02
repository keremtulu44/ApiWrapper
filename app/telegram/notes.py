"""Telegram `/not` kişisel not ve bilgi kasası."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

MAX_NOTES_PER_CHAT = 50
MAX_NOTE_CHARS = 1000


@dataclass(slots=True)
class NoteEntry:
    text: str
    created_at: str


@dataclass(slots=True)
class ChatNotes:
    chat_id: int
    items: list[NoteEntry] = field(default_factory=list)


class NoteStore:
    """Sohbet başına kişisel notları bellek + opsiyonel JSON dosyasında tutar."""

    def __init__(self, state_file: Path | None = None) -> None:
        self._state_file = state_file
        self._chats: dict[int, ChatNotes] = {}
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
        for key, items in raw.items():
            if not isinstance(items, list):
                continue
            try:
                chat_id = int(key)
            except ValueError:
                continue
            parsed: list[NoteEntry] = []
            for entry in items[:MAX_NOTES_PER_CHAT]:
                if isinstance(entry, dict) and isinstance(entry.get("text"), str):
                    text = entry["text"].strip()
                    if text:
                        parsed.append(
                            NoteEntry(
                                text=text[:MAX_NOTE_CHARS],
                                created_at=str(entry.get("created_at") or ""),
                            )
                        )
            self._chats[chat_id] = ChatNotes(chat_id=chat_id, items=parsed)

    def _save(self) -> None:
        if self._state_file is None:
            return
        payload = {
            str(chat_id): [
                {"text": item.text, "created_at": item.created_at}
                for item in chat.items
            ]
            for chat_id, chat in self._chats.items()
            if chat.items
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

    def list_notes(self, chat_id: int) -> list[NoteEntry]:
        chat = self._chats.get(chat_id)
        return list(chat.items) if chat else []

    def add_note(self, chat_id: int, text: str) -> tuple[bool, str]:
        cleaned = " ".join(text.split()).strip()
        if not cleaned:
            return False, "Not boş olamaz. Örnek: `/not ekle Müşteri API limiti 15/gün`"
        if len(cleaned) > MAX_NOTE_CHARS:
            cleaned = cleaned[:MAX_NOTE_CHARS].rstrip()
        chat = self._chats.get(chat_id)
        if chat is None:
            chat = ChatNotes(chat_id=chat_id)
            self._chats[chat_id] = chat
        if len(chat.items) >= MAX_NOTES_PER_CHAT:
            return (
                False,
                f"En fazla {MAX_NOTES_PER_CHAT} not saklanabilir. "
                "Önce `/not sil <no>` ile eski bir notu silin.",
            )
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        chat.items.append(NoteEntry(text=cleaned, created_at=stamp))
        self._save()
        return True, cleaned

    def search_notes(self, chat_id: int, query: str) -> list[tuple[int, NoteEntry]]:
        q = query.strip().lower()
        notes = self.list_notes(chat_id)
        if not q:
            return [(idx, item) for idx, item in enumerate(notes, start=1)]
        terms = [t for t in q.split() if t]
        matches: list[tuple[int, NoteEntry]] = []
        for idx, item in enumerate(notes, start=1):
            hay = item.text.lower()
            if all(term in hay for term in terms):
                matches.append((idx, item))
        return matches

    def remove_note(self, chat_id: int, target: str) -> tuple[bool, str]:
        chat = self._chats.get(chat_id)
        cleaned = target.strip().lower()
        if cleaned in {"hepsi", "tum", "tümü", "all"}:
            count = len(chat.items) if chat else 0
            if chat:
                chat.items.clear()
                self._save()
            return True, f"{count} not temizlendi."
        if not chat or not chat.items:
            return False, "Kayıtlı not yok."
        try:
            idx = int(cleaned) - 1
        except ValueError:
            return False, "Silmek için numara veya `hepsi` yazın (ör. `/not sil 1`)."
        if idx < 0 or idx >= len(chat.items):
            return False, f"Geçersiz numara. 1 ile {len(chat.items)} arasında bir numara yazın."
        removed = chat.items.pop(idx)
        self._save()
        return True, f"Silindi: {removed.text}"

    def build_qa_context(self, chat_id: int, max_chars: int = 8000) -> str:
        notes = self.list_notes(chat_id)
        if not notes:
            return ""
        lines: list[str] = []
        total = 0
        for idx, item in enumerate(reversed(notes), start=1):
            line = f"[{len(notes) - idx + 1}] ({item.created_at}) {item.text}"
            if total + len(line) > max_chars:
                break
            lines.append(line)
            total += len(line)
        lines.reverse()
        return "\n".join(lines)
