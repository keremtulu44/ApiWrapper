"""Telegram ↔ OpenAI-compatible wrapper köprüsü (webhook gerektirmez).

Çalıştırma:
    TELEGRAM_BOT_TOKEN=... WRAPPER_BASE_URL=https://... \
    WRAPPER_API_KEY=... TELEGRAM_ALLOWED_CHAT_IDS=123456 \
    python -m app.telegram.bot

Bot yalnızca metin mesajını tek turluk bir chat/completions isteğine çevirir;
konuşma geçmişi veya veritabanı tutmaz. Token ve wrapper cevabının ham gövdesi
loglanmaz. İlk kurulumda allowlist boş bırakılıp /start ile chat ID öğrenilebilir;
bu modda wrapper'a hiçbir istek gönderilmez.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.autopilot.curl_parse import (
    detect_pasted_curl_kind,
    looks_like_agent_curl_start,
    reassemble_agent_curl_chunks,
    reassemble_upstream_curl_chunks,
)
from app.autopilot.orchestrator import (
    DEFAULT_AUTOPILOT_MAX_TURNS,
    MAX_CONFIGURED_AUTOPILOT_TURNS,
)
from app.core.diagnostics import format_failure
from app.core.logging import configure_logging, get_logger
from app.services.request_queue import SOURCE_HEADER
from app.services.url_reader import UrlReadError, fetch_url_text
from app.telegram.briefing import BriefingStore
from app.telegram.notes import NoteStore
from app.utils.backoff import full_jitter_delay

logger = get_logger(__name__)

_MAX_CHAT_HISTORY_MESSAGES = 12
_MAX_CHAT_HISTORY_CHARS = 10_000

_PROMPT_MODES: dict[str, str] = {
    "/kisalt": (
        "Verilen metni ana fikri ve kritik sayıları kaybetmeden "
        "en fazla 5 kısa, net Türkçe madde halinde özetle."
    ),
    "/cevir": (
        "Verilen metni doğal, akıcı Türkçeye çevir "
        "(metin zaten Türkçeyse İngilizceye çevir); yalnız çeviriyi yaz."
    ),
    "/hizli": (
        "Doğrudan, kısa ve öz Türkçe yanıt ver; gereksiz giriş, "
        "tekrar veya dolgu cümlesi yazma."
    ),
    "/derin": (
        "Konuyu teknik, yapılandırılmış ve kapsamlı biçimde analiz et; "
        "riskleri, alternatifleri ve somut adımları net başlıklarla yaz."
    ),
    "/kod": (
        "Temiz, üretime hazır, hatasız kod yaz veya incele; "
        "edge case'leri ve varsa kısa kullanım örneğini ekle."
    ),
}

_PROMPT_MODE_MODELS: dict[str, str] = {
    "/kisalt": "fast",
    "/cevir": "fast",
    "/hizli": "fast",
    "/derin": "deep",
    "/kod": "code",
}

_HELP = (
    "ApiWrapper botu aktif.\n"
    "Normal metin, fotoğraf, sesli not veya .txt/.log/.md dosyası gönderin; "
    "ücretsiz filo üzerinden yanıt üretilir (son 6 tur bağlamı hatırlanır).\n\n"
    "🌐 API Deposu & Ücretsiz Filo:\n"
    "• /depo — Canlı API Deposu komuta kartı (tek dokunuş butonlar)\n"
    "• /saglayicilar — Tüm sağlayıcı yuvalarının aktif modeli, sağlığı ve cooldown durumu\n"
    "• /web <soru> — Canlı web aramalı (Exa/Tavily/Serper) güncel durum/haber yanıtı\n"
    "• /oku <url> [soru] — Web sayfası/makale/GitHub metnini çekip özetle veya sor\n"
    "• /takip — Otomatik sabah/akşam /web brifingi (ekle/liste/sil/saat/simdi)\n"
    "• /not — Kişisel not kasası (ekle/liste/ara/sor/sil)\n"
    "• /kisalt <metin> · /cevir <metin> — Hızlı özet ve çeviri şablonları\n"
    "• /hizli <soru> · /derin <soru> · /kod <soru> — Görev bazlı model profili\n"
    "• /yeni — Telegram sohbet hafızasını sıfırla (yeni konu başlat)\n"
    "• /kullanim — Günlük filo tüketimi ve /v1/ask dış istek kotası özeti\n"
    "• Fotoğraf -> multimodal (vision) analizi · Sesli not -> Groq Whisper çözümü.\n"
    "• Normal mesajlar ve /v1/ask ücretsiz filoya gider; hedef-site fallback yoktur.\n\n"
    "🤖 Otopilot (Model A — Agent Mode Proje):\n"
    "• /agent_curl (veya /curl) — Agent Mode '/input' cURL'ünü yapıştır (+ /bitir)\n"
    "• /agent_test — Bellekteki Agent cURL oturumunun canlı sağlığını tekrar test et\n"
    "• /agent_test canlı — Sohbete gerçek yoklama gönder, cevabı kanıtla (kota harcar)\n"
    "• /bitir — Yapıştırılan (Telegram'ın böldüğü) tüm cURL parçalarını birleştir ve doğrula\n"
    "• /tur oto | /tur <1-60> — Otomatik tur veya sabit emniyet zarfı\n"
    "• /sure <1-168> — Uzun görev penceresi, saat (varsayılan 24)\n"
    "• /baslangic simdi | YYYY-AA-GG SS:DD — Başlangıç (Türkiye saati)\n"
    "• /gece — Yalnız 22:00–07:00 (TR) arasında çalıştır (isteğe bağlı)\n"
    "• /simdi [run_id] — 22:00'yi beklemeden hemen çalıştır / sıradaki projeyi uyandır\n"
    "• /devam [run_id] [simdi] — Taze cURL sonrası yarıda kalan projeyi kaldığı yerden sürdür\n"
    "• /menu (veya /panel) — Kontrol paneli: her proje kartı + tek dokunuş butonlar\n"
    "• /projeler (veya /durum) — Çalışan, sırada bekleyen ve biten projeleri listele\n"
    "• /durum <run_id> — Seçilen projenin tur/hafıza detayını ve Agent linkini gör\n"
    "• /rapor [run_id] — Akşam planını ve Agent sabah teslim özetini gör\n"
    "• /durdur [run_id | hepsi] — Çalışan/bekleyen projeyi durdur (hepsi anında keser)\n"
    "• /temizle [hepsi | bitenler | run_id] — Otopilot işlemlerini durdurup bellekten sil\n"
    "• /sessiz [dk | hepsi] · /sesli · /bildirim — Otopilot bildirim profili\n"
    "• /iptal — Açık cURL/fikir girişini temizle\n\n"
    "Diğer komutlar: /ping (wrapper health), /help."
)

#: Rotasyon kuralı → Türkçe açıklama (Telegram `/hesaplar` çıktısı).
_ROTATION_RULES = {
    "round_robin": "sırayla (1→2→1)",
    "weighted": "ağırlıklı",
    "sticky": "sohbet aynı hesapta",
    "pinned": "elle sabitlendi",
    "least_loaded": "yük dengesi",
    "disabled": "kapalı (yük dengesi)",
    "single_lane": "tek hesap",
    "excluded": "uygun yuva yok",
}


#: Rol → kısa etiket.
_ROLE_SHORT = {"max": "gündüz trafiği", "spare": "sıcak yedek", "agent": "Agent projesi"}


def _roles_line(view: dict[str, object]) -> str:
    """`/hesaplar` için rollerin tek satırlık özeti."""
    roles = view.get("roles") or {}
    if not isinstance(roles, dict) or not roles:
        return "tanımsız"
    parts = [
        f"yuva {slot} = {_ROLE_SHORT.get(str(role), role)}"
        for slot, role in sorted(roles.items(), key=lambda kv: str(kv[0]))
    ]
    return " · ".join(parts) + " (hepsi açık)"


def _rotation_line(view: dict[str, object]) -> str:
    """Rotasyonun tek satırlık, anlaşılır özeti (secret içermez)."""
    if not view or not view.get("enabled"):
        return "kapalı — istekler yük dengesiyle bölünür"
    mode = str(view.get("mode") or "round_robin")
    rule = _ROTATION_RULES.get(mode, mode)
    parts = [f"açık · {rule}"]
    strict = view.get("strict_slots") or []
    if isinstance(strict, (list, tuple)) and strict:
        parts.append("yuvalar " + ",".join(str(s) for s in strict))
    excluded = view.get("excluded_slots") or []
    if isinstance(excluded, (list, tuple)) and excluded:
        parts.append("dışlanan " + ",".join(str(s) for s in excluded))
    if view.get("agent_slot"):
        parts.append(f"Agent yuvası {view['agent_slot']} (Max isteği almaz)")
    decision = view.get("last_decision") or {}
    if isinstance(decision, dict) and decision.get("slot"):
        parts.append(
            f"son karar: yuva {decision['slot']} "
            f"({_ROTATION_RULES.get(str(decision.get('rule')), decision.get('rule'))})"
        )
    return " · ".join(parts)


def _first_lines(text: object, count: int, limit: int) -> str:
    """Metnin ilk `count` dolu satırını `limit` karaktere kırparak döndürür."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    picked = [ln.strip() for ln in raw.splitlines() if ln.strip()][:count]
    out = " / ".join(picked)
    return out[:limit] + ("..." if len(out) > limit else "")


_CURL_SESSION_TTL_SECONDS = 1800.0
_MAX_CURL_CHUNKS = 25
_MAX_CURL_BUFFER_CHARS = 250_000

_KNOWN_BOT_COMMANDS: frozenset[str] = frozenset(
    {
        "/start",
        "/help",
        "/depo",
        "/hub",
        "/ping",
        "/web",
        "/oku",
        "/takip",
        "/not",
        "/kisalt",
        "/cevir",
        "/hizli",
        "/derin",
        "/kod",
        "/yeni",
        "/sifirla_sohbet",
        "/kullanim",
        "/kota",
        "/iptal",
        "/cancel",
        "/curl",
        "/agent_curl",
        "/agent_test",
        "/saglayicilar",
        "/bitir",
        "/curl_bitir",
        "/curlbitir",
        "/tamam",
        "/tur",
        "/sure",
        "/baslangic",
        "/gece",
        "/simdi",
        "/hemen",
        "/devam",
        "/resume",
        "/proje",
        "/baslat",
        "/projeler",
        "/durum",
        "/detay",
        "/rapor",
        "/ozet",
        "/durdur",
        "/stop",
        "/temizle",
        "/sil",
        "/sifirla",
        "/menu",
        "/panel",
        "/sessiz",
        "/sesli",
        "/bildirim",
    }
)
_LONG_ARG_COMMANDS: frozenset[str] = frozenset(
    {
        "/agent_curl",
        "/curl",
        "/proje",
        "/baslat",
        "/web",
        "/oku",
        "/takip",
        "/not",
        "/kisalt",
        "/cevir",
        "/hizli",
        "/derin",
        "/kod",
    }
)
_CMD_PREFIX_RE = re.compile(r"^\s*(/[^\s@]+)(?:@\S+)?(?:[ \t]+|\r?\n|$)")

CurlTarget = Literal["agent", "upstream_1", "upstream_2", "unassigned_max"]

_CURL_TARGET_LABELS: dict[str, str] = {
    "agent": "Agent Mode",
    "upstream_1": "Max 1. Hesap (upstream_curl)",
    "upstream_2": "Max 2. Hesap (upstream_curl2)",
    "unassigned_max": "Max Hesabı (yuva seçilmedi)",
}

_STATUS_LABELS: dict[str, str] = {
    "starting": "⏳ Başlatılıyor",
    "scheduled": "🗓️ Planlı Başlangıç Bekliyor",
    "waiting_window": "🌙 Gece Sırasında (22:00–07:00)",
    "running": "🔄 Çalışıyor",
    "completed": "✅ Kabul Edildi",
    "deadline_reached": "⏰ Süre Doldu (Kanıtlı Teslim)",
    "max_turns_reached": "⏹️ Tur Sınırına Ulaştı",
    "stopped": "🛑 Durduruldu",
    "failed": "🔴 Hata / Takıldı",
}


#: Otopilot aşamalarının Telegram'daki okunur etiketleri (`current_phase` değerleri).
_PHASE_LABELS: dict[str, str] = {
    "1_VIZYON_VE_CEKIRDEK": "🧭 Vizyon & Çekirdek",
    "2_YARATICI_DERINLIK": "🎨 Yaratıcı Derinlik",
    "3_DENEYIM_VE_CILA": "✨ Deneyim & Cila",
    "4_DOGRULAMA_VE_SUNUCU": "🧪 Doğrulama & Sunucu",
    "5_KABUL": "🏁 Kabul",
}

#: Bildirim profili → kullanıcıya gösterilen ad.
_NOTIFICATION_LABELS: dict[str, str] = {
    "full": "🔔 Tam (her mesaj)",
    "quiet": "🌙 Sessiz (yalnız önemli olaylar)",
    "off": "🔕 Kapalı (otopilot sessiz)",
}

#: İlerleme çubuğunda kullanılan dolu/boş bloklar.
_BAR_FULL = "▰"
_BAR_EMPTY = "▱"


def _progress_bar(done: float, total: float, width: int = 10) -> str:
    """`done/total` oranını Telegram'da tek satırda okunan çubuğa çevirir."""
    if total <= 0:
        return f"{_BAR_EMPTY * width} —"
    ratio = max(0.0, min(1.0, float(done) / float(total)))
    filled = int(ratio * width + 0.5)
    return f"{_BAR_FULL * filled}{_BAR_EMPTY * (width - filled)} %{ratio * 100:.0f}"


def _human_seconds(seconds: float | int | None) -> str:
    """Saniyeyi "2 sa 14 dk" gibi okunur biçime çevirir."""
    if seconds is None:
        return "-"
    total = int(max(0, float(seconds)))
    if total < 60:
        return f"{total} sn"
    minutes, _sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} dk"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} sa {minutes} dk" if minutes else f"{hours} sa"
    days, hours = divmod(hours, 24)
    return f"{days} gün {hours} sa" if hours else f"{days} gün"


def _phase_label(raw: object) -> str:
    """`1_VIZYON_VE_CEKIRDEK` → "🧭 Vizyon & Çekirdek" (bilinmeyen aynen döner)."""
    key = str(raw or "").strip()
    if not key or key in {"-", "None"}:
        return "-"
    return _PHASE_LABELS.get(key, key.replace("_", " ").title())


def _run_keyboard(run_id: str, status: str) -> dict[str, Any]:
    """Koşu kartının altındaki tek dokunuşluk butonlar (inline keyboard).

    Durdur/Devam/Şimdi butonları **duruma göre** gösterilir: bitmiş bir koşuda
    "Durdur" göstermek yanıltıcı olurdu.
    """
    rid = run_id.strip()
    keyboard: list[list[dict[str, str]]] = [
        [
            {"text": "📊 Durum", "callback_data": f"r:durum:{rid}"},
            {"text": "📑 Rapor", "callback_data": f"r:rapor:{rid}"},
        ]
    ]
    actions: list[dict[str, str]] = []
    if status in {"running", "starting", "scheduled", "waiting_window"}:
        actions.append({"text": "⏸ Durdur", "callback_data": f"r:durdur:{rid}"})
    if status in {"stopped", "failed", "max_turns_reached"}:
        actions.append({"text": "▶️ Devam", "callback_data": f"r:devam:{rid}"})
    if status in {"scheduled", "waiting_window"}:
        actions.append({"text": "⚡ Şimdi", "callback_data": f"r:simdi:{rid}"})
    if actions:
        keyboard.append(actions)
    keyboard.append(
        [
            {"text": "🎛️ Panel", "callback_data": "r:menu:-"},
            {"text": "📋 Liste", "callback_data": "r:projeler:-"},
        ]
    )
    return {"inline_keyboard": keyboard}


def _run_metrics(item: dict[str, Any]) -> dict[str, Any]:
    """Ham koşu verisinden kart için türetilmiş metrikler (yan etkisiz)."""
    turns = [t for t in (item.get("turns") or []) if isinstance(t, dict)]
    last = turns[-1] if turns else {}
    durations = [
        float(t.get("duration_seconds") or 0)
        for t in turns
        if isinstance(t.get("duration_seconds"), (int, float))
    ]
    avg = sum(durations) / len(durations) if durations else 0.0
    tools = sum(int(t.get("tool_count") or 0) for t in turns)
    errors = sum(int(t.get("error_tool_count") or 0) for t in turns)
    return {
        "turn_count": len(turns) if turns else int(item.get("turn_count") or 0),
        "last": last,
        "avg_turn_seconds": avg,
        "total_tools": tools,
        "total_errors": errors,
        "error_rate": (errors / tools * 100) if tools else 0.0,
    }


def _run_card(item: dict[str, Any], *, title: str = "") -> list[str]:
    """Koşunun "premium" kartı: ilerleme, aşama, süre ve son kanıt tek bakışta."""
    rid = str(item.get("run_id") or "-")
    status = str(item.get("status") or "")
    badge = _STATUS_LABELS.get(status, status or "-")
    idea = " ".join(str(item.get("project_idea") or "").split())[:140]
    current = int(item.get("current_turn") or 0)
    max_turns = int(item.get("max_turns") or 0)
    planned = int(item.get("planned_turns") or 0) or max_turns
    metrics = _run_metrics(item)
    done = int(metrics["turn_count"])
    lines = [title or f"🛰️ {badge} · {rid}"]
    if idea:
        lines.append(f"🎯 {idea}")
    lines.append("")
    lines.append(
        f"{_progress_bar(done, planned)} · Tur {current}/~{planned}"
        f" (emniyet zarfı {max_turns})"
    )
    engine = "🧭 yerel motor (Max'sız)" if str(item.get("decision_mode")) == "local" else ""
    lines.append(
        f"🧩 Aşama: {_phase_label(item.get('current_phase'))} · 🚦 {badge}"
        + (f" · {engine}" if engine else "")
    )
    elapsed_bits: list[str] = []
    if done:
        elapsed_bits.append(f"son tur {_human_seconds(metrics['avg_turn_seconds'])}")
    if metrics["total_tools"]:
        elapsed_bits.append(
            f"{metrics['total_tools']} araç · "
            f"{metrics['total_errors']} hata (%{metrics['error_rate']:.0f})"
        )
    if elapsed_bits:
        lines.append("📈 " + " · ".join(elapsed_bits))
    if item.get("active_goal"):
        goal = " ".join(str(item["active_goal"]).split())[:140]
        lines.append(f"🧠 Hedef #{item.get('goal_cycle', 0)}: {goal}")
    note = " ".join(str(item.get("last_note") or "").split())[:160]
    if note and status in {"running", "starting", "scheduled", "waiting_window"}:
        lines.append(f"⚡ Son adım: {note}")
    if metrics["last"]:
        evidence = _first_lines(metrics["last"].get("sandbox_evidence"), 2, 150)
        if evidence:
            lines.append(f"🔬 Son kanıt: {evidence}")
    if item.get("morning_report_pending"):
        lines.append(f"🌅 Sabah raporu hazır: /rapor {rid}")
    if item.get("stop_reason") and status not in {"running", "starting"}:
        reason = " ".join(str(item["stop_reason"]).split())[:170]
        lines.append(f"🧾 Sonuç: {reason}")
    link = str(item.get("agent_url") or item.get("chat_id") or "")
    if link:
        lines.append(f"🔗 Agent: {link}")
    return lines


def _extract_raw_command_body(raw_text: str) -> str:
    """Komut önekini silerken mesajın sağ ucundaki boşluk/yeni satırı birebir korur.

    Telegram uzun bir `/upstream_curl2 curl ...` mesajını tam 4096. karakterdeki
    bir boşluktan böldüğünde sondaki boşluğun `.strip()` ile yutulmaması gerekir.
    """
    match = _CMD_PREFIX_RE.match(raw_text)
    if not match:
        return ""
    return raw_text[match.end() :]


#: Telegram'ın sol altındaki **komut menüsü** (☰ / "/" düğmesi).
#: `configure_polling()` ve `sync_command_menu()` aynı kaynaktan beslenir;
#: biri diğerini ezmez. Bot API komut adlarında yalnız `a-z0-9_` kabul eder.
_MENU_COMMANDS: tuple[tuple[str, str], ...] = (
    ("start", "Yardım ve komut kartını göster"),
    ("depo", "API Deposu canlı durum & tek dokunuş kartı"),
    ("saglayicilar", "Ücretsiz filo sağlık, model ve cooldown durumu"),
    ("web", "Canlı web aramalı güncel durum/haber sorgusu"),
    ("oku", "Web sayfası veya GitHub bağlantısını oku/özetle"),
    ("takip", "Otomatik sabah/akşam web brifingi yönet"),
    ("not", "Kişisel not kasası (ekle/liste/ara/sor/sil)"),
    ("kullanim", "Günlük filo ve /v1/ask kullanım özeti"),
    ("hizli", "Kısa ve doğrudan yanıt modu (fast)"),
    ("derin", "Kapsamlı teknik analiz modu (deep)"),
    ("kod", "Kod yazma ve inceleme modu (code)"),
    ("kisalt", "Metni kısa maddeler halinde özetle"),
    ("cevir", "Metni Türkçe/İngilizce doğal çevir"),
    ("yeni", "Sohbet hafızasını temizle ve yeni konu aç"),
    ("ping", "Wrapper sağlığını kontrol et"),
    ("help", "Tüm komut listesini göster"),
    ("menu", "Otopilot kontrol paneli (kart + butonlar)"),
    ("projeler", "Otopilot projelerini listele"),
    ("durum", "Proje detayı: ilerleme, tur, hedef, kanıt"),
    ("proje", "Yeni otopilot projesi başlat"),
    ("agent_curl", "Agent Mode oturum cURL'ünü yükle"),
    ("agent_test", "Agent oturumunu canlı doğrula"),
    ("curl", "Agent Mode cURL'ünü yapıştır (kısa komut)"),
    ("bitir", "Yapıştırılan cURL parçalarını birleştir ve doğrula"),
    ("tur", "Tur emniyet zarfı: /tur oto veya /tur 24"),
    ("sure", "Çalışma süresi (saat): /sure 24"),
    ("baslangic", "Planlı başlangıç: /baslangic YYYY-AA-GG SS:DD"),
    ("gece", "Yalnız 22:00-07:00 arasında çalıştır"),
    ("simdi", "Bekleyen projeyi şimdi başlat"),
    ("devam", "Yarıda kalan projeyi kaldığı yerden sürdür"),
    ("rapor", "Plan ve teslim raporunu göster"),
    ("durdur", "Projeyi durdur"),
    ("temizle", "Otopilot kayıtlarını temizle"),
    ("sessiz", "Otopilot bildirimlerini sustur"),
    ("sesli", "Otopilot bildirimlerini tam aç"),
    ("bildirim", "Bildirim profilini göster"),
)

#: Bot API sınırı: açıklama en fazla 256 karakter, tek seferde 100 komut.
_MENU_DESCRIPTION_MAX = 256


def _menu_command_payload() -> list[dict[str, str]]:
    """`setMyCommands` gövdesi (bot API'nin istediği `command`/`description`)."""
    payload: list[dict[str, str]] = []
    seen: set[str] = set()
    for name, description in _MENU_COMMANDS:
        if name in seen:
            continue
        seen.add(name)
        payload.append(
            {
                "command": name,
                "description": description[:_MENU_DESCRIPTION_MAX],
            }
        )
    return payload


_TELEGRAM_COMMAND_MENU: tuple[dict[str, str], ...] = tuple(_menu_command_payload())


@dataclass(slots=True)
class _ChatAutopilotSession:
    """Telegram sohbeti başına geçici cURL birleştirme ve proje başlatma durumu."""

    mode: Literal["idle", "collecting_curl", "awaiting_idea"] = "idle"
    curl_target: CurlTarget = "agent"
    curl_chunks: list[str] = field(default_factory=list)
    validated_curl: str = ""
    validated_chat_id: str = ""
    validated_domain: str = ""
    max_turns: int = DEFAULT_AUTOPILOT_MAX_TURNS
    auto_turns: bool = True
    duration_hours: float = 24.0
    scheduled_start_at: str = ""
    respect_night_window: bool = True
    updated_at: float = field(default_factory=time.monotonic)

    def clear_pending(self) -> None:
        self.mode = "idle"
        self.curl_target = "agent"
        self.curl_chunks.clear()
        self.validated_curl = ""
        self.validated_chat_id = ""
        self.validated_domain = ""
        # Bir sonraki proje için güvenli varsayılanlara (otomatik tur + gece penceresi) dön:
        self.max_turns = DEFAULT_AUTOPILOT_MAX_TURNS
        self.auto_turns = True
        self.duration_hours = 24.0
        self.scheduled_start_at = ""
        self.respect_night_window = True
        self.updated_at = time.monotonic()


def parse_allowed_chat_ids(raw: str) -> frozenset[int]:
    """Virgülle ayrılmış Telegram chat ID'lerini doğrular."""
    ids: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        value = part.strip()
        if not value:
            continue
        try:
            ids.add(int(value))
        except ValueError as exc:
            raise ValueError(
                "TELEGRAM_ALLOWED_CHAT_IDS yalnızca virgülle ayrılmış sayılar içermeli."
            ) from exc
    return frozenset(ids)


class TelegramSettings(BaseSettings):
    """Bot ayarları; bütün secret'lar yalnızca ortamdan okunur."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    telegram_bot_token: str = ""
    wrapper_base_url: str = "http://127.0.0.1:8000"
    wrapper_api_key: str = ""
    telegram_allowed_chat_ids: str = ""
    #: Arıza bildirimlerinin gideceği sohbet. Boşsa ilk allowlist kaydı kullanılır.
    telegram_alert_chat_id: str = ""
    telegram_model: str = "fleet"
    telegram_poll_timeout: int = Field(default=30, ge=1, le=50)
    telegram_request_timeout: float = Field(default=180.0, gt=0)
    telegram_max_reply_chars: int = Field(default=12000, ge=1000, le=50000)
    autopilot_state_dir: str = ""

    @field_validator("wrapper_base_url")
    @classmethod
    def normalize_wrapper_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("WRAPPER_BASE_URL http:// veya https:// ile başlamalı.")
        return value

    @field_validator("telegram_allowed_chat_ids")
    @classmethod
    def validate_chat_ids(cls, value: str) -> str:
        parse_allowed_chat_ids(value)
        return value

    @property
    def allowed_chat_ids(self) -> frozenset[int]:
        return parse_allowed_chat_ids(self.telegram_allowed_chat_ids)

    @property
    def alert_chat_id(self) -> int | None:
        """Arıza bildirimlerinin hedefi; yoksa ``None`` (bildirim kapalı).

        Ayrı bir değişken zorunlu değildir: botu zaten kullandığınız sohbet
        (allowlist'in ilk kaydı) varsayılan hedeftir. Böylece ek ayar
        yapılmadan da anlamlı uyarı alınır.
        """
        raw = self.telegram_alert_chat_id.replace(";", ",").split(",")[0].strip()
        if raw:
            try:
                return int(raw)
            except ValueError:
                logger.warning("telegram_alert_chat_id_invalid")
                return None
        allowed = sorted(self.allowed_chat_ids)
        return allowed[0] if allowed else None

    def missing_secrets(self) -> list[str]:
        missing = []
        if not self.telegram_bot_token.strip():
            missing.append("TELEGRAM_BOT_TOKEN")
        if not self.wrapper_api_key.strip():
            missing.append("WRAPPER_API_KEY")
        return missing


def split_telegram_text(text: str, limit: int = 3500, max_chars: int = 12000) -> list[str]:
    """Telegram'ın 4096 karakter sınırının altında, gerektiğinde kısaltılmış parçalar."""
    text = text.strip() or "(wrapper boş yanıt döndürdü)"
    if len(text) > max_chars:
        text = text[: max_chars - 24].rstrip() + "\n\n… yanıt kısaltıldı."
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks or ["(wrapper boş yanıt döndürdü)"]


def wrapper_error_code(response: httpx.Response) -> str:
    """Yalnız yapısal OpenAI hata kodunu al; ham cevabı kullanıcıya taşıma."""
    try:
        payload = response.json()
    except (ValueError, json.JSONDecodeError):
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return ""
    code = error.get("code") or error.get("type")
    return str(code)[:100] if code else ""


def _autopilot_error_message(response: httpx.Response) -> str:
    """Yalnız `/v1/autopilot/*` uçlarının yapısal, secret içermeyen hata mesajını okur."""
    if response.status_code in {400, 404, 422}:
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            msg = str(payload["error"].get("message") or "").strip()
            if msg:
                return msg[:320]
    code = wrapper_error_code(response)
    return format_failure(response.status_code, code or None)


#: Polling/configure yeniden denemelerinde üstel geri çekilme parametreleri.
#: Eskiden döngü **sabit 5 sn** bekliyordu: token iptal edildiğinde sonsuza dek
#: 5 sn'de bir Telegram'ı dövüyor, geçici bir ağ kesintisinde ise dakikalarca
#: aynı hızda deneyip geri yığılma (thundering herd) yaratıyordu. Artık bekleme
#: `base * 2^deneme` tavanına kadar büyür, üst sınırı aşmaz ve tam jitter ile
#: rassallaştırılır (birden çok kopya aynı anda dönmesin).
_POLL_BASE_DELAY = 2.0
_POLL_MAX_DELAY = 120.0
#: Full jitter 0'a çok yakın değer üretebilir; kalıcı bir hatada sıkı döngüye
#: dönüşmemesi için bekleme bu tabanın altına inmez.
_POLL_MIN_DELAY = 1.0
#: Telegram'ın kendi `retry_after` değeri bağlayıcıdır ama sınırsız değildir.
_POLL_RETRY_AFTER_MAX = 300.0


class TelegramPollRejected(RuntimeError):
    """`getUpdates` HTTP düzeyinde reddedildi; durum kodu ve Retry-After taşır.

    Düz `RuntimeError` yerine tipli hata kullanılmasının sebebi yeniden deneme
    politikasının *kalıcı* ile *geçici* hatayı ayırt etmesi gerekmesidir: 401/403
    (token iptali) ve 404 (bot silinmiş) kendiliğinden düzelmez ve operatörün
    görmesi gereken bir `error` logudur; 429/5xx ise sessizce beklenip yeniden
    denenir.
    """

    def __init__(self, status_code: int, retry_after: float | None = None) -> None:
        super().__init__(f"Telegram getUpdates rejected with HTTP {status_code}")
        self.status_code = int(status_code)
        self.retry_after = retry_after

    @property
    def permanent(self) -> bool:
        """Yeniden denemenin tek başına düzeltemeyeceği bir red mi?"""
        return self.status_code in {401, 403, 404}


class TelegramBot:
    """Küçük, sıralı long-polling istemcisi; aynı anda tek wrapper isteği yeterli."""

    def __init__(
        self,
        settings: TelegramSettings,
        telegram: httpx.AsyncClient,
        wrapper: httpx.AsyncClient,
        *,
        briefings: BriefingStore | None = None,
        notes: NoteStore | None = None,
    ) -> None:
        self.settings = settings
        self.telegram = telegram
        self.wrapper = wrapper
        self._sessions: dict[int, _ChatAutopilotSession] = {}
        self._history: dict[int, list[dict[str, str]]] = {}
        state_dir = (
            self.settings.autopilot_state_dir.strip()
            or os.environ.get("AUTOPILOT_STATE_DIR", "").strip()
        )
        if briefings is not None:
            self.briefings = briefings
        else:
            brief_file = (Path(state_dir) / "briefings.json") if state_dir else None
            self.briefings = BriefingStore(state_file=brief_file)
        if notes is not None:
            self.notes = notes
        else:
            notes_file = (Path(state_dir) / "notes.json") if state_dir else None
            self.notes = NoteStore(state_file=notes_file)

    def _session(self, chat_id: int) -> _ChatAutopilotSession:
        sess = self._sessions.get(chat_id)
        now = time.monotonic()
        if sess is None:
            sess = _ChatAutopilotSession(updated_at=now)
            self._sessions[chat_id] = sess
            return sess
        if (
            sess.mode != "idle"
            and (now - sess.updated_at) > _CURL_SESSION_TTL_SECONDS
        ):
            sess.clear_pending()
        return sess

    @property
    def telegram_api_url(self) -> str:
        # Token Telegram Bot API'nin zorunlu path parçasıdır; hiçbir log/event'e
        # bu URL veya token yazılmaz.
        return f"https://api.telegram.org/bot{self.settings.telegram_bot_token.strip()}"

    async def sync_command_menu(self) -> bool:
        """Komut menüsünü Telegram'a kaydeder (yan menüdeki `/` listesi).

        Başarısız olursa bot çalışmayı **sürdürür**: menü yalnız kolaylıktır,
        komutlar elle yazıldığında da çalışır. Token hiçbir log'a yazılmaz.
        """
        try:
            response = await self.telegram.post(
                f"{self.telegram_api_url}/setMyCommands",
                json={"commands": _menu_command_payload()},
            )
        except Exception as exc:  # ağ hatası menüyü engeller ama botu durdurmaz
            logger.warning(
                "telegram_menu_sync_failed", error_type=type(exc).__name__
            )
            return False
        if response.status_code >= 400:
            logger.warning(
                "telegram_menu_sync_failed", status_code=response.status_code
            )
            return False
        logger.info("telegram_menu_synced", command_count=len(_MENU_COMMANDS))
        return True

    async def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        disable_preview: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        """Metni (gerekirse parçalayarak) gönderir; son parça buton taşıyabilir."""
        chunks = split_telegram_text(
            text, max_chars=self.settings.telegram_max_reply_chars
        )
        for index, chunk in enumerate(chunks):
            body: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
            if disable_preview:
                body["disable_web_page_preview"] = True
            # Butonlar yalnız son parçaya eklenir: aksi halde aynı buton seti
            # uzun metnin her parçasında tekrarlanırdı.
            if reply_markup is not None and index == len(chunks) - 1:
                body["reply_markup"] = reply_markup
            response = await self.telegram.post(
                f"{self.telegram_api_url}/sendMessage",
                json=body,
            )
            if response.status_code >= 400:
                logger.warning(
                    "telegram_send_failed",
                    status_code=response.status_code,
                )

    async def _download_text_document(self, document: dict[str, Any]) -> str | None:
        """Telegram'ın uzun yapıştırmaları `.txt` dosyasına çevirdiği durumları okur."""
        file_id = document.get("file_id")
        file_size = int(document.get("file_size") or 0)
        file_name = str(document.get("file_name") or "").lower()
        mime_type = str(document.get("mime_type") or "").lower()
        if not isinstance(file_id, str) or not file_id.strip():
            return None
        if file_size > _MAX_CURL_BUFFER_CHARS:
            return None
        if (
            file_name
            and not file_name.endswith(
                (".txt", ".md", ".log", ".csv", ".json", ".curl", ".sh", ".cmd", ".bat")
            )
            and not mime_type.startswith("text/")
        ):
            return None
        try:
            meta_resp = await self.telegram.get(
                f"{self.telegram_api_url}/getFile",
                params={"file_id": file_id.strip()},
            )
            if meta_resp.status_code != 200:
                return None
            result = meta_resp.json().get("result") or {}
            file_path = str(result.get("file_path") or "").strip()
            if not file_path:
                return None
            token = self.settings.telegram_bot_token.strip()
            file_resp = await self.telegram.get(
                f"https://api.telegram.org/file/bot{token}/{file_path}"
            )
            if file_resp.status_code != 200:
                return None
            return file_resp.content[:_MAX_CURL_BUFFER_CHARS].decode(
                "utf-8-sig", errors="replace"
            )
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "telegram_document_fetch_failed", error_type=type(exc).__name__
            )
            return None

    async def _download_audio_file(
        self, audio: dict[str, Any]
    ) -> tuple[bytes, str, str] | None:
        """Telegram sesli notunu (`voice`/`audio`) indirir."""
        file_id = audio.get("file_id")
        file_size = int(audio.get("file_size") or 0)
        if not isinstance(file_id, str) or not file_id.strip():
            return None
        if file_size > 20 * 1024 * 1024:
            return None
        file_name = str(audio.get("file_name") or "").strip() or "voice.ogg"
        mime_type = str(audio.get("mime_type") or "").strip() or "audio/ogg"
        try:
            meta_resp = await self.telegram.get(
                f"{self.telegram_api_url}/getFile",
                params={"file_id": file_id.strip()},
            )
            if meta_resp.status_code != 200:
                return None
            result = meta_resp.json().get("result") or {}
            file_path = str(result.get("file_path") or "").strip()
            if not file_path:
                return None
            token = self.settings.telegram_bot_token.strip()
            file_resp = await self.telegram.get(
                f"https://api.telegram.org/file/bot{token}/{file_path}"
            )
            if file_resp.status_code != 200:
                return None
            return file_resp.content, file_name, mime_type
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("telegram_audio_fetch_failed", error_type=type(exc).__name__)
            return None

    async def _handle_voice_message(
        self, chat_id: int, audio: dict[str, Any], caption: str
    ) -> None:
        """Sesli notu Groq Whisper ile metne döker ve isteğe/özete çevirir."""
        downloaded = await self._download_audio_file(audio)
        if downloaded is None:
            await self.send_text(
                chat_id,
                "Ses dosyası indirilemedi veya 20 MB sınırını aşıyor.",
            )
            return
        audio_bytes, filename, mime_type = downloaded
        try:
            resp = await self.wrapper.post(
                "/v1/audio/transcriptions",
                data={"model": "whisper-large-v3-turbo"},
                files={"file": (filename, audio_bytes, mime_type)},
            )
        except httpx.HTTPError as exc:
            logger.warning("telegram_audio_wrapper_failed", error_type=type(exc).__name__)
            await self.send_text(
                chat_id, "Ses çözümleme servisine ulaşılamadı."
            )
            return
        if resp.status_code != 200:
            code = wrapper_error_code(resp)
            await self.send_text(chat_id, format_failure(resp.status_code, code or None))
            return
        try:
            transcript = str(resp.json().get("text") or "").strip()
        except (ValueError, AttributeError):
            await self.send_text(chat_id, "Ses çözümleme yanıtı okunamadı.")
            return
        if not transcript:
            await self.send_text(chat_id, "Ses kaydında çözümlenecek konuşma bulunamadı.")
            return

        if caption:
            prompt = f"{caption}\n\n[Sesli Not Metni]\n{transcript}"
            await self.ask_wrapper(chat_id, prompt)
            return

        summary_prompt = (
            "Aşağıdaki sesli not metnini kısaca özetle ve varsa somut "
            "yapılacak maddeleri çıkar:\n\n"
            f"{transcript}"
        )
        await self.send_text(chat_id, f"🎙️ Çözümlenen metin:\n{transcript}")
        await self.ask_wrapper(
            chat_id,
            summary_prompt,
            model="fast",
            system=_PROMPT_MODES["/hizli"],
        )

    async def _download_photo_as_data_url(
        self, photos: list[Any]
    ) -> str | None:
        """Telegram fotoğraf listesindeki en net görseli `data:` URL olarak indirir."""
        candidates = [
            p
            for p in photos
            if isinstance(p, dict) and isinstance(p.get("file_id"), str)
        ]
        if not candidates:
            return None
        best = max(candidates, key=lambda p: int(p.get("file_size") or 0))
        file_id = str(best.get("file_id") or "").strip()
        file_size = int(best.get("file_size") or 0)
        if not file_id or file_size > 10 * 1024 * 1024:
            return None
        try:
            meta_resp = await self.telegram.get(
                f"{self.telegram_api_url}/getFile",
                params={"file_id": file_id},
            )
            if meta_resp.status_code != 200:
                return None
            result = meta_resp.json().get("result") or {}
            file_path = str(result.get("file_path") or "").strip()
            if not file_path:
                return None
            token = self.settings.telegram_bot_token.strip()
            file_resp = await self.telegram.get(
                f"https://api.telegram.org/file/bot{token}/{file_path}"
            )
            if file_resp.status_code != 200 or not file_resp.content:
                return None
            lower = file_path.lower()
            mime = "image/png" if lower.endswith(".png") else "image/jpeg"
            if lower.endswith(".webp"):
                mime = "image/webp"
            b64 = base64.b64encode(file_resp.content[: 10 * 1024 * 1024]).decode("ascii")
            return f"data:{mime};base64,{b64}"
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("telegram_photo_fetch_failed", error_type=type(exc).__name__)
            return None

    async def _handle_photo_message(
        self, chat_id: int, photos: list[Any], caption: str
    ) -> None:
        """Fotoğraf/ekran görüntüsünü multimodal (`model="vision"`) yuvalara gönderir."""
        data_url = await self._download_photo_as_data_url(photos)
        if data_url is None:
            await self.send_text(
                chat_id,
                "Fotoğraf indirilemedi veya 10 MB sınırını aşıyor.",
            )
            return
        question = caption or (
            "Bu görseli incele: varsa metin, hata mesajı, sayısal veri veya grafiği "
            "net Türkçe maddeler halinde açıkla ve özetle."
        )
        content_parts: list[dict[str, Any]] = [
            {"type": "text", "text": question},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
        await self.ask_wrapper(
            chat_id,
            question,
            model="vision",
            user_content=content_parts,
        )

    # --------------------------------------------------- buton (callback) akışı
    async def _answer_callback(
        self, callback_query_id: str, text: str = "", *, alert: bool = False
    ) -> None:
        """Telegram butonuna "işlendi" yanıtı verir (buton dönmesi takılmasın)."""
        body: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            body["text"] = text[:180]
        if alert:
            body["show_alert"] = True
        with contextlib.suppress(httpx.HTTPError):
            await self.telegram.post(
                f"{self.telegram_api_url}/answerCallbackQuery", json=body
            )

    def _chat_allowed(self, chat_id: int) -> bool:
        allowed = self.settings.allowed_chat_ids
        return bool(allowed) and chat_id in allowed

    async def handle_callback_query(self, callback_query: dict[str, Any]) -> None:
        """Inline butonlar: tek dokunuşla durum/durdur/devam/rapor/panel.

        Buton verisi ``r:<eylem>:<run_id>`` biçimindedir. Yetki kontrolü mesaj
        yolundakiyle aynıdır: allowlist dışındaki sohbet butonu da kullanamaz.
        """
        callback_id = str(callback_query.get("id") or "")
        message = callback_query.get("message")
        chat = message.get("chat") if isinstance(message, dict) else None
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if not isinstance(chat_id, int):
            await self._answer_callback(callback_id)
            return
        if not self._chat_allowed(chat_id):
            logger.warning("telegram_callback_ignored", reason="chat_not_allowed")
            await self._answer_callback(callback_id, "Bu sohbet yetkili değil.", alert=True)
            return

        raw = str(callback_query.get("data") or "").strip()
        parts = raw.split(":", 2)
        if len(parts) != 3 or parts[0] != "r":
            await self._answer_callback(callback_id)
            return
        action = parts[1].strip().lower()
        run_id = parts[2].strip()
        sess = self._session(chat_id)
        answered = False

        async def _ack(text: str = "") -> None:
            nonlocal answered
            if not answered:
                answered = True
                await self._answer_callback(callback_id, text)

        try:
            if action == "durum" and run_id:
                await _ack("Durum güncelleniyor…")
                await self._show_project_detail(chat_id, run_id)
            elif action == "rapor" and run_id:
                await _ack("Rapor hazırlanıyor…")
                await self._show_project_report(chat_id, run_id)
            elif action == "durdur" and run_id:
                await _ack("Durdurma istendi…")
                await self._stop_project(chat_id, run_id)
            elif action == "devam" and run_id:
                await _ack("Devam için taze Agent cURL gerekir.")
                await self.send_text(
                    chat_id,
                    f"▶️ Bu koşuyu sürdürmek için taze Agent cURL'ü /devam {run_id} "
                    "ile birlikte gönderin:\n"
                    f"/devam {run_id} yazıp altına cURL'ü yapıştırın "
                    "(veya önce /curl ile yükleyip sonra /devam yazın).",
                )
            elif action == "simdi" and run_id:
                await _ack("Sıra atlanıyor…")
                await self._handle_start_now(chat_id, sess, run_id)
            elif action == "menu":
                await _ack("Panel açılıyor…")
                await self._show_control_panel(chat_id)
            elif action == "projeler":
                await _ack()
                await self._list_projects(chat_id)
            elif action == "depo":
                await _ack("Komuta kartı güncelleniyor…")
                await self._show_hub_card(chat_id)
            elif action == "saglayicilar":
                await _ack("Filo durumu çekiliyor…")
                await self._show_provider_status(chat_id)
            elif action == "kullanim":
                await _ack("Kullanım özeti hazırlanıyor…")
                await self._show_usage_summary(chat_id)
            elif action == "takip":
                await _ack()
                await self._handle_briefing_command(chat_id, "liste")
            elif action == "takip_simdi":
                await _ack("Web brifingi hazırlanıyor…")
                await self._handle_briefing_command(chat_id, "simdi")
            elif action == "not":
                await _ack()
                await self._handle_notes_command(chat_id, "liste")
            elif action == "yeni":
                self._history.pop(chat_id, None)
                await _ack("Sohbet hafızası temizlendi.")
                await self.send_text(
                    chat_id,
                    "🧹 Sohbet hafızası sıfırlandı. Yeni bir konuyla devam edebilirsiniz.",
                    reply_markup=self._hub_quick_keyboard(),
                )
            elif action in {"sessiz", "sesli"}:
                await _ack()
                await self._handle_notification_mode(
                    chat_id, "hepsi" if action == "sessiz" else "ac"
                )
            else:
                await _ack("Bilinmeyen buton.")
        finally:
            await _ack()

    # ------------------------------------------------------ bildirim profili
    async def _handle_notification_mode(self, chat_id: int, arg: str) -> None:
        """`/sessiz`, `/sesli`, `/bildirim`: otopilot Telegram bildirim profili.

        * ``/sessiz [dk]`` — yalnız ilerleme satırları susar (varsayılan 120 dk).
        * ``/sessiz hepsi [dk]`` — otopilotla ilgili her mesaj susar.
        * ``/sesli`` — tam bildirime dön.
        * ``/bildirim`` — şu anki profili göster.
        """
        tokens = [t.strip().lower() for t in arg.split() if t.strip()]
        command = tokens[0] if tokens else ""

        if command in {"durum", "status", "bilgi", ""} and arg.strip().lower() in {
            "",
            "durum",
            "status",
            "bilgi",
        }:
            await self._show_notification_mode(chat_id)
            return

        mode = "quiet"
        if command in {"hepsi", "tum", "tümü", "off", "kapali", "kapalı"}:
            mode = "off"
            tokens = tokens[1:]
        elif command in {"ac", "aç", "full", "tam", "sesli"}:
            mode = "full"
            tokens = tokens[1:]

        minutes: float | None = None
        for token in tokens:
            try:
                minutes = float(token)
                break
            except ValueError:
                continue
        if mode != "full" and minutes is None:
            minutes = 120.0

        try:
            response = await self.wrapper.post(
                "/v1/autopilot/notifications",
                json={"mode": mode, "minutes": minutes},
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "telegram_notification_mode_failed", error_type=type(exc).__name__
            )
            await self.send_text(chat_id, "Bildirim profili değiştirilemedi (wrapper).")
            return
        if response.status_code != 200:
            await self.send_text(chat_id, _autopilot_error_message(response))
            return
        data = response.json()
        await self.send_text(
            chat_id,
            self._notification_summary(data),
            reply_markup={"inline_keyboard": [[
                {"text": "🔔 Tam", "callback_data": "r:sesli:-"},
                {"text": "🌙 Sessiz", "callback_data": "r:sessiz:-"},
            ]]},
        )

    @staticmethod
    def _notification_summary(data: dict[str, Any]) -> str:
        mode = str(data.get("mode") or "full")
        label = _NOTIFICATION_LABELS.get(mode, mode)
        expires = data.get("expires_in_seconds")
        tail = (
            f"\n⏳ {_human_seconds(float(expires))} sonra otomatik tam bildirime döner."
            if isinstance(expires, (int, float)) and expires
            else ""
        )
        return (
            f"📣 Otopilot bildirim profili: {label}{tail}\n"
            "• Tam: her ilerleme satırı gelir\n"
            "• Sessiz: yalnız plan/kabul/duraklatma/hata ve teslim raporu gelir\n"
            "• Kapalı: otopilot hiç yazmaz (koşu etkilenmez)\n"
            "Komutlar: /sessiz 60 · /sessiz hepsi · /sesli · /bildirim"
        )

    async def _show_notification_mode(self, chat_id: int) -> None:
        try:
            response = await self.wrapper.get("/v1/autopilot/notifications")
        except httpx.HTTPError as exc:
            logger.warning(
                "telegram_notification_status_failed", error_type=type(exc).__name__
            )
            await self.send_text(chat_id, "Bildirim durumu okunamadı (wrapper).")
            return
        if response.status_code != 200:
            await self.send_text(chat_id, _autopilot_error_message(response))
            return
        data = response.json()
        if not data.get("available", True):
            await self.send_text(
                chat_id,
                "ℹ️ Bu kurulumda Telegram bildirimleri kapalı "
                "(TELEGRAM_ALERTS_ENABLED / token / chat ID).",
            )
            return
        await self.send_text(chat_id, self._notification_summary(data))

    # ---------------------------------------------------- kontrol paneli
    async def _show_control_panel(self, chat_id: int) -> None:
        """`/menu`: tek ekranda premium kontrol paneli (kart + butonlar)."""
        try:
            response = await self.wrapper.get("/v1/autopilot/runs")
        except httpx.HTTPError as exc:
            logger.warning("telegram_panel_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Kontrol paneli şu an açılamadı.")
            return
        if response.status_code != 200:
            await self.send_text(chat_id, _autopilot_error_message(response))
            return
        data = response.json()
        runs = [r for r in (data.get("runs") or []) if isinstance(r, dict)]
        active_count = int(data.get("active_count") or 0)
        if not runs:
            await self.send_text(
                chat_id,
                "🎛️ Otopilot kontrol paneli\n\n"
                "Henüz proje yok. Başlatmak için:\n"
                "1) /curl yazıp Agent cURL'ünü yapıştırın, /bitir ile doğrulayın\n"
                "2) /proje <fikir> ile başlatın\n"
                "3) İzleme: /projeler · /durum · /rapor",
            )
            return

        await self.send_text(
            chat_id,
            "🎛️ OTOPİLOT KONTROL PANELİ\n"
            f"Çalışan: {active_count} · Kayıtlı: {len(runs)}\n"
            "Karttaki butonlarla tek dokunuşta yönetin.",
            reply_markup={"inline_keyboard": [[
                {"text": "📋 Tüm liste", "callback_data": "r:projeler:-"},
                {"text": "🔔 / 🌙", "callback_data": "r:sessiz:-"},
                {"text": "🏠 Depo", "callback_data": "r:depo:-"},
            ]]},
        )
        live = [
            r
            for r in runs
            if str(r.get("status")) in {"running", "starting", "waiting_window", "scheduled"}
        ]
        for item in (live or runs)[:3]:
            rid = str(item.get("run_id") or "")
            await self.send_text(
                chat_id,
                "\n".join(_run_card(item)),
                disable_preview=True,
                reply_markup=_run_keyboard(rid, str(item.get("status") or "")),
            )

    async def handle_message(self, message: dict[str, Any]) -> None:
        chat = message.get("chat")
        if not isinstance(chat, dict):
            return
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            return

        raw_text = message.get("text")
        document = message.get("document")
        voice = message.get("voice") or message.get("audio")
        photo = message.get("photo")
        if (
            not isinstance(raw_text, str)
            and not isinstance(document, dict)
            and not isinstance(voice, dict)
            and not isinstance(photo, list)
        ):
            return

        allowed = self.settings.allowed_chat_ids
        if not allowed:
            # İlk açılışta kim olduğunu öğrenmek güvenli; wrapper kotası kapalı.
            if isinstance(raw_text, str) and raw_text.strip():
                await self.send_text(
                    chat_id,
                    "Kurulum gerekli: bu sohbetin chat ID'si "
                    f"{chat_id}. Bunu TELEGRAM_ALLOWED_CHAT_IDS değişkenine ekleyip "
                    "botu yeniden başlatın. Allowlist boşken wrapper'a istek gönderilmez.",
                )
            return
        if chat_id not in allowed:
            logger.warning("telegram_message_ignored", reason="chat_not_allowed")
            return

        if not isinstance(raw_text, str) and isinstance(voice, dict):
            caption = str(message.get("caption") or "").strip()
            await self._handle_voice_message(chat_id, voice, caption)
            return

        if not isinstance(raw_text, str) and isinstance(photo, list):
            caption = str(message.get("caption") or "").strip()
            await self._handle_photo_message(chat_id, photo, caption)
            return

        if not isinstance(raw_text, str) and isinstance(document, dict):
            doc_text = await self._download_text_document(document)
            if not doc_text or not doc_text.strip():
                return
            caption = str(message.get("caption") or "").strip()
            raw_text = f"{caption}\n{doc_text}" if caption else doc_text

        assert isinstance(raw_text, str)
        text = raw_text.strip()
        if not text:
            return

        parts = text.split(maxsplit=1)
        command = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        raw_arg = _extract_raw_command_body(raw_text)
        sess = self._session(chat_id)

        is_real_command = (command in _KNOWN_BOT_COMMANDS) and (
            command in _LONG_ARG_COMMANDS or len(text) <= 160
        )
        if (
            is_real_command
            and sess.mode == "collecting_curl"
            and command not in {"/upstream_curl", "/upstream_curl2", "/agent_curl", "/curl"}
            and any(ch in text for ch in ("'", '"', "{", "}", ";", "="))
        ):
            # Bölünmüş son cURL parçasının tesadüfen `/...` ile başlaması durumu
            is_real_command = False

        if is_real_command:
            if command in {"/start", "/help"}:
                # Menü kaydı düşmüşse (bot yeniden deploy edildi vb.) burada tazelenir;
                # başarısızlık yardım yanıtını engellemez.
                await self.sync_command_menu()
                await self.send_text(
                    chat_id,
                    _HELP,
                    reply_markup=self._hub_quick_keyboard(),
                )
                return
            if command in {"/depo", "/hub"}:
                await self._show_hub_card(chat_id)
                return
            if command == "/ping":
                await self.ping(chat_id)
                return
            if command in {"/iptal", "/cancel"}:
                sess.clear_pending()
                await self.send_text(
                    chat_id,
                    "🧹 Bekleyen cURL/proje girişi temizlendi. Normal sohbet modundasınız.",
                )
                return
            if command == "/saglayicilar":
                await self._show_provider_status(chat_id)
                return
            if command in {"/kullanim", "/kota"}:
                await self._show_usage_summary(chat_id)
                return
            if command == "/web":
                if not arg:
                    await self.send_text(
                        chat_id,
                        "Kullanım: /web <güncel durum veya haber sorusu>\n"
                        "Örnek: /web Şu an Bitcoin ve altın piyasasında durum nasıl?",
                    )
                    return
                await self.ask_wrapper(chat_id, arg, model="web")
                return
            if command == "/takip":
                await self._handle_briefing_command(chat_id, arg)
                return
            if command == "/oku":
                await self._handle_read_url_command(chat_id, arg)
                return
            if command == "/not":
                await self._handle_notes_command(chat_id, arg)
                return
            if command in {"/yeni", "/sifirla_sohbet"}:
                self._history.pop(chat_id, None)
                await self.send_text(
                    chat_id,
                    "🧹 Sohbet hafızası sıfırlandı. Yeni bir konuyla devam edebilirsiniz.",
                )
                return
            if command in _PROMPT_MODES:
                if not arg:
                    await self.send_text(
                        chat_id,
                        f"Kullanım: {command} <metin veya soru> "
                        "(ya da .txt/.log dosyasının açıklamasına yazın).",
                    )
                    return
                await self.ask_wrapper(
                    chat_id,
                    arg,
                    model=_PROMPT_MODE_MODELS.get(command),
                    system=_PROMPT_MODES[command],
                )
                return
            if command == "/upstream_curl":
                await self._handle_upstream_curl_command(
                    chat_id, sess, arg=arg, raw_arg=raw_arg, slot=1
                )
                return
            if command == "/upstream_curl2":
                await self._handle_upstream_curl_command(
                    chat_id, sess, arg=arg, raw_arg=raw_arg, slot=2
                )
                return
            if command in {"/agent_curl", "/curl"}:
                await self._handle_curl_command(chat_id, sess, arg=arg, raw_arg=raw_arg)
                return
            if command == "/agent_test":
                await self._handle_agent_test(chat_id, sess, arg)
                return
            if command in {"/bitir", "/curl_bitir", "/curlbitir", "/tamam"}:
                await self._finish_curl_collection(chat_id, sess)
                return
            if command == "/tur":
                await self._handle_turn_limit(chat_id, sess, arg)
                return
            if command == "/sure":
                await self._handle_duration(chat_id, sess, arg)
                return
            if command == "/baslangic":
                await self._handle_scheduled_start(chat_id, sess, arg)
                return
            if command == "/gece":
                await self._handle_night_mode(chat_id, sess, arg)
                return
            if command == "/rotasyon":
                await self._handle_rotation(chat_id, arg)
                return
            if command == "/rol":
                await self._handle_slot_role(chat_id, arg)
                return
            if command in {"/simdi", "/hemen"}:
                await self._handle_start_now(chat_id, sess, arg)
                return
            if command in {"/devam", "/resume"}:
                await self._handle_resume_command(chat_id, sess, arg)
                return
            if command in {"/proje", "/baslat"}:
                if not arg:
                    await self.send_text(
                        chat_id,
                        "Kullanım: /proje <yaptırmak istediğiniz proje fikri>",
                    )
                    return
                await self._start_autopilot_with_idea(chat_id, sess, arg)
                return
            if command in {"/menu", "/panel"}:
                await self._show_control_panel(chat_id)
                return
            if command in {"/sessiz", "/sesli", "/bildirim"}:
                if command == "/sesli":
                    await self._handle_notification_mode(chat_id, "ac")
                elif command == "/bildirim":
                    await self._show_notification_mode(chat_id)
                else:
                    await self._handle_notification_mode(chat_id, arg)
                return
            if command == "/projeler":
                await self._list_projects(chat_id)
                return
            if command in {"/durum", "/detay"}:
                if arg:
                    await self._show_project_detail(chat_id, arg.split()[0])
                else:
                    await self._list_projects(chat_id)
                return
            if command in {"/rapor", "/ozet"}:
                await self._show_project_report(chat_id, arg.split()[0] if arg else "")
                return
            if command in {"/durdur", "/stop"}:
                await self._stop_project(chat_id, arg)
                return
            if command in {"/temizle", "/sil", "/sifirla"}:
                await self._clear_projects(chat_id, sess, arg)
                return

        # cURL toplama modundayken Telegram'ın 4096. karakterde böldüğü bir parça
        # `/` ile başlasa bile (ör. `/537.36`, `/9kQ+...`, `/*`) komut değil parçadır!
        if sess.mode == "collecting_curl":
            await self._append_curl_chunk(chat_id, sess, raw_text)
            return

        if text.startswith("/"):
            await self.send_text(chat_id, "Bilinmeyen komut. /help yazın.")
            return

        if looks_like_agent_curl_start(raw_text):
            # Kullanıcı komut yazmayı unutup doğrudan cURL yapıştırdıysa çerezleri
            # asla max sohbetine gönderme; otomatik toplama moduna al.
            detected_kind = detect_pasted_curl_kind(raw_text)
            sess.clear_pending()
            sess.mode = "collecting_curl"
            sess.curl_target = (
                "unassigned_max" if detected_kind == "max" else "agent"
            )
            await self._append_curl_chunk(chat_id, sess, raw_text, auto_detected=True)
            return
        if sess.mode == "awaiting_idea":
            await self._start_autopilot_with_idea(chat_id, sess, text)
            return

        await self.ask_wrapper(chat_id, text, use_history=True)

    # ------------------------------------------------- Canlı Max Yuva & Agent cURL akışı
    async def _handle_upstream_curl_command(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
        *,
        arg: str,
        raw_arg: str,
        slot: Literal[1, 2],
    ) -> None:
        lowered = arg.lower()
        target: CurlTarget = "upstream_1" if slot == 1 else "upstream_2"
        cmd_name = "/upstream_curl" if slot == 1 else "/upstream_curl2"

        if slot == 2 and lowered in {"kapat", "sil", "durdur", "close", "off"}:
            if sess.mode == "collecting_curl" and sess.curl_target == "upstream_2":
                sess.clear_pending()
            await self._close_upstream_slot_2(chat_id)
            return

        if slot == 1 and lowered in {"kapat", "sil", "close", "off"}:
            await self.send_text(
                chat_id,
                "⚠️ 1. ana Max hesabı (/upstream_curl) kapatılamaz; yalnızca yeni cURL "
                "ile güncellenebilir. 2. hesabı kapatmak için: /upstream_curl2 kapat",
            )
            return

        if lowered in {"durum", "status", "bilgi"}:
            await self._show_accounts_status(chat_id)
            return

        if lowered in {"bitir", "bitti", "tamam", "son", "done"}:
            if sess.curl_chunks and sess.curl_target in {"unassigned_max", target}:
                sess.curl_target = target
            await self._finish_curl_collection(chat_id, sess)
            return

        if lowered in {"iptal", "temizle", "cancel"}:
            sess.clear_pending()
            await self.send_text(chat_id, "🧹 cURL toplama iptal edildi.")
            return

        sess.clear_pending()
        sess.mode = "collecting_curl"
        sess.curl_target = target
        sess.updated_at = time.monotonic()

        if raw_arg.strip():
            await self._append_curl_chunk(chat_id, sess, raw_arg)
            return

        extra_hint = (
            "\n(2. hesabı tamamen kapatmak isterseniz: /upstream_curl2 kapat)"
            if slot == 2
            else ""
        )
        await self.send_text(
            chat_id,
            f"📥 Max {slot}. Hesap ({cmd_name}) cURL toplama modu açıldı.\n"
            "Şimdi tarayıcıdan kopyaladığınız 'create-evaluation' cURL'ünü bölmeden "
            "doğrudan yapıştırın — Telegram mesajı 3-4 parçaya bölse de tamamını "
            "kayıpsız birleştireceğim.\n"
            f"Yapıştırma bitince /bitir yazın. İptal: /iptal{extra_hint}",
        )

    async def _close_upstream_slot_2(self, chat_id: int) -> None:
        try:
            response = await self.wrapper.post("/v1/autopilot/upstream-slots/2/close")
        except httpx.HTTPError as exc:
            logger.warning(
                "telegram_upstream_slot2_close_failed", error_type=type(exc).__name__
            )
            await self.send_text(
                chat_id,
                "Wrapper /v1/autopilot/upstream-slots/2/close ucuna ulaşılamadı.",
            )
            return

        if response.status_code != 200:
            await self.send_text(
                chat_id,
                f"❌ 2. Max hesabı kapatılamadı: {_autopilot_error_message(response)}",
            )
            return

        data = response.json()
        active_slots = data.get("active_slots") or []
        if not data.get("was_active"):
            await self.send_text(
                chat_id,
                "ℹ️ 2. Max hesabı (upstream_curl2) zaten kapalı; açık HTTP havuzu veya "
                f"keepalive görevi bulunmuyor (Aktif Max yuvaları: {active_slots}).",
            )
            return

        reassigned = int(data.get("reassigned_waiters") or 0)
        extra_line = (
            f"\n• Sıradaki {reassigned} istek kesintisiz 1. hesaba aktarıldı"
            if reassigned > 0
            else ""
        )
        await self.send_text(
            chat_id,
            "🔌 2. Max hesabı (upstream_curl2) kökten kapatıldı!\n"
            "• HTTP/2 bağlantı havuzu ve çerez kavanozu: Kapatıldı ve silindi ✅\n"
            "• Keepalive arka plan görevi: Durduruldu ✅\n"
            f"• Aktif kalan Max yuvaları: {active_slots} (yalnız 1. ana hesap)"
            f"{extra_line}\n\n"
            "🌙 Artık bu 2. Google hesabını çakışma olmadan /agent_curl ile gece "
            "Agent Mode projelerinde kullanabilirsiniz.",
        )

    @staticmethod
    def _hub_quick_keyboard() -> dict[str, Any]:
        """API Deposu kartları için tek dokunuş inline buton seti."""
        return {
            "inline_keyboard": [
                [
                    {"text": "🌐 Filo & Modeller", "callback_data": "r:saglayicilar:-"},
                    {"text": "📊 Kullanım & Kota", "callback_data": "r:kullanim:-"},
                ],
                [
                    {"text": "🗞️ Takip Brifing", "callback_data": "r:takip:-"},
                    {"text": "📒 Not Kasası", "callback_data": "r:not:-"},
                ],
                [
                    {"text": "⚡ Şimdi Brifing", "callback_data": "r:takip_simdi:-"},
                    {"text": "🧹 Yeni Sohbet", "callback_data": "r:yeni:-"},
                ],
            ]
        }

    async def _show_hub_card(self, chat_id: int) -> None:
        """`/depo`: API Deposu canlı durum + hızlı işlem butonları kartı."""
        lines = ["🏠 API DEPOSU KOMUTA KARTI"]
        try:
            response = await self.wrapper.get("/v1/admin/providers")
        except httpx.HTTPError:
            response = None
        if response is not None and response.status_code == 200:
            try:
                data = response.json()
            except (ValueError, AttributeError):
                data = {}
            providers = [p for p in (data.get("providers") or []) if isinstance(p, dict)]
            configured = [p for p in providers if p.get("configured")]
            ready = [p for p in configured if p.get("available")]
            lines.append(
                f"• LLM Filosu: {len(ready)}/{len(configured)} yuva hazır "
                f"(toplam {len(providers)} yuva)"
            )
            web_info = data.get("web_search")
            if isinstance(web_info, dict) and web_info.get("enabled"):
                w_names = ", ".join(
                    str(p.get("name") or "")
                    for p in (web_info.get("providers") or [])
                    if isinstance(p, dict) and p.get("name")
                )
                lines.append(f"• Web Arama (/web): aktif ({w_names})")
            else:
                lines.append("• Web Arama (/web): kapalı")
            ask_budget = data.get("ask_budget")
            if isinstance(ask_budget, dict):
                used = int(ask_budget.get("used_today") or 0)
                limit = ask_budget.get("daily_limit")
                limit_txt = f"{used}/{limit}" if limit else f"{used} (sınırsız)"
                lines.append(f"• Dış /v1/ask kotası: {limit_txt}")
        else:
            lines.append("• Wrapper durumu şu an okunamadı (/ping ile kontrol edin).")

        cfg = self.briefings.get(chat_id)
        notes_count = len(self.notes.list_notes(chat_id))
        hist_turns = len(self._history.get(chat_id) or []) // 2
        times_txt = ", ".join(cfg.times) if cfg.times else "kapalı"
        lines.extend(
            [
                f"• Takip brifingi (/takip): {len(cfg.topics)} konu · TR {times_txt}",
                f"• Not kasası (/not): {notes_count} kayıt · Sohbet hafızası: {hist_turns}/6 tur",
                "",
                "Hızlı komutlar: /web <soru> · /oku <url> · /hizli · /derin · /kod",
            ]
        )
        await self.send_text(
            chat_id,
            "\n".join(lines),
            reply_markup=self._hub_quick_keyboard(),
        )

    async def _show_provider_status(self, chat_id: int) -> None:
        """Ücretsiz filo durumunu secret göstermeden okunur biçimde sun."""
        try:
            response = await self.wrapper.get("/v1/admin/providers")
        except httpx.HTTPError as exc:
            logger.warning("telegram_provider_status_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Sağlayıcı durumuna ulaşılamadı.")
            return
        if response.status_code != 200:
            await self.send_text(chat_id, f"Sağlayıcı durumu HTTP {response.status_code} döndürdü.")
            return
        try:
            data = response.json()
            providers = data.get("providers") or []
        except (ValueError, AttributeError):
            await self.send_text(chat_id, "Sağlayıcı durum yanıtı okunamadı.")
            return
        lines = ["🌐 Ücretsiz sağlayıcı filosu (hedef fallback: kapalı)"]
        for item in providers:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "?").upper()
            model_id = str(item.get("model") or "").strip()
            model_tag = f" ({model_id})" if model_id else ""
            if not item.get("configured"):
                lines.append(f"• {name}{model_tag}: yapılandırılmadı")
                continue
            if item.get("available"):
                status = "hazır"
            else:
                wait = float(item.get("cooldown_remaining_seconds") or 0.0)
                status = f"cooldown {int(wait + 0.999)} sn" if wait > 0 else "kullanılamıyor"
            attempts = int(item.get("daily_attempts") or 0)
            successes = int(item.get("successes") or 0)
            failures = int(item.get("failures") or 0)
            lines.append(
                f"• {name}{model_tag}: {status} · bugün {attempts} deneme · "
                f"başarı {successes} · hata {failures}"
            )
        if len(lines) == 1:
            lines.append("• Yapılandırılmış sağlayıcı yok.")
        web_info = data.get("web_search")
        if isinstance(web_info, dict):
            web_providers = web_info.get("providers") or []
            if web_info.get("enabled") and isinstance(web_providers, list):
                names = ", ".join(
                    str(p.get("name") or "")
                    for p in web_providers
                    if isinstance(p, dict) and p.get("name")
                )
                lines.append(f"\n🔎 Web arama (/web): aktif ({names})")
            else:
                lines.append("\n🔎 Web arama (/web): kapalı (EXA/TAVILY/SERPER anahtarı yok)")
        await self.send_text(
            chat_id,
            "\n".join(lines),
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "🔄 Yenile", "callback_data": "r:saglayicilar:-"},
                        {"text": "📊 Kullanım", "callback_data": "r:kullanim:-"},
                    ],
                    [
                        {"text": "🏠 Komuta Kartı", "callback_data": "r:depo:-"},
                    ],
                ]
            },
        )

    async def _show_usage_summary(self, chat_id: int) -> None:
        """Günlük API deposu tüketimi ve `/v1/ask` dış istek kotası özeti."""
        try:
            response = await self.wrapper.get("/v1/admin/providers")
        except httpx.HTTPError as exc:
            logger.warning("telegram_usage_summary_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Kullanım özetine ulaşılamadı.")
            return
        if response.status_code != 200:
            await self.send_text(chat_id, f"Kullanım özeti HTTP {response.status_code} döndürdü.")
            return
        try:
            data = response.json()
        except (ValueError, AttributeError):
            await self.send_text(chat_id, "Kullanım yanıtı okunamadı.")
            return
        providers = [p for p in (data.get("providers") or []) if isinstance(p, dict)]
        configured = [p for p in providers if p.get("configured")]
        total_today = sum(int(p.get("daily_attempts") or 0) for p in configured)
        lines = [
            "📊 API Deposu Günlük Kullanım Özeti (UTC)",
            (
                f"• Aktif LLM yuvası: {len(configured)}/{len(providers)} · "
                f"Bugün toplam deneme: {total_today}"
            ),
        ]
        for p in configured:
            model_id = str(p.get("model") or "-")
            attempts = int(p.get("daily_attempts") or 0)
            successes = int(p.get("successes") or 0)
            failures = int(p.get("failures") or 0)
            lines.append(
                f"  - {str(p.get('name') or '?').upper()} [{model_id}]: "
                f"bugün {attempts} · toplam {successes} ok / {failures} hata"
            )
        ask_budget = data.get("ask_budget")
        if isinstance(ask_budget, dict):
            used = int(ask_budget.get("used_today") or 0)
            limit = ask_budget.get("daily_limit")
            max_chars = ask_budget.get("max_prompt_chars")
            chars_today = int(ask_budget.get("chars_today") or 0)
            limit_txt = f"{used}/{limit}" if limit else f"{used} (sınırsız)"
            char_txt = f" · max {max_chars} krk/mesaj" if max_chars else ""
            lines.append(
                f"\n📥 Dış /v1/ask trafiği: {limit_txt} mesaj · {chars_today} karakter{char_txt}"
            )
        web_info = data.get("web_search")
        if isinstance(web_info, dict) and web_info.get("enabled"):
            web_list = [w for w in (web_info.get("providers") or []) if isinstance(w, dict)]
            web_today = sum(int(w.get("daily_attempts") or 0) for w in web_list)
            lines.append(f"🔎 Web arama (/web): bugün {web_today} sorgu")
        await self.send_text(
            chat_id,
            "\n".join(lines),
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "🔄 Yenile", "callback_data": "r:kullanim:-"},
                        {"text": "🌐 Filo Sağlık", "callback_data": "r:saglayicilar:-"},
                    ],
                    [
                        {"text": "🏠 Komuta Kartı", "callback_data": "r:depo:-"},
                    ],
                ]
            },
        )

    async def _show_accounts_status(self, chat_id: int) -> None:
        try:
            response = await self.wrapper.get("/v1/autopilot/upstream-slots")
        except httpx.HTTPError as exc:
            logger.warning(
                "telegram_upstream_slots_status_failed", error_type=type(exc).__name__
            )
            await self.send_text(chat_id, "Hesap durumu ucuna ulaşılamadı.")
            return

        if response.status_code != 200:
            await self.send_text(chat_id, _autopilot_error_message(response))
            return

        data = response.json()
        slots = data.get("slots") or []
        multi = bool(data.get("multi_lane"))
        active_ap = int(data.get("active_autopilot_runs") or 0)
        rotation_view = data.get("rotation") or {}
        if multi and rotation_view.get("enabled"):
            mode_str = "Çok Hesap (rotasyonlu sıra)"
        else:
            mode_str = "Çift Hesap (50/50 Yük Paylaşımı)" if multi else "Tek Hesap"
        lines = [f"🔑 Canlı Max Hesap Yuvaları — {mode_str}"]
        for item in slots:
            if not isinstance(item, dict):
                continue
            s_num = item.get("slot")
            cmd_tag = "/upstream_curl" if s_num == 1 else f"/upstream_curl{s_num}"
            if not item.get("configured"):
                lines.append(
                    f"\n• Yuva {s_num} ({cmd_tag}): ⚫ Kapalı "
                    "(açık bağlantı ve keepalive yok — Agent için uygun)"
                )
                continue
            usable = bool(item.get("usable"))
            health_badge = "🟢 Sağlıklı" if usable else "🟠 Beklemede/Arızalı"
            fp = item.get("identity_fingerprint") or "kimlik-yok"
            ka_txt = "Açık" if item.get("keepalive_running") else "Kapalı"
            msgs = item.get("messages_in_window", 0)
            budget = item.get("effective_budget", 0)
            q_wait = item.get("queue_waiting", 0)
            lines.append(
                f"\n• Yuva {s_num} ({cmd_tag}): {health_badge} · {fp}\n"
                f"  Pencere: {msgs}/{budget} msj · Sıra bekleyen: {q_wait} · Keepalive: {ka_txt}"
            )
            if item.get("failure_code"):
                lines.append(f"  Son arıza kodu: {item['failure_code']}")
        slot_roles = data.get("slot_roles") or {}
        if slot_roles.get("enabled"):
            lines.append(f"\n🎭 Roller: {_roles_line(slot_roles)}")
        else:
            lines.append(
                "\n🎭 Roller: tanımsız (üç yuva da `max`) — "
                "`/rol 3 agent` ile hesabı kapatmadan görev verebilirsin"
            )
        rotation = data.get("rotation") or {}
        lines.append(f"🔁 Rotasyon: {_rotation_line(rotation)}")
        lines.append(f"🤖 Aktif/Gece Sırasındaki Agent Projesi: {active_ap}")
        await self.send_text(chat_id, "\n".join(lines))

    async def _handle_curl_command(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
        *,
        arg: str,
        raw_arg: str = "",
    ) -> None:
        lowered = arg.lower()
        if lowered in {"bitir", "bitti", "tamam", "son", "done"}:
            await self._finish_curl_collection(chat_id, sess)
            return
        if lowered in {"iptal", "temizle", "sil", "cancel"}:
            sess.clear_pending()
            await self.send_text(chat_id, "🧹 cURL toplama iptal edildi.")
            return

        sess.clear_pending()
        sess.mode = "collecting_curl"
        sess.curl_target = "agent"
        sess.updated_at = time.monotonic()

        effective_raw = raw_arg if raw_arg.strip() else arg
        if effective_raw.strip():
            await self._append_curl_chunk(chat_id, sess, effective_raw)
            return

        await self.send_text(
            chat_id,
            "📥 Agent cURL toplama modu açıldı.\n"
            "Şimdi Agent Mode '/api/chat/<id>/input' cURL'ünü bölmeden doğrudan "
            "yapıştırın — Telegram mesajı 3-4 parçaya bölse de hepsini sırayla "
            "bekleyip birleştireceğim.\n"
            "Tüm parçalar gidince /bitir yazın. İptal: /iptal",
        )

    async def _append_curl_chunk(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
        raw_chunk: str,
        *,
        auto_detected: bool = False,
    ) -> None:
        total_after = sum(len(c) for c in sess.curl_chunks) + len(raw_chunk)
        if len(sess.curl_chunks) >= _MAX_CURL_CHUNKS or total_after > _MAX_CURL_BUFFER_CHARS:
            sess.clear_pending()
            await self.send_text(
                chat_id,
                "⚠️ cURL tampon sınırı aşıldı ve temizlendi. Baştan deneyin.",
            )
            return

        sess.curl_chunks.append(raw_chunk)
        sess.updated_at = time.monotonic()
        count = len(sess.curl_chunks)
        target_label = _CURL_TARGET_LABELS.get(sess.curl_target, "cURL")
        if sess.curl_target == "unassigned_max":
            await self.send_text(
                chat_id,
                f"📥 Max cURL parçası {count} alındı (toplam {total_after} krk).\n"
                "Tüm parçalar gidince hangi yuvaya kaydedileceğini seçerek bitirin:\n"
                "• 1. hesap için: /upstream_curl bitir\n"
                "• 2. hesap için: /upstream_curl2 bitir",
            )
            return

        prefix = (
            f"📥 {target_label} algılandı — "
            if auto_detected
            else f"📥 [{target_label}] "
        )
        await self.send_text(
            chat_id,
            f"{prefix}Parça {count} alındı (toplam {total_after} krk). "
            "Tüm parçalar gidince /bitir yazın.",
        )

    async def _finish_curl_collection(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
    ) -> None:
        if sess.mode == "awaiting_idea" and sess.validated_curl:
            await self.send_text(
                chat_id,
                "✅ Agent cURL zaten doğrulandı. Şimdi yaptırmak istediğiniz "
                "proje fikrini mesaj olarak gönderin (İptal: /iptal).",
            )
            return

        if not sess.curl_chunks:
            await self.send_text(
                chat_id,
                "⚠️ Henüz hiç cURL parçası yapıştırılmadı. Önce /upstream_curl, "
                "/upstream_curl2 veya /agent_curl yazıp cURL'ü yapıştırın, ardından "
                "/bitir yazın.",
            )
            return

        if sess.curl_target == "unassigned_max":
            await self.send_text(
                chat_id,
                "⚠️ Yapıştırılan Max cURL'ünün hangi yuvaya yazılacağını seçin:\n"
                "• 1. ana hesap için: /upstream_curl bitir\n"
                "• 2. hesap için: /upstream_curl2 bitir\n"
                "(İptal: /iptal)",
            )
            return

        if sess.curl_target in {"upstream_1", "upstream_2"}:
            slot: Literal[1, 2] = 1 if sess.curl_target == "upstream_1" else 2
            await self._finish_upstream_slot_curl(chat_id, sess, slot=slot)
            return

        chunk_count = len(sess.curl_chunks)
        joined = reassemble_agent_curl_chunks(sess.curl_chunks)
        sess.curl_chunks.clear()

        try:
            response = await self.wrapper.post(
                "/v1/autopilot/inspect-curl",
                json={"agent_curl": joined},
            )
        except httpx.HTTPError as exc:
            sess.clear_pending()
            logger.warning("telegram_autopilot_inspect_failed", error_type=type(exc).__name__)
            await self.send_text(
                chat_id,
                "Wrapper /v1/autopilot/inspect-curl ucuna ulaşılamadı.",
            )
            return

        if response.status_code != 200:
            sess.mode = "collecting_curl"
            sess.curl_target = "agent"
            sess.updated_at = time.monotonic()
            await self.send_text(
                chat_id,
                f"❌ Agent cURL doğrulanamadı: {_autopilot_error_message(response)}\n\n"
                "Tekrar cURL yapıştırıp /bitir yazabilir veya /iptal diyebilirsiniz.",
            )
            return

        data = response.json()
        if data.get("same_account_conflict"):
            conflict_slots = data.get("conflict_slots") or []
            sess.clear_pending()
            if 2 in conflict_slots and 1 not in conflict_slots:
                await self.send_text(
                    chat_id,
                    "⛔ Hesap Çakışması: Yapıştırdığınız Agent cURL'ü şu anda açık olan "
                    "2. Max hesabıyla (upstream_curl2) AYNI Google hesabına ait!\n\n"
                    "Önce 2. Max hesabının bağlantısını ve keepalive görevini kökten "
                    "kapatmak için:\n"
                    "👉 /upstream_curl2 kapat\n"
                    "yazın, ardından /agent_curl ile tekrar yapıştırın.",
                )
            else:
                await self.send_text(
                    chat_id,
                    "⛔ Hesap Çakışması: Yapıştırdığınız Agent cURL'ü sunucudaki 1. ana "
                    "Max hesabıyla (upstream_curl) AYNI Google hesabına ait! İki oturumun "
                    "birbirini düşürmemesi için Agent Mode cURL'ünü diğer Google "
                    "hesabından alıp /agent_curl ile tekrar deneyin.",
                )
            return

        live_checked = bool(data.get("live_checked"))
        live_ok = data.get("live_ok")
        cookie_diag = data.get("cookie_diagnostics") or {}
        if live_checked and live_ok is False:
            sess.mode = "collecting_curl"
            sess.curl_target = "agent"
            sess.updated_at = time.monotonic()
            status_code = data.get("live_status_code") or "?"
            err_type = data.get("live_error_type") or "Hata"
            err_detail = str(data.get("live_error_detail") or "").strip()
            problems = [str(p) for p in (cookie_diag.get("problems") or []) if p]
            diag_lines = [
                f"❌ Canlı Agent Oturumu Reddedildi (HTTP {status_code} · {err_type})!",
                f"• Sohbet ID: {data.get('chat_id', '-')}",
                f"• Çerez Sayısı: {cookie_diag.get('cookie_count', 0)} "
                f"(auth çerezi: {'var' if cookie_diag.get('auth_cookie_found') else 'YOK'}, "
                f"parçalar: {cookie_diag.get('auth_chunk_indices', [])})",
            ]
            if err_detail:
                diag_lines.append(f"• Sunucu Yanıtı: {err_detail}")
            if problems:
                diag_lines.append("• Tespit Edilen Sorun: " + " ".join(problems))
            diag_lines.append(
                "\n💡 Çözüm: Hedef sitede Agent Mode içinde temiz bir sohbet açıp "
                "ilk kısa mesajı gönderin, Network sekmesinden en güncel '/input' "
                "'Copy as cURL (bash)' çıktısını kopyalayıp tekrar yapıştırın ve "
                "/bitir yazın (İptal: /iptal)."
            )
            await self.send_text(chat_id, "\n".join(diag_lines), disable_preview=True)
            return

        sess.mode = "awaiting_idea"
        sess.validated_curl = joined
        sess.validated_chat_id = str(data.get("chat_id") or "")
        sess.validated_domain = str(data.get("target_domain") or "")
        sess.updated_at = time.monotonic()

        warnings = [str(w) for w in (data.get("warnings") or []) if w]
        if live_checked and live_ok is None and data.get("live_error_detail"):
            warnings.append(
                f"Canlı ön kontrol zaman aşımı/ağ uyarısı verdi ({data.get('live_error_type')}); "
                "cURL sözdizimi geçerli olduğu için kaydedildi."
            )
        warn_block = ("\n⚠️ Not: " + " ".join(warnings)) if warnings else ""
        rem_s = cookie_diag.get("token_remaining_seconds")
        ttl_txt = (
            f", JWT ~{max(1, int(rem_s) // 60)} dk"
            if isinstance(rem_s, int) and rem_s > 0
            else ""
        )
        chunk_indices = cookie_diag.get("auth_chunk_indices") or []
        chunks_txt = (
            f"parçalar: {chunk_indices}"
            if chunk_indices
            else ("auth: var" if cookie_diag.get("auth_cookie_found") else "auth: YOK")
        )
        cookie_line = (
            f"\n• Çerez: {cookie_diag.get('cookie_count', 0)} adet "
            f"({chunks_txt}{ttl_txt})"
            if cookie_diag
            else ""
        )
        live_badge = ""
        if live_checked and live_ok is True:
            msg_cnt = data.get("live_message_count", 0)
            rot_txt = (
                " · güncel çerez korundu"
                if data.get("cookie_rotated_on_probe")
                else ""
            )
            live_badge = f"\n• Canlı Oturum: 🟢 200 OK ({msg_cnt} mesaj{rot_txt})"
        turn_label = (
            f"Otomatik (Max projeye göre belirler, güvenlik tavanı: {sess.max_turns})"
            if sess.auto_turns
            else f"Sabit tavan: {sess.max_turns}"
        )
        schedule_label = (
            "🌙 Gece Penceresi (22:00–07:00 TR · hemen başlatmak için önce /simdi yazın)"
            if sess.respect_night_window
            else "⚡ Hemen Başlat (gece penceresini beklemez)"
        )
        await self.send_text(
            chat_id,
            f"✅ Agent cURL doğrulandı ({chunk_count} parça birleştirildi)!\n"
            f"• Agent Sohbet: {sess.validated_chat_id}\n"
            f"• Kaynak Türü: {data.get('source_endpoint_kind', 'unknown')}"
            f"{cookie_line}"
            f"{live_badge}\n"
            f"• Tur Planı: {turn_label}\n"
            f"• Çalışma Zamanı: {schedule_label}"
            f"{warn_block}\n\n"
            "✏️ Şimdi yaptırmak istediğiniz proje fikrini yazıp gönderin\n"
            "🔄 (Yarıda kalan aynı projeyi sürdürmek için fikir yazmadan "
            "/devam veya hemen başlatmak için /devam simdi yazabilirsiniz).",
            disable_preview=True,
        )

    async def _handle_agent_test(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
        arg: str = "",
    ) -> None:
        if arg.strip().lower() == "canlı":
            await self._handle_agent_probe(chat_id, sess)
            return
        if not sess.validated_curl:
            await self.send_text(
                chat_id,
                "ℹ️ Bellekte test edilecek hazır bir Agent cURL yok.\n"
                "Önce /agent_curl yazıp cURL'ü yapıştırın ve /bitir ile canlı doğrulayın.",
            )
            return
        try:
            response = await self.wrapper.post(
                "/v1/autopilot/inspect-curl",
                json={"agent_curl": sess.validated_curl, "verify_live": True},
            )
        except httpx.HTTPError:
            await self.send_text(
                chat_id,
                "Wrapper /v1/autopilot/inspect-curl ucuna ulaşılamadı.",
            )
            return
        if response.status_code != 200:
            await self.send_text(
                chat_id,
                f"❌ Agent cURL testi başarısız: {_autopilot_error_message(response)}",
            )
            return
        data = response.json()
        diag = data.get("cookie_diagnostics") or {}
        if data.get("live_checked") and data.get("live_ok") is False:
            await self.send_text(
                chat_id,
                f"🔴 Canlı Agent oturumu düşmüş (HTTP {data.get('live_status_code', '?')} · "
                f"{data.get('live_error_type', 'Hata')}).\n"
                f"Detay: {data.get('live_error_detail', '-')}\n"
                "Lütfen /agent_curl ile yeni bir cURL yapıştırın.",
                disable_preview=True,
            )
            return
        await self.send_text(
            chat_id,
            f"🟢 Agent oturumu hazır!\n"
            f"• Sohbet: {data.get('chat_id', '-')}\n"
            f"• Canlı Durum: {'200 OK' if data.get('live_ok') else 'Sözdizimi Geçerli'}\n"
            f"• Çerez Sayısı: {diag.get('cookie_count', 0)} "
            f"(auth parçaları: {diag.get('auth_chunk_indices', [])})",
            disable_preview=True,
        )

    async def _handle_agent_probe(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
    ) -> None:
        """`/agent_test canlı` — sohbete gerçek ileti gönder, cevabı bekle.

        Salt-okunur `/agent_test`'ten farkı: oturumu okumakla kalmaz, "Bana
        sadece 'tamam' yaz" iletisini gönderip cevabın geldiğini kanıtlar.
        Sohbete bir satır eklenir ve kota harcanır; o yüzden yalnız açıkça
        `canlı` yazılınca çalışır.
        """
        if not sess.validated_curl:
            await self.send_text(
                chat_id,
                "ℹ️ Bellekte yoklanacak hazır bir Agent cURL yok.\n"
                "Önce /agent_curl yazıp cURL'ü yapıştırın ve /bitir ile doğrulayın.",
            )
            return
        await self.send_text(
            chat_id,
            "📡 Canlı yoklama gönderiliyor (3 dk içinde cevap bekleniyor)...\n"
            "Sohbete tek satır eklenecek ve kota harcanacak.",
        )
        try:
            response = await self.wrapper.post(
                "/v1/autopilot/agent-probe",
                json={
                    "agent_curl": sess.validated_curl,
                    "timeout_seconds": 180.0,
                },
                timeout=240.0,
            )
        except httpx.HTTPError:
            await self.send_text(
                chat_id,
                "Wrapper /v1/autopilot/agent-probe ucuna ulaşılamadı.",
            )
            return
        if response.status_code != 200:
            await self.send_text(
                chat_id,
                f"❌ Agent yoklaması başarısız: {_autopilot_error_message(response)}",
            )
            return
        data = response.json()
        if data.get("ok"):
            excerpt = str(data.get("reply_excerpt") or "").strip() or "(boş cevap)"
            await self.send_text(
                chat_id,
                "🟢 Agent sohbeti CEVAP VERDİ!\n"
                f"• Sohbet: {data.get('chat_id', '-')}\n"
                f"• Süre: {data.get('elapsed_seconds', '?')} sn\n"
                f"• Cevap ({data.get('reply_chars', '?')} karakter): {excerpt}",
                disable_preview=True,
            )
            return
        reason = str(data.get("reason") or "error")
        detail = str(data.get("detail") or "").strip()
        headline = {
            "busy": "🟡 Sohbet meşgul — yoklama kuyruğa girmedi.",
            "conflict": "⛔ Hesap çakışması — yoklama gönderilmedi.",
            "timeout": "🔴 Cevap zamanında gelmedi.",
            "rejected": "🔴 Hedef yoklamayı reddetti.",
            "network": "🔴 Ağ hatası.",
        }.get(reason, "🔴 Yoklama başarısız.")
        lines = [headline, f"• Sohbet: {data.get('chat_id', '-')}"]
        if detail:
            lines.append(f"• Detay: {detail}")
        await self.send_text(chat_id, "\n".join(lines), disable_preview=True)

    async def _finish_upstream_slot_curl(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
        *,
        slot: Literal[1, 2],
    ) -> None:
        chunk_count = len(sess.curl_chunks)
        joined = reassemble_upstream_curl_chunks(sess.curl_chunks)
        sess.curl_chunks.clear()
        cmd_name = "/upstream_curl" if slot == 1 else "/upstream_curl2"

        try:
            response = await self.wrapper.post(
                f"/v1/autopilot/upstream-slots/{slot}",
                json={"upstream_curl": joined},
            )
        except httpx.HTTPError as exc:
            sess.clear_pending()
            logger.warning(
                "telegram_upstream_slot_update_failed",
                slot=slot,
                error_type=type(exc).__name__,
            )
            await self.send_text(
                chat_id,
                f"Wrapper /v1/autopilot/upstream-slots/{slot} ucuna ulaşılamadı.",
            )
            return

        if response.status_code != 200:
            sess.mode = "collecting_curl"
            sess.curl_target = "upstream_1" if slot == 1 else "upstream_2"
            sess.updated_at = time.monotonic()
            await self.send_text(
                chat_id,
                f"❌ Max {slot}. Hesap ({cmd_name}) doğrulanamadı: "
                f"{_autopilot_error_message(response)}\n\n"
                "Tekrar cURL yapıştırıp /bitir yazabilir veya /iptal diyebilirsiniz.",
            )
            return

        sess.clear_pending()
        data = response.json()
        active_slots = data.get("active_slots") or []
        multi_lane = bool(data.get("multi_lane"))
        fp = data.get("identity_fingerprint") or "kimlik-yok"
        label = data.get("label") or f"hesap-{slot}"
        lane_txt = (
            "Çift Hat (50/50 Yük Paylaşımı)"
            if multi_lane
            else "Tek Hat"
        )
        close_note = (
            "\n🌙 Akşam bu hesabı Agent Mode'a devretmeden önce "
            "'/upstream_curl2 kapat' yazmanız yeterli."
            if slot == 2
            else ""
        )
        await self.send_text(
            chat_id,
            f"✅ Max {slot}. Hesap ({cmd_name}) canlı olarak kaydedildi "
            f"({chunk_count} parça birleştirildi)!\n"
            f"• Hesap: {label} ({fp})\n"
            f"• Aktif Max Yuvaları: {active_slots} — {lane_txt}"
            f"{close_note}",
            disable_preview=True,
        )

    async def _handle_turn_limit(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
        arg: str,
    ) -> None:
        cleaned = arg.strip().lower()
        if cleaned in {"oto", "otomatik", "auto"}:
            sess.auto_turns = True
            sess.max_turns = DEFAULT_AUTOPILOT_MAX_TURNS
            sess.updated_at = time.monotonic()
            await self.send_text(
                chat_id,
                "⚙️ Tur planlaması SÜREKLİ OTOMATİK moda alındı (başlangıç emniyet "
                f"zarfı: {DEFAULT_AUTOPILOT_MAX_TURNS}; proje kabul edilmediyse sistem "
                "tavanı kendisi uzatır; tur başına süre sınırı yok).",
            )
            return
        if not cleaned:
            mode_txt = (
                f"Otomatik (tavan: {sess.max_turns})"
                if sess.auto_turns
                else f"Sabit ({sess.max_turns} tur)"
            )
            await self.send_text(
                chat_id,
                f"Mevcut tur ayarı: {mode_txt}\n"
                f"Değiştirmek için: /tur oto veya /tur <1 ile {MAX_CONFIGURED_AUTOPILOT_TURNS} "
                "arası sayı>",
            )
            return
        try:
            turns = int(cleaned)
        except ValueError:
            await self.send_text(
                chat_id,
                f"Kullanım: /tur oto veya /tur <1 ile {MAX_CONFIGURED_AUTOPILOT_TURNS} arası "
                "sayı> (ör. /tur 24)",
            )
            return
        if turns < 1 or turns > MAX_CONFIGURED_AUTOPILOT_TURNS:
            await self.send_text(
                chat_id,
                f"Tur sayısı 1 ile {MAX_CONFIGURED_AUTOPILOT_TURNS} arasında olmalıdır.",
            )
            return
        sess.max_turns = turns
        sess.auto_turns = False
        sess.updated_at = time.monotonic()
        extra = (
            " Şimdi proje fikrini gönderebilirsiniz."
            if sess.mode == "awaiting_idea"
            else ""
        )
        await self.send_text(
            chat_id,
            f"⚙️ Otopilot azami tur sayısı {turns} olarak ayarlandı.{extra}",
        )

    async def _handle_duration(
        self, chat_id: int, sess: _ChatAutopilotSession, arg: str
    ) -> None:
        cleaned = arg.strip().lower().removesuffix("saat").strip()
        try:
            hours = float(cleaned)
        except ValueError:
            await self.send_text(chat_id, "Kullanım: /sure <1 ile 168 saat arası>")
            return
        if not 1 <= hours <= 168:
            await self.send_text(chat_id, "Çalışma süresi 1 ile 168 saat arasında olmalıdır.")
            return
        sess.duration_hours = hours
        sess.updated_at = time.monotonic()
        await self.send_text(
            chat_id,
            f"⏳ Çalışma penceresi {hours:g} saat oldu. Süre takvim saatidir; hedefler "
            "kabul edilince sistem yeni tutarlı hedef seçip devam eder.",
        )

    async def _handle_scheduled_start(
        self, chat_id: int, sess: _ChatAutopilotSession, arg: str
    ) -> None:
        cleaned = arg.strip()
        if cleaned.lower() in {"", "simdi", "şimdi", "hemen"}:
            sess.scheduled_start_at = ""
            sess.updated_at = time.monotonic()
            await self.send_text(chat_id, "⚡ Başlangıç zamanı: şimdi.")
            return
        try:
            local = datetime.strptime(cleaned, "%Y-%m-%d %H:%M").replace(
                tzinfo=timezone(timedelta(hours=3))
            )
        except ValueError:
            await self.send_text(
                chat_id, "Kullanım: /baslangic simdi veya /baslangic 2026-12-02 09:00"
            )
            return
        if local <= datetime.now(local.tzinfo):
            await self.send_text(chat_id, "Başlangıç zamanı gelecekte olmalıdır.")
            return
        sess.scheduled_start_at = local.isoformat()
        sess.updated_at = time.monotonic()
        await self.send_text(
            chat_id,
            "🗓️ Başlangıç planlandı: " + local.strftime("%Y-%m-%d %H:%M TR"),
        )

    async def _handle_night_mode(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
        arg: str = "",
    ) -> None:
        if arg.strip().lower() in {"kapat", "off", "hayir", "hayır", "kaldir", "kaldır"}:
            sess.respect_night_window = False
            sess.updated_at = time.monotonic()
            await self.send_text(
                chat_id,
                "☀️ Gece penceresi kapatıldı: projeler gönderildiği an başlar. "
                "Süreklilik için varsayılan davranış budur.",
            )
            return
        sess.respect_night_window = True
        sess.updated_at = time.monotonic()
        await self.send_text(
            chat_id,
            "🌙 Gece çalışma penceresi aktif: Başlatacağınız proje yalnızca "
            "22:00–07:00 (TR) saatleri arasında çalışacak; gündüz gönderirseniz "
            "Max'a dokunmadan 22:00'yi bekleyecek.\n"
            "Geri almak için /gece kapat yazın (varsayılan: bekleme yok).",
        )

    async def _handle_start_now(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
        arg: str,
    ) -> None:
        target_id = arg.split()[0].strip() if arg.strip() else ""
        if not target_id and sess.mode == "awaiting_idea":
            sess.respect_night_window = False
            sess.updated_at = time.monotonic()
            await self.send_text(
                chat_id,
                "⚡ Hemen başlatma modu seçildi: Şimdi yazacağınız proje fikri "
                "22:00 gece penceresini beklemeden anında başlayacak.",
            )
            return

        if not target_id:
            try:
                list_resp = await self.wrapper.get("/v1/autopilot/runs")
            except httpx.HTTPError:
                list_resp = None
            if list_resp is not None and list_resp.status_code == 200:
                runs = list_resp.json().get("runs") or []
                waiting = [
                    str(r.get("run_id"))
                    for r in runs
                    if isinstance(r, dict) and r.get("status") == "waiting_window"
                ]
                if len(waiting) == 1:
                    target_id = waiting[0]
                elif len(waiting) > 1:
                    await self.send_text(
                        chat_id,
                        "Gece sırasında bekleyen birden fazla proje var; hangisini "
                        "hemen başlatacağınızı seçin:\n"
                        + "\n".join(f"• /simdi {rid}" for rid in waiting),
                    )
                    return

        if target_id:
            try:
                resp = await self.wrapper.post(f"/v1/autopilot/runs/{target_id}/start-now")
            except httpx.HTTPError:
                await self.send_text(chat_id, "Wrapper start-now ucuna ulaşılamadı.")
                return
            if resp.status_code != 200:
                await self.send_text(chat_id, _autopilot_error_message(resp))
                return
            await self.send_text(
                chat_id,
                f"⚡ {target_id} için gece penceresi beklemesi kaldırıldı; hemen başlatılıyor!",
            )
            return

        sess.respect_night_window = False
        sess.updated_at = time.monotonic()
        await self.send_text(
            chat_id,
            "⚡ Sıradaki proje için hemen başlatma modu açıldı (22:00 beklenmeyecek). "
            "Tekrar gece moduna dönmek için /gece yazabilirsiniz.",
        )

    async def _handle_slot_role(self, chat_id: int, arg: str) -> None:
        """`/rol <yuva> <max|yedek|agent>` — hesabı kapatmadan görevini değiştirir.

        Üç hesap **açık kalır**; yalnız kim hangi işi yapıyor değişir. Gece
        Agent'a hesap vermek için `/upstream_curlN kapat` gerekmez.
        """
        tokens = [t.strip() for t in arg.split() if t.strip()]
        if len(tokens) != 2:
            await self.send_text(
                chat_id,
                "Kullanım: /rol <yuva> <max|yedek|agent>\n"
                "Örnek: /rol 3 agent — 3. hesap Agent projesine geçer, "
                "hesap açık kalır (cURL silinmez).\n"
                "• max = gündüz trafiği · yedek = açık, sıcak bekler · "
                "agent = Agent projesi (max isteği almaz)",
            )
            return
        slot_txt, role_txt = tokens
        try:
            slot = int(slot_txt)
        except ValueError:
            await self.send_text(chat_id, "Yuva numarası sayı olmalı. Örnek: /rol 3 agent")
            return
        try:
            resp = await self.wrapper.post(
                f"/v1/autopilot/upstream-slots/{slot}/role",
                json={"role": role_txt.lower()},
            )
        except httpx.HTTPError:
            await self.send_text(chat_id, "Wrapper rol ucuna ulaşılamadı.")
            return
        if resp.status_code != 200:
            await self.send_text(chat_id, _autopilot_error_message(resp))
            return
        data = resp.json()
        role = str(data.get("role") or "")
        explain = {
            "max": "gündüz `max` trafiğini alıyor.",
            "spare": "gündüz trafiği almıyor ama açık ve sıcak bekliyor.",
            "agent": "Agent projesinin hesabı: `max` isteği almıyor, "
            "ısıtma (keepalive) yapılmıyor.",
        }.get(role, "")
        await self.send_text(
            chat_id,
            f"✅ Yuva {slot} rolü: {role}\n"
            f"• {explain}\n"
            "• Hesap **kapatılmadı**: cURL/çerez/token yerinde duruyor; "
            "istediğin an `/rol "
            f"{slot} max` ile geri alabilirsin.",
        )

    async def _handle_rotation(self, chat_id: int, arg: str) -> None:
        """`/rotasyon` — iki Max yuvasının rollerini takas eder.

        Üç hesap dönüşümünde hiçbir hesabın tamamen tükenmemesi için roller
        döndürülür: Max-1 / Max-2 / yedek (3. yuva) / Agent. Argümansız çağrı
        en güvenli takası önerir: 1 ↔ 2 (trafigin çoğu iki Max hesabında kalsın).
        """
        tokens = [t.strip() for t in arg.split() if t.strip()]
        slots: list[int] = []
        for token in tokens[:2]:
            try:
                slots.append(int(token))
            except ValueError:
                await self.send_text(
                    chat_id,
                    "Kullanım: /rotasyon [yuva_a yuva_b] — örn. /rotasyon 1 2",
                )
                return
        if not slots:
            slots = [1, 2]
        if len(slots) == 1:
            slots.append(1 if slots[0] != 1 else 2)

        try:
            resp = await self.wrapper.post(
                "/v1/autopilot/upstream-slots/swap",
                json={"slot_a": slots[0], "slot_b": slots[1]},
            )
        except httpx.HTTPError:
            await self.send_text(
                chat_id, "Wrapper /v1/autopilot/upstream-slots/swap ucuna ulaşılamadı."
            )
            return
        if resp.status_code != 200:
            await self.send_text(chat_id, _autopilot_error_message(resp))
            return

        data = resp.json()
        roles = data.get("roles") or {}
        primary = roles.get("max_primary") or {}
        secondary = roles.get("max_secondary") or {}
        spare = roles.get("max_spare") or {}
        await self.send_text(
            chat_id,
            f"🔁 Yuvalar takas edildi: {slots[0]} ↔ {slots[1]}\n"
            f"• Max-1 (ana): {primary.get('label') or 'boş'}\n"
            f"• Max-2: {secondary.get('label') or 'boş'}\n"
            f"• Yedek (3. yuva): {spare.get('label') or 'boş'}\n"
            "Hesaplar tükenmesin diye rolleri /rotasyon ile dönüşümlü tutabilirsiniz.",
        )

    async def _handle_resume_command(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
        arg: str,
    ) -> None:
        if not sess.validated_curl:
            await self.send_text(
                chat_id,
                "🔄 Yarıda kalan bir projeyi sürdürmek için önce aynı Agent sohbetinden "
                "taze bir `/input` cURL'ünü `.txt` dosyası olarak gönderip `/bitir` yazın;\n"
                "ardından `/devam` (geceyi beklemeden hemen başlatmak için `/devam simdi`) yazın.",
            )
            return

        tokens = [t.strip() for t in arg.split() if t.strip()]
        now_keywords = {"simdi", "şimdi", "hemen", "now"}
        force_now = any(t.lower() in now_keywords for t in tokens)
        explicit_ids = [t for t in tokens if t.lower() not in now_keywords]
        target_id = explicit_ids[0] if explicit_ids else ""

        if not target_id:
            try:
                list_resp = await self.wrapper.get("/v1/autopilot/runs")
            except httpx.HTTPError:
                await self.send_text(chat_id, "Wrapper /v1/autopilot/runs ucuna ulaşılamadı.")
                return
            if list_resp.status_code != 200:
                await self.send_text(chat_id, _autopilot_error_message(list_resp))
                return

            runs = [
                r for r in (list_resp.json().get("runs") or []) if isinstance(r, dict)
            ]
            resumable = [
                r
                for r in runs
                if str(r.get("status") or "") in {"failed", "stopped", "max_turns_reached"}
            ]
            same_chat = [
                r
                for r in resumable
                if sess.validated_chat_id
                and str(r.get("chat_id") or "") == sess.validated_chat_id
            ]
            if same_chat:
                target_id = str(same_chat[0].get("run_id") or "")
            elif len(resumable) == 1:
                target_id = str(resumable[0].get("run_id") or "")
            elif len(resumable) > 1:
                choices = "\n".join(
                    f"• `/devam {r.get('run_id')}` ({r.get('project_idea', '')[:45]})"
                    for r in resumable[:5]
                )
                await self.send_text(
                    chat_id,
                    "Birden fazla durmuş proje var; hangisini sürdüreceğinizi seçin:\n"
                    f"{choices}",
                )
                return
            else:
                if force_now:
                    sess.respect_night_window = False
                await self.send_text(
                    chat_id,
                    "ℹ️ Sunucu belleğinde yarım kalmış eski koşu kaydı bulunmuyor "
                    "(sunucu yeni deploy edilmiş olabilir); ancak taze Agent cURL'ünüz hazır!\n\n"
                    "Şimdi proje fikrini tek mesaj olarak gönderin — sistem Agent sohbetindeki "
                    "mevcut ilerlemeyi otomatik okuyup sıfırdan başlamadan kaldığı yerden "
                    "devam edecektir"
                    + (
                        " (⚡ hemen başlatma aktif)."
                        if not sess.respect_night_window
                        else " (hemen başlatmak için önce `/simdi` yazabilirsiniz)."
                    ),
                )
                return

        payload: dict[str, Any] = {
            "agent_curl": sess.validated_curl,
        }
        if force_now or not sess.respect_night_window:
            payload["respect_night_window"] = False

        try:
            resp = await self.wrapper.post(
                f"/v1/autopilot/runs/{target_id}/resume",
                json=payload,
            )
        except httpx.HTTPError:
            await self.send_text(
                chat_id,
                "Wrapper resume ucuna ulaşılamadı; cURL bellekte korundu, tekrar `/devam` "
                "deneyebilirsiniz.",
            )
            return

        if resp.status_code != 200:
            await self.send_text(
                chat_id,
                f"❌ Devam başlatılamadı: {_autopilot_error_message(resp)}",
            )
            return

        rdata = resp.json()
        sess.clear_pending()
        agent_url = str(rdata.get("agent_url") or "").strip()
        agent_line = f"• Agent: {agent_url}\n" if agent_url else ""
        night_on = bool(rdata.get("respect_night_window"))
        sched_txt = (
            f"🌙 Gece Penceresi (hemen başlatmak için: /simdi {target_id})"
            if night_on
            else "⚡ Hemen Devam Ediyor"
        )
        await self.send_text(
            chat_id,
            f"🔄 Otopilot projesi kaldığı yerden sürdürülüyor!\n"
            f"• Run ID: {target_id}\n"
            f"{agent_line}"
            f"• Kayıtlı Tur: {rdata.get('turn_count', 0)}/{rdata.get('max_turns', '?')} "
            "(Agent tur süre sınırı yok)\n"
            f"• Zamanlama: {sched_txt}\n\n"
            f"Durum takibi: /durum {target_id}",
            disable_preview=True,
        )

    async def _start_autopilot_with_idea(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
        idea: str,
    ) -> None:
        if not sess.validated_curl:
            await self.send_text(
                chat_id,
                "⚠️ Hazır Agent cURL yok. Önce /curl yazıp Agent cURL'ünü yapıştırın "
                "ve /curl bitir ile doğrulayın.",
            )
            return

        cleaned_idea = idea.strip()
        if len(cleaned_idea) < 5:
            await self.send_text(
                chat_id,
                "Proje fikri çok kısa (en az 5 karakter). Lütfen biraz daha detay yazın.",
            )
            return

        agent_curl = sess.validated_curl
        max_turns = sess.max_turns
        auto_turns = sess.auto_turns
        duration_hours = sess.duration_hours
        scheduled_start_at = sess.scheduled_start_at
        respect_night = sess.respect_night_window
        try:
            response = await self.wrapper.post(
                "/v1/autopilot/runs",
                json={
                    "project_idea": cleaned_idea,
                    "agent_curl": agent_curl,
                    "max_turns": max_turns,
                    "auto_turns": auto_turns,
                    "duration_hours": duration_hours,
                    "scheduled_start_at": scheduled_start_at or None,
                    "evolution_mode": "coherent",
                    "respect_night_window": respect_night,
                },
            )
        except httpx.HTTPError as exc:
            logger.warning("telegram_autopilot_start_failed", error_type=type(exc).__name__)
            await self.send_text(
                chat_id,
                "Wrapper /v1/autopilot/runs ucuna ulaşılamadı; cURL bellekte korundu, "
                "fikri tekrar gönderebilirsiniz.",
            )
            return

        if response.status_code != 200:
            err_msg = _autopilot_error_message(response)
            await self.send_text(
                chat_id,
                f"❌ Otopilot başlatılamadı: {err_msg}",
            )
            return

        # Başarıyla başladı: ham cURL'ü bot belleğinden derhal temizle.
        sess.clear_pending()
        data = response.json()
        run_id = str(data.get("run_id") or "")
        agent_url = str(data.get("agent_url") or data.get("chat_id") or "")
        run_status = str(data.get("status") or "")
        turn_desc = (
            f"Otomatik (Tavan: {data.get('max_turns', max_turns)})"
            if auto_turns
            else str(data.get("max_turns", max_turns))
        )
        if scheduled_start_at:
            sched_desc = "🗓️ Planlı başlangıç: " + scheduled_start_at
        elif respect_night:
            sched_desc = (
                "🌙 Gece Penceresi (22:00–07:00 TR · hemen başlatmak için: /simdi "
                f"{run_id})"
            )
        else:
            sched_desc = "⚡ Anında yürütme"
        headline = (
            "🌙 Otopilot projesi gece sırasına alındı!"
            if respect_night and run_status == "waiting_window"
            else "🚀 Otopilot projesi arka planda başlatıldı!"
        )
        await self.send_text(
            chat_id,
            f"{headline}\n"
            f"• Run ID: {run_id}\n"
            f"• Agent: {agent_url}\n"
            f"• Tur Planı: {turn_desc}\n"
            f"• Zamanlama: {sched_desc}\n\n"
            f"Durum takibi: /projeler veya /durum {run_id}\n"
            f"Durdurmak için: /durdur {run_id}\n"
            "Yeni proje eklemek için tekrar /curl yazabilirsiniz.",
            disable_preview=True,
        )

    async def _list_projects(self, chat_id: int) -> None:
        try:
            response = await self.wrapper.get("/v1/autopilot/runs")
        except httpx.HTTPError as exc:
            logger.warning("telegram_autopilot_list_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Proje listesine ulaşılamadı.")
            return

        if response.status_code != 200:
            await self.send_text(chat_id, _autopilot_error_message(response))
            return

        data = response.json()
        runs = data.get("runs") or []
        active_count = data.get("active_count", 0)
        if not runs:
            await self.send_text(
                chat_id,
                "Henüz başlatılmış otopilot projesi yok.\n"
                "Yeni proje başlatmak için /curl yazıp Agent cURL'ünü yapıştırın.",
            )
            return

        lines = [
            "🎛️ OTOPİLOT PROJELERİ",
            f"Çalışan: {active_count} · Kayıtlı: {len(runs)}",
            "Kart + butonlar için: /menu · Tek proje: /durum <run_id>",
        ]
        for item in runs[:12]:
            rid = item.get("run_id", "-")
            st = str(item.get("status") or "")
            badge = _STATUS_LABELS.get(st, st)
            cur = item.get("current_turn", 0)
            mx = item.get("max_turns", 0)
            planned = item.get("planned_turns", 0)
            turn_tag = (
                f"Tur {cur}/~{planned} [tavan {mx}]"
                if planned
                else f"Tur {cur}/{mx}"
            )
            idea = str(item.get("project_idea") or "").strip()
            link = str(item.get("agent_url") or item.get("chat_id") or "")
            note = str(item.get("last_note") or "").strip()
            done = int(item.get("turn_count") or 0)
            planned = int(planned or 0) or int(mx or 0)
            block = [
                f"\n• {rid} — {badge} ({turn_tag})",
                f"  {_progress_bar(done, planned)} · {_phase_label(item.get('current_phase'))}",
            ]
            if idea:
                block.append(f"  Proje: {idea}")
            if link:
                block.append(f"  Agent: {link}")
            if note and st in {"running", "starting", "scheduled", "waiting_window"}:
                block.append(f"  Son adım: {note}")
            elif item.get("morning_report_pending"):
                block.append(f"  Sabah Raporu: 🌅 Hazır (07:00'de iletilecek · /rapor {rid})")
            elif (item.get("stop_reason") or item.get("error_detail")) and st != "running":
                raw_outcome = item.get("stop_reason") or item.get("error_detail") or ""
                reason_short = " ".join(str(raw_outcome).split())[:150]
                block.append(f"  Sonuç: {reason_short}")
            lines.extend(block)

        lines.append(
            "\nPanel: /menu · Detay: /durum <run_id> · Temizlik: /temizle · Yeni: /curl"
        )
        await self.send_text(
            chat_id,
            "\n".join(lines),
            disable_preview=True,
            reply_markup={"inline_keyboard": [[
                {"text": "🎛️ Panel", "callback_data": "r:menu:-"},
                {"text": "🌙 Sessiz", "callback_data": "r:sessiz:-"},
            ]]},
        )

    async def _show_project_detail(self, chat_id: int, run_id: str) -> None:
        try:
            response = await self.wrapper.get(f"/v1/autopilot/runs/{run_id}")
        except httpx.HTTPError as exc:
            logger.warning("telegram_autopilot_detail_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Proje detayına ulaşılamadı.")
            return

        if response.status_code != 200:
            await self.send_text(chat_id, _autopilot_error_message(response))
            return

        data = response.json()
        st = str(data.get("status") or "")
        link = str(data.get("agent_url") or data.get("chat_id") or "")
        idea = " ".join(str(data.get("project_idea") or "").split())[:300]
        lines = _run_card(data, title=f"🛰️ OTOPİLOT KARTI · {data.get('run_id', run_id)}")
        if idea:
            lines.append(f"📝 Fikir: {idea}")
        if data.get("duration_hours"):
            window = f"⏳ Çalışma Penceresi: {data['duration_hours']:g} saat"
            if data.get("deadline_at"):
                window += f" · Bitiş: {str(data['deadline_at'])[:16].replace('T', ' ')} UTC"
            lines.append(window)
        if link:
            lines.append(f"🔗 Agent: {link}")
        if data.get("active_goal"):
            lines.append(f"• Aktif Hedef #{data.get('goal_cycle', 0)}: {data['active_goal']}")
        if data.get("last_note"):
            lines.append(f"• Son Not: {data['last_note']}")
        if data.get("stop_reason"):
            lines.append(f"• Sonuç/Neden: {str(data['stop_reason'])[:300]}")
        if data.get("error_detail"):
            lines.append(f"• Hata: {str(data['error_detail'])[:220]}")
        if data.get("evening_plan"):
            plan_txt = str(data["evening_plan"]).strip()
            if len(plan_txt) > 500:
                plan_txt = plan_txt[:497].rstrip() + "..."
            lines.append(f"\n🌆 Akşam Başlangıç Planı:\n{plan_txt}")
        if data.get("handoff_report"):
            rep_txt = str(data["handoff_report"]).strip()
            if len(rep_txt) > 1200:
                rep_txt = rep_txt[:1197].rstrip() + "...\n(Tamamı için: /rapor " + str(
                    data.get("run_id", run_id)
                ) + ")"
            lines.append(f"\n🌅 Sabah Teslim Özeti:\n{rep_txt}")
        elif data.get("memory_summary"):
            mem = str(data["memory_summary"]).strip()
            if len(mem) > 600:
                mem = mem[:597].rstrip() + "..."
            lines.append(f"\n🧠 Mimari Hafıza:\n{mem}")

        turns = data.get("turns") or []
        if turns:
            lines.append("\n📜 Son Turlar (ne oldu → ne istendi):")
            for t in turns[-4:]:
                if not isinstance(t, dict):
                    continue
                duration = t.get("duration_seconds") or 0
                # Tur süresini dakika olarak da yaz: "1650 sn" kimseye bir şey
                # anlatmıyordu, "27 dk" anlatıyor.
                dur_txt = (
                    f"{duration / 60:.0f} dk"
                    if isinstance(duration, (int, float)) and duration >= 90
                    else f"{duration} sn"
                )
                lines.append(
                    f"  - Tur {t.get('turn')}: [{t.get('phase')}] {dur_txt} · "
                    f"{t.get('tool_count')} araç ({t.get('bash_count')} bash, "
                    f"{t.get('error_tool_count')} hata)"
                )
                done_before = _first_lines(t.get("sent_to_agent"), 1, 120)
                if done_before:
                    lines.append(f"      ↳ istendi: {done_before}")
            # Son turun somut kanıtı: "gerçekten bir şey yapıldı mı" sorusunun
            # cevabı yalnız burada görünüyordu.
            last = turns[-1] if isinstance(turns[-1], dict) else {}
            evidence = _first_lines(last.get("sandbox_evidence"), 2, 160)
            if evidence:
                lines.append(f"\n🔬 Son tur kanıtı:\n{evidence}")

        await self.send_text(
            chat_id,
            "\n".join(lines),
            disable_preview=True,
            reply_markup=_run_keyboard(str(data.get("run_id") or run_id), st),
        )

    async def _show_project_report(self, chat_id: int, run_id: str) -> None:
        target_id = run_id.strip()
        if not target_id:
            try:
                list_resp = await self.wrapper.get("/v1/autopilot/runs")
            except httpx.HTTPError:
                await self.send_text(chat_id, "Proje listesine ulaşılamadı.")
                return
            if list_resp.status_code != 200:
                await self.send_text(chat_id, _autopilot_error_message(list_resp))
                return
            runs = list_resp.json().get("runs") or []
            if not runs:
                await self.send_text(chat_id, "Henüz kayıtlı bir otopilot projesi yok.")
                return
            target_id = str(runs[0].get("run_id") or "")

        try:
            response = await self.wrapper.get(f"/v1/autopilot/runs/{target_id}")
        except httpx.HTTPError:
            await self.send_text(chat_id, "Proje raporuna ulaşılamadı.")
            return
        if response.status_code != 200:
            await self.send_text(chat_id, _autopilot_error_message(response))
            return

        data = response.json()
        link = str(data.get("agent_url") or data.get("chat_id") or "")
        raw_st = str(data.get("status") or "")
        parts = [
            f"📑 Proje Raporu: {data.get('run_id', target_id)}",
            f"• Durum: {_STATUS_LABELS.get(raw_st, raw_st)}",
            f"• Agent: {link}",
        ]
        if data.get("evening_plan"):
            parts.append(f"\n🌆 Akşam Başlangıç Planı (Max):\n{str(data['evening_plan']).strip()}")
        if data.get("handoff_report"):
            parts.append(
                f"\n🌅 Sabah Teslim Raporu (Agent):\n{str(data['handoff_report']).strip()}"
            )
        elif not data.get("evening_plan"):
            parts.append("\nHenüz akşam planı veya sabah teslim özeti oluşmadı.")
        else:
            parts.append("\n⏳ Sabah teslim raporu geliştirme turları bittiğinde oluşacak.")

        keyboard: list[list[dict[str, str]]] = []
        if link.startswith("http"):
            keyboard.append([{"text": "🔗 Agent'ı Aç", "url": link}])
        keyboard.append(
            [
                {"text": "📊 Durum", "callback_data": f"r:durum:{target_id}"},
                {"text": "🎛️ Panel", "callback_data": "r:menu:-"},
            ]
        )
        await self.send_text(
            chat_id,
            "\n".join(parts),
            disable_preview=True,
            reply_markup={"inline_keyboard": keyboard},
        )

    async def _stop_project(self, chat_id: int, raw_arg: str) -> None:
        tokens = [t.strip() for t in raw_arg.split() if t.strip()]
        lowered_tokens = [t.lower() for t in tokens]
        if lowered_tokens and lowered_tokens[0] in {"hepsi", "tümü", "tumu", "all", "*"}:
            try:
                resp = await self.wrapper.post(
                    "/v1/autopilot/runs/stop-all",
                    json={"force": True},
                )
            except httpx.HTTPError as exc:
                logger.warning("telegram_autopilot_stop_all_failed", error_type=type(exc).__name__)
                await self.send_text(chat_id, "Toplu durdurma isteği gönderilemedi.")
                return
            if resp.status_code != 200:
                await self.send_text(chat_id, _autopilot_error_message(resp))
                return
            data = resp.json()
            cnt = data.get("stopped_count", 0)
            ids = data.get("stopped_run_ids") or []
            if not cnt:
                await self.send_text(chat_id, "ℹ️ Şu anda aktif veya bekleyen otopilot projesi yok.")
                return
            await self.send_text(
                chat_id,
                f"🛑 Toplam {cnt} aktif/bekleyen otopilot projesi anında durduruldu: "
                f"{', '.join(str(x) for x in ids)}\n"
                "(Kayıtları da tamamen silmek isterseniz /temizle yazabilirsiniz.)",
            )
            return

        force_stop = any(t in {"zorla", "force", "hemen", "acil"} for t in lowered_tokens)
        id_tokens = [
            orig
            for orig, low in zip(tokens, lowered_tokens, strict=False)
            if low not in {"zorla", "force", "hemen", "acil"}
        ]
        target_id = id_tokens[0] if id_tokens else ""

        if not target_id:
            try:
                list_resp = await self.wrapper.get("/v1/autopilot/runs")
            except httpx.HTTPError:
                await self.send_text(chat_id, "Çalışan projeler sorgulanamadı.")
                return
            if list_resp.status_code != 200:
                await self.send_text(chat_id, _autopilot_error_message(list_resp))
                return
            runs = list_resp.json().get("runs") or []
            active = [
                str(r.get("run_id"))
                for r in runs
                if isinstance(r, dict)
                and r.get("status") in {"starting", "waiting_window", "running"}
            ]
            if not active:
                await self.send_text(chat_id, "Şu anda çalışan bir otopilot projesi yok.")
                return
            if len(active) > 1:
                await self.send_text(
                    chat_id,
                    "Birden fazla aktif proje var; hangisini durduracağınızı belirtin "
                    "(veya tümünü kesmek için `/durdur hepsi` yazın):\n"
                    + "\n".join(f"• /durdur {rid}" for rid in active),
                )
                return
            target_id = active[0]

        stop_path = (
            f"/v1/autopilot/runs/{target_id}/stop?force=true"
            if force_stop
            else f"/v1/autopilot/runs/{target_id}/stop"
        )
        try:
            response = await self.wrapper.post(stop_path)
        except httpx.HTTPError as exc:
            logger.warning("telegram_autopilot_stop_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Durdurma isteği gönderilemedi.")
            return

        if response.status_code != 200:
            await self.send_text(chat_id, _autopilot_error_message(response))
            return

        if force_stop:
            await self.send_text(
                chat_id,
                f"🛑 {target_id} anında iptal edildi ve bağlantıları kapatıldı.",
            )
        else:
            await self.send_text(
                chat_id,
                f"🛑 {target_id} için durdurma işareti gönderildi. Mevcut adım tamamlandığında "
                "güvenli biçimde duracak (anında kesmek için: `/durdur zorla "
                f"{target_id}`).",
            )

    async def _clear_projects(
        self,
        chat_id: int,
        sess: _ChatAutopilotSession,
        raw_arg: str,
    ) -> None:
        cleaned = raw_arg.strip()
        lowered = cleaned.lower()
        include_active = True
        run_id: str | None = None

        if lowered in {"", "hepsi", "tümü", "tumu", "all", "*"}:
            include_active = True
        elif lowered in {"bitenler", "biten", "gecmis", "geçmiş", "done", "hatalilar"}:
            include_active = False
        else:
            run_id = cleaned.split()[0]

        # Yalnız genel temizlikte bekleyen yarım cURL/fikir oturumunu da sıfırla
        had_pending_session = sess.mode != "idle" or bool(sess.validated_curl)
        if run_id is None and include_active:
            sess.clear_pending()

        payload: dict[str, Any] = {"include_active": include_active}
        if run_id is not None:
            payload["run_id"] = run_id

        try:
            response = await self.wrapper.post("/v1/autopilot/runs/clear", json=payload)
        except httpx.HTTPError as exc:
            logger.warning("telegram_autopilot_clear_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Wrapper /v1/autopilot/runs/clear ucuna ulaşılamadı.")
            return

        if response.status_code != 200:
            await self.send_text(chat_id, _autopilot_error_message(response))
            return

        data = response.json()
        if run_id is not None and not data.get("found", True):
            await self.send_text(
                chat_id,
                f"⚠️ '{run_id}' ID'li bir otopilot kaydı bulunamadı (/projeler ile kontrol edin).",
            )
            return

        stopped_cnt = int(data.get("stopped_active") or 0)
        removed_cnt = int(data.get("removed_runs") or 0)
        remaining_cnt = int(data.get("remaining_runs") or 0)
        morning_cnt = int(data.get("cancelled_morning_reports") or 0)

        extra_bits: list[str] = []
        if stopped_cnt:
            extra_bits.append(f"{stopped_cnt} çalışan/bekleyen görev anında durduruldu")
        if morning_cnt:
            extra_bits.append(f"{morning_cnt} bekleyen sabah raporu iptal edildi")
        if had_pending_session and run_id is None and include_active:
            extra_bits.append("bekleyen cURL/proje girişi sıfırlandı")

        detail_line = (" (" + ", ".join(extra_bits) + ")") if extra_bits else ""
        await self.send_text(
            chat_id,
            f"🧹 Otopilot temizliği tamamlandı: {removed_cnt} proje kaydı silindi"
            f"{detail_line}.\n"
            f"• Kalan otopilot kaydı: {remaining_cnt}\n"
            "• 1. ana Max hesabı (hesap-1) korunmaya devam ediyor.",
        )

    async def ping(self, chat_id: int) -> None:
        try:
            response = await self.wrapper.get("/healthz")
        except httpx.HTTPError as exc:
            logger.warning("telegram_wrapper_health_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Wrapper health kontrolüne ulaşılamadı.")
            return
        await self.send_text(
            chat_id,
            f"Wrapper /healthz: HTTP {response.status_code}"
            + (" (hazır değil)" if response.status_code != 200 else " (çalışıyor)"),
        )

    def _history_for_prompt(self, chat_id: int) -> list[dict[str, str]]:
        items = self._history.get(chat_id) or []
        if not items:
            return []
        selected: list[dict[str, str]] = []
        total_chars = 0
        for msg in reversed(items[-_MAX_CHAT_HISTORY_MESSAGES:]):
            msg_len = len(msg.get("content") or "")
            if total_chars + msg_len > _MAX_CHAT_HISTORY_CHARS:
                break
            selected.append(msg)
            total_chars += msg_len
        selected.reverse()
        return selected

    def _record_history(self, chat_id: int, prompt: str, reply: str) -> None:
        if not prompt.strip() or not reply.strip():
            return
        hist = self._history.setdefault(chat_id, [])
        hist.append({"role": "user", "content": prompt[:4000]})
        hist.append({"role": "assistant", "content": reply[:4000]})
        if len(hist) > _MAX_CHAT_HISTORY_MESSAGES:
            del hist[:-_MAX_CHAT_HISTORY_MESSAGES]

    async def ask_wrapper(
        self,
        chat_id: int,
        prompt: str,
        *,
        model: str | None = None,
        system: str | None = None,
        use_history: bool = False,
        user_content: str | list[dict[str, Any]] | None = None,
    ) -> None:
        messages: list[dict[str, Any]] = []
        if system and system.strip():
            messages.append({"role": "system", "content": system.strip()})
        if use_history:
            messages.extend(self._history_for_prompt(chat_id))
        messages.append(
            {
                "role": "user",
                "content": user_content if user_content is not None else prompt,
            }
        )
        payload = {
            "model": model or self.settings.telegram_model,
            "messages": messages,
            "stream": False,
        }
        try:
            response = await self.wrapper.post("/v1/chat/completions", json=payload)
        except httpx.TimeoutException:
            await self.send_text(
                chat_id, "Wrapper yanıtı zaman aşımına uğradı; sonra tekrar deneyin."
            )
            return
        except httpx.HTTPError as exc:
            logger.warning("telegram_wrapper_request_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Wrapper'a ulaşılamadı; bağlantıyı kontrol edin.")
            return

        if response.status_code != 200:
            # Kullanıcıya "upstream_failure" gibi anlamsız bir kod yerine
            # ne olduğunu ve ne yapılacağını tek bakışta söyle.
            code = wrapper_error_code(response)
            await self.send_text(
                chat_id,
                format_failure(response.status_code, code or None),
            )
            return

        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            await self.send_text(chat_id, "Wrapper 200 döndü ama OpenAI yanıtı okunamadı.")
            return
        if not isinstance(content, str):
            await self.send_text(chat_id, "Wrapper metin yerine beklenmeyen içerik döndürdü.")
            return
        if use_history and user_content is None:
            self._record_history(chat_id, prompt, content)
        await self.send_text(chat_id, content)

    async def _handle_read_url_command(self, chat_id: int, arg: str) -> None:
        """`/oku <url> [soru]`: SSRF korumalı web sayfası okuyucu + özet/soru-cevap."""
        tokens = arg.strip().split(maxsplit=1)
        if not tokens or not tokens[0]:
            await self.send_text(
                chat_id,
                "Kullanım: /oku <https://adres> [isteğe bağlı soru]\n"
                "Örnek: /oku https://github.com/fastapi/fastapi Ana yenilikler neler?",
            )
            return
        url = tokens[0].strip()
        question = (
            tokens[1].strip()
            if len(tokens) > 1 and tokens[1].strip()
            else "Bu sayfanın ana fikrini ve önemli noktalarını kısa, net Türkçe maddelerle özetle."
        )
        try:
            page = await fetch_url_text(url)
        except UrlReadError as exc:
            await self.send_text(chat_id, f"⚠️ Sayfa okunamadı: {exc}")
            return

        header = f"Başlık: {page.title}\n" if page.title else ""
        trunc = "\n[Not: uzun sayfa kısaltıldı]" if page.truncated else ""
        prompt = (
            f"Kaynak URL: {page.url}\n{header}\n"
            f"İstek: {question}\n\n"
            f"--- SAYFA İÇERİĞİ ---\n{page.text}{trunc}"
        )
        await self.ask_wrapper(
            chat_id,
            prompt,
            model="deep" if len(page.text) > 6000 else "fast",
            system=(
                "Yalnız aşağıda verilen sayfa içeriğine dayanarak yanıt ver; "
                "sayfada olmayan bilgi uydurma."
            ),
        )

    async def _handle_notes_command(self, chat_id: int, arg: str) -> None:
        """`/not`: kişisel bilgi/not kasası yönetimi ve notlar üzerinden soru-cevap."""
        tokens = arg.strip().split(maxsplit=1)
        sub = tokens[0].lower() if tokens else "liste"
        rest = tokens[1].strip() if len(tokens) > 1 else ""

        if sub in {"liste", "list"}:
            notes = self.notes.list_notes(chat_id)
            notes_markup = {
                "inline_keyboard": [
                    [
                        {"text": "🔄 Yenile", "callback_data": "r:not:-"},
                        {"text": "🏠 Komuta Kartı", "callback_data": "r:depo:-"},
                    ]
                ]
            }
            if not notes:
                await self.send_text(
                    chat_id,
                    "📒 Henüz kayıtlı not yok.\n"
                    "Komutlar: /not ekle <metin> · /not ara <kelime> · "
                    "/not sor <soru> · /not sil <no|hepsi>",
                    reply_markup=notes_markup,
                )
                return
            lines = [f"📒 Kişisel Not Kasası ({len(notes)} kayıt):"]
            for idx, item in enumerate(notes, start=1):
                lines.append(f"{idx}. {item.text} ({item.created_at})")
            lines.append(
                "\nKomutlar: /not ekle <metin> · /not ara <kelime> · "
                "/not sor <soru> · /not sil <no|hepsi>"
            )
            await self.send_text(chat_id, "\n".join(lines), reply_markup=notes_markup)
            return

        if sub in {"ekle", "add"}:
            ok, msg = self.notes.add_note(chat_id, rest)
            if ok:
                count = len(self.notes.list_notes(chat_id))
                await self.send_text(
                    chat_id, f"📝 Not kaydedildi (#{count}): {msg}"
                )
            else:
                await self.send_text(chat_id, msg)
            return

        if sub in {"ara", "search", "bul"}:
            matches = self.notes.search_notes(chat_id, rest)
            if not matches:
                await self.send_text(chat_id, "🔎 Eşleşen not bulunamadı.")
                return
            lines = [f"🔎 Bulunan notlar ({len(matches)}):"]
            for idx, item in matches[:15]:
                lines.append(f"{idx}. {item.text}")
            await self.send_text(chat_id, "\n".join(lines))
            return

        if sub in {"sor", "ask"}:
            if not rest:
                await self.send_text(chat_id, "Kullanım: /not sor <sorunuz>")
                return
            context = self.notes.build_qa_context(chat_id)
            if not context:
                await self.send_text(
                    chat_id, "Önce /not ekle <metin> ile en az bir not ekleyin."
                )
                return
            prompt = f"Soru: {rest}\n\n--- KAYITLI NOTLARIM ---\n{context}"
            await self.ask_wrapper(
                chat_id,
                prompt,
                model="fast",
                system=(
                    "Yalnız kullanıcının aşağıda verdiği kayıtlı notlara dayanarak "
                    "kısa ve net yanıt ver; notlarda yoksa açıkça belirt."
                ),
            )
            return

        if sub in {"sil", "del", "remove"}:
            _ok, msg = self.notes.remove_note(chat_id, rest)
            await self.send_text(chat_id, msg)
            return

        # `/not <doğrudan metin>` yazılırsa hızlıca not ekle
        ok, msg = self.notes.add_note(chat_id, arg)
        if ok:
            count = len(self.notes.list_notes(chat_id))
            await self.send_text(chat_id, f"📝 Not kaydedildi (#{count}): {msg}")
        else:
            await self.send_text(chat_id, msg)

    async def _handle_briefing_command(self, chat_id: int, arg: str) -> None:
        """`/takip`: sabah/akşam otomatik `/web` brifingi yönetimi."""
        tokens = arg.strip().split(maxsplit=1)
        sub = tokens[0].lower() if tokens else "liste"
        rest = tokens[1].strip() if len(tokens) > 1 else ""

        if sub in {"liste", "list", "durum"}:
            cfg = self.briefings.get(chat_id)
            times_txt = ", ".join(cfg.times) if cfg.times else "kapalı"
            lines = [
                f"🗞️ Otomatik /web Brifingi (TR saati: {times_txt})",
            ]
            if not cfg.topics:
                lines.append("• Henüz takip konusu yok.")
            else:
                for idx, topic in enumerate(cfg.topics, start=1):
                    lines.append(f"{idx}. {topic}")
            lines.append(
                "\nKomutlar: /takip ekle <konu> · /takip sil <no|hepsi> · "
                "/takip saat 09:00,20:00 · /takip simdi"
            )
            await self.send_text(
                chat_id,
                "\n".join(lines),
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "⚡ Şimdi Brifing", "callback_data": "r:takip_simdi:-"},
                            {"text": "🔄 Yenile", "callback_data": "r:takip:-"},
                        ],
                        [
                            {"text": "🏠 Komuta Kartı", "callback_data": "r:depo:-"},
                        ],
                    ]
                },
            )
            return

        if sub in {"ekle", "add"}:
            ok, msg = self.briefings.add_topic(chat_id, rest)
            if ok:
                cfg = self.briefings.get(chat_id)
                times_txt = ", ".join(cfg.times) if cfg.times else "kapalı"
                await self.send_text(
                    chat_id,
                    f"✅ Takip konusu eklendi: {msg}\n"
                    f"Toplam: {len(cfg.topics)} · Saatler (TR): {times_txt}",
                )
            else:
                await self.send_text(chat_id, msg)
            return

        if sub in {"sil", "kaldir", "kaldır", "del", "remove"}:
            _ok, msg = self.briefings.remove_topic(chat_id, rest)
            await self.send_text(chat_id, msg)
            return

        if sub in {"saat", "saatler", "zaman", "time"}:
            if not rest:
                await self.send_text(
                    chat_id,
                    "Kullanım: /takip saat 09:00,20:00 veya /takip saat kapali",
                )
                return
            try:
                parsed = self.briefings.set_times(chat_id, rest)
            except ValueError as exc:
                await self.send_text(chat_id, str(exc))
                return
            if parsed:
                await self.send_text(
                    chat_id, f"⏰ Brifing saatleri (TR) güncellendi: {', '.join(parsed)}"
                )
            else:
                await self.send_text(chat_id, "⏸️ Otomatik brifing zamanlaması kapatıldı.")
            return

        if sub in {"simdi", "şimdi", "calistir", "çalıştır", "now"}:
            cfg = self.briefings.get(chat_id)
            if not cfg.topics:
                await self.send_text(
                    chat_id,
                    "Önce /takip ekle <konu> ile en az bir konu ekleyin.",
                )
                return
            prompt = self.briefings.build_briefing_prompt(cfg.topics, label="Anlık")
            await self.ask_wrapper(chat_id, prompt, model="web")
            return

        # Kullanıcı `/takip <konu>` gibi kısaca yazdıysa doğrudan ekleme say.
        ok, msg = self.briefings.add_topic(chat_id, arg)
        if ok:
            await self.send_text(chat_id, f"✅ Takip konusu eklendi: {msg}")
        else:
            await self.send_text(chat_id, msg)

    async def maybe_run_due_briefings(self, now: datetime | None = None) -> int:
        """Zamanı gelen otomatik `/web` brifinglerini çalıştırır."""
        due = self.briefings.due_chats(now=now)
        sent_count = 0
        for chat_id, hhmm, topics in due:
            if not self._chat_allowed(chat_id):
                continue
            prompt = self.briefings.build_briefing_prompt(topics, label=f"{hhmm} TR")
            await self.ask_wrapper(chat_id, prompt, model="web")
            sent_count += 1
        return sent_count

    async def configure_polling(self) -> None:
        """Webhook çakışmasını kaldır ve güvenli komut menüsünü Telegram'a yaz."""
        webhook = await self.telegram.post(
            f"{self.telegram_api_url}/deleteWebhook",
            json={"drop_pending_updates": False},
        )
        try:
            webhook_data = webhook.json()
        except ValueError as exc:
            raise RuntimeError("Telegram deleteWebhook response is not JSON") from exc
        if webhook.status_code >= 400 or not isinstance(webhook_data, dict) or not webhook_data.get(
            "ok"
        ):
            raise RuntimeError("Telegram webhook could not be disabled")

        menu = await self.telegram.post(
            f"{self.telegram_api_url}/setMyCommands",
            json={"commands": list(_TELEGRAM_COMMAND_MENU)},
        )
        try:
            menu_data = menu.json()
        except ValueError:
            menu_data = None
        if menu.status_code >= 400 or not isinstance(menu_data, dict) or not menu_data.get("ok"):
            # Menü yardımcıdır; başarısızlığı mesaj alımını durdurmamalı.
            logger.warning("telegram_command_menu_rejected", status_code=menu.status_code)
        else:
            logger.info("telegram_command_menu_configured", commands=len(_TELEGRAM_COMMAND_MENU))

    async def poll_once(self, offset: int | None) -> int | None:
        payload: dict[str, Any] = {
            "timeout": self.settings.telegram_poll_timeout,
            # Butonlar (inline keyboard) `callback_query` güncellemesiyle gelir;
            # listede olmazsa Telegram bu güncellemeleri hiç göndermez.
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        response = await self.telegram.post(
            f"{self.telegram_api_url}/getUpdates", json=payload
        )
        if response.status_code >= 400:
            # 429 gövdesinde `{"parameters": {"retry_after": N}}` gelir; bu değer
            # Telegram'ın kendi talebidir ve jitter'dan önce gelir.
            retry_after: float | None = None
            with contextlib.suppress(ValueError):
                body = response.json()
                if isinstance(body, dict):
                    params = body.get("parameters")
                    if isinstance(params, dict) and params.get("retry_after") is not None:
                        retry_after = min(
                            float(params["retry_after"]), _POLL_RETRY_AFTER_MAX
                        )
            raise TelegramPollRejected(response.status_code, retry_after)
        data = response.json()
        if not isinstance(data, dict) or not data.get("ok"):
            logger.warning("telegram_poll_api_error")
            raise RuntimeError("Telegram getUpdates API error")
        updates = data.get("result") or []
        if not isinstance(updates, list):
            return offset
        for update in updates:
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                offset = update_id + 1
            message = update.get("message")
            if isinstance(message, dict):
                try:
                    await self.handle_message(message)
                except Exception as exc:  # bir mesaj polling döngüsünü öldürmesin
                    logger.warning("telegram_message_failed", error_type=type(exc).__name__)
            callback = update.get("callback_query")
            if isinstance(callback, dict):
                try:
                    await self.handle_callback_query(callback)
                except Exception as exc:
                    logger.warning(
                        "telegram_callback_failed", error_type=type(exc).__name__
                    )
        return offset

    def _retry_delay(self, attempt: int, retry_after: float | None = None) -> float:
        """Bir sonraki yeniden denemeye kadar beklenecek süre (saniye).

        Telegram'ın gönderdiği `retry_after` bağlayıcıdır; yoksa tam jitter'lı
        üstel geri çekilme uygulanır. Her iki durumda da `_POLL_MIN_DELAY`
        tabanının altına inilmez: aksi halde kalıcı bir hata (ör. iptal edilmiş
        token) saniyede onlarca isteğe dönüşen sıkı bir döngü yaratır.
        """
        if retry_after and retry_after > 0:
            return max(_POLL_MIN_DELAY, min(retry_after, _POLL_RETRY_AFTER_MAX))
        jittered = full_jitter_delay(attempt, _POLL_BASE_DELAY, _POLL_MAX_DELAY)
        return max(_POLL_MIN_DELAY, jittered)

    async def _start_polling(self) -> None:
        """Webhook'u kapatıp long-polling'i hazırlar; başarısızlıkta geri çekilir."""
        attempt = 0
        while True:
            try:
                await self.configure_polling()
            except asyncio.CancelledError:
                raise
            except TelegramPollRejected as exc:
                attempt += 1
                delay = self._retry_delay(attempt, exc.retry_after)
                logger.error(
                    "telegram_configuration_rejected",
                    status_code=exc.status_code,
                    attempt=attempt,
                    retry_in_seconds=round(delay, 2),
                )
                await asyncio.sleep(delay)
            except Exception as exc:
                attempt += 1
                delay = self._retry_delay(attempt)
                logger.warning(
                    "telegram_configuration_retry",
                    error_type=type(exc).__name__,
                    attempt=attempt,
                    retry_in_seconds=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue
            if attempt:
                logger.info("telegram_configuration_recovered", attempts=attempt)
            return

    async def run(self) -> None:
        """Long-polling ana döngüsü.

        Sözleşme: döngü **asla kendiliğinden ölmez**. Ağ kesintisi, 429, 5xx
        veya tek bir bozuk mesaj botu düşürmez; hata tipli ise geri çekilme
        üstel büyür (tavan `_POLL_MAX_DELAY`), ilk başarıda sıfırlanır ve
        `telegram_poll_recovered` loglanır. Kalıcı kimlik hataları (401/403/404)
        `error` seviyesinde görünür olur ki operatör token'ı yenilesin.
        """
        await self._start_polling()
        logger.info(
            "telegram_bot_started",
            model=self.settings.telegram_model,
            allowlist_configured=bool(self.settings.allowed_chat_ids),
            transport="long_polling",
        )
        # Yan menüdeki komut listesini kaydet: kullanıcı ezberlemek zorunda kalmasın.
        await self.sync_command_menu()
        offset: int | None = None
        attempt = 0
        while True:
            try:
                offset = await self.poll_once(offset)
                await self.maybe_run_due_briefings()
            except asyncio.CancelledError:
                raise
            except TelegramPollRejected as exc:
                attempt += 1
                delay = self._retry_delay(attempt, exc.retry_after)
                # Kalıcı red (token iptali) kendini düzeltmez: `error` seviyesi.
                log = logger.error if exc.permanent else logger.warning
                log(
                    "telegram_poll_rejected",
                    status_code=exc.status_code,
                    attempt=attempt,
                    permanent=exc.permanent,
                    retry_in_seconds=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue
            except Exception as exc:
                attempt += 1
                delay = self._retry_delay(attempt)
                # httpx hata metni token içeren Telegram URL'sini taşıyabilir;
                # yalnız sınıf adını logla.
                logger.warning(
                    "telegram_poll_failed",
                    error_type=type(exc).__name__,
                    attempt=attempt,
                    retry_in_seconds=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue
            if attempt:
                logger.info("telegram_poll_recovered", failed_attempts=attempt)
            attempt = 0


async def run_from_settings(settings: TelegramSettings) -> None:
    timeout = httpx.Timeout(settings.telegram_request_timeout, connect=10.0)
    async with (
        httpx.AsyncClient(
            base_url=settings.wrapper_base_url,
            headers={
                "Authorization": f"Bearer {settings.wrapper_api_key.strip()}",
                # İstek sırasında kaynağın loglarda görünmesi için (yetki vermez).
                SOURCE_HEADER: "telegram",
            },
            timeout=timeout,
        ) as wrapper,
        httpx.AsyncClient(timeout=timeout) as telegram,
    ):
        await TelegramBot(settings, telegram, wrapper).run()


def main() -> None:
    configure_logging("INFO", True)
    try:
        settings = TelegramSettings()
    except ValueError:
        raise SystemExit("Telegram ayarları geçersiz; env değerlerini kontrol edin.") from None
    missing = settings.missing_secrets()
    if missing:
        raise SystemExit("Eksik Telegram env: " + ", ".join(missing))
    try:
        asyncio.run(run_from_settings(settings))
    except KeyboardInterrupt:
        logger.info("telegram_bot_stopped")


if __name__ == "__main__":
    main()
