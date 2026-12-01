"""Kendi kendine yürüyen proje orkestratörü (`AutopilotOrchestrator`).

Akış:
1. Başlangıçta **iki Google hesabının ayrı olduğunu** doğrular (Agent oturumu ile
   `max` oturumu aynı JWT `sub` kimliğini taşıyorsa çalışmayı reddeder).
2. Agent Mode sohbetine bağlanır (`GET /api/chat/{id}?recoverRun=false`), yarım
   kalan bir ajan çalışması varsa bitmesini bekler.
3. Durumsuz `max` moduna proje fikrini vererek 1. tur başlangıç talimatını üretir,
   Agent'a gönderir (`POST /api/chat/{id}/input`) ve akışı (`GET /events`) izler.
4. Her tur sonunda Agent'ın hem metnini hem de **gerçek sandbox araç/komut kanıtını**
   çıkarır; durumsuz `max`'a güncellenmiş hafıza defteriyle birlikte sunar.
5. `max` `<DURUM>TAMAMLANDI</DURUM>` verene, `TAKILDI` diyene veya `max_turns`
   tavanına ulaşana dek doğal rastgele aralıklarla (`5–10 sn`) projeyi yürütür.
6. Her adımı gizli değer içermeyen bir JSON durum dosyasına (`checkpoint`) yazar;
   böylece süreç izlenebilir ve kesilirse kaldığı hafızadan devam ettirilebilir.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from app.autopilot.agent_client import AgentSessionClient, DeltaCallback
from app.autopilot.events_parser import AgentMessage, format_sandbox_evidence
from app.autopilot.local_engine import LocalDecisionEngine
from app.autopilot.max_bridge import MaxBridge, MaxBridgeError
from app.autopilot.prompts import (
    AGENT_FOLLOWUP_NO_ASK_GUARDRAIL,
    AGENT_MORNING_HANDOFF_PROMPT,
    AGENT_OPERATING_GUARDRAILS,
    MAX_SYSTEM_PROMPT,
    MaxDecision,
    TurnDigest,
    build_early_exit_fallback_instruction,
    build_kickoff_user_prompt,
    build_turn_user_prompt,
    compute_min_turns_before_completion,
    parse_max_decision,
    similarity_ratio,
)
from app.core.logging import get_logger
from app.services.alerting import (
    AUTOPILOT_CRITICAL_LABEL,
    AUTOPILOT_PROGRESS_LABEL,
    TelegramAlerter,
)
from app.upstream.client import error_excerpt
from app.upstream.exceptions import (
    RecaptchaRejected,
    UpstreamAuthRejected,
    UpstreamException,
    UpstreamNetworkError,
    UpstreamProtocolError,
    UpstreamQuotaExceeded,
    UpstreamTimeout,
)
from app.utils.ids import random_suffix

logger = get_logger(__name__)

#: Türkiye kalıcı saat dilimi (UTC+3; slim konteynerlerde tzdata paketi gerektirmez).
TR_TZ = timezone(timedelta(hours=3), name="TRT")


def turn_ceiling_for_duration(
    work_duration_seconds: float | None,
    *,
    base: int | None = None,
) -> int:
    """Duvar saati bütçesine yetecek tur frenini hesaplar.

    Tur sayısı hiçbir zaman teslim hedefi değildir; ama bütçe 24 saatten uzunsa
    frenin 240'ta kalması, süre dolmadan koşuyu "tur sınırı" ile durdurur ve
    kullanıcının istediği derinliği sessizce keser. Fren bütçeyle birlikte
    büyür, yine de kaçak döngüye karşı sert bir üst sınırda kalır.
    """
    base_turns = MAX_AUTOPILOT_TURNS if base is None else base
    if work_duration_seconds is None:
        return base_turns
    hours = max(0.0, float(work_duration_seconds)) / 3600.0
    scaled = int(hours * TURNS_PER_HOUR_CEILING) + base_turns
    return max(base_turns, min(MAX_AUTOPILOT_TURNS_HARD_CAP, scaled))


def is_in_night_window(
    now: datetime,
    *,
    start_hour: int = 22,
    end_hour: int = 7,
) -> bool:
    """Verilen zamanın Türkiye saatine göre çalışma penceresinde olup olmadığını döner."""
    local = now.astimezone(TR_TZ)
    if start_hour == end_hour:
        return True
    if start_hour > end_hour:
        # Gece yarısını aşan pencere: ör. 22:00 -> 07:00
        return local.hour >= start_hour or local.hour < end_hour
    return start_hour <= local.hour < end_hour


def seconds_until_window_opens(
    now: datetime,
    *,
    start_hour: int = 22,
    end_hour: int = 7,
) -> float:
    """Pencere kapalıysa bir sonraki açılışa (`start_hour:00:00` TR) kalan saniye."""
    if is_in_night_window(now, start_hour=start_hour, end_hour=end_hour):
        return 0.0
    local = now.astimezone(TR_TZ)
    target = local.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return max(0.0, (target - local).total_seconds())


def seconds_until_morning_hour(
    now: datetime,
    *,
    night_start_hour: int = 22,
    morning_hour: int = 7,
) -> float:
    """Gece penceresi içindeysek sabah `morning_hour:00` TR'ye kalan saniye; gündüzse 0."""
    if not is_in_night_window(now, start_hour=night_start_hour, end_hour=morning_hour):
        return 0.0
    local = now.astimezone(TR_TZ)
    target = local.replace(hour=morning_hour, minute=0, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return max(0.0, (target - local).total_seconds())


def split_notification_chunks(
    text: str,
    *,
    limit: int = 3500,
    max_chars: int = 10500,
) -> list[str]:
    """Telegram'ın 4096 karakter sınırına takılmaması için uzun raporları böler."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 24].rstrip() + "\n\n… (rapor kısaltıldı)"
    chunks: list[str] = []
    rem = cleaned
    while len(rem) > limit:
        cut = rem.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = limit
        chunks.append(rem[:cut].rstrip())
        rem = rem[cut:].lstrip()
    if rem:
        chunks.append(rem)
    return chunks


class SameAccountError(ValueError):
    """Agent cURL'ü ile `max` cURL'ü aynı Google hesabına ait olduğunda fırlatılır."""


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


#: Aşama anahtarı → raporda kullanılan kısa etiket.
_PHASE_SHORT: dict[str, str] = {
    "1_VIZYON_VE_CEKIRDEK": "vizyon",
    "2_YARATICI_DERINLIK": "derinlik",
    "3_DENEYIM_VE_CILA": "cila",
    "4_DOGRULAMA_VE_SUNUCU": "doğrulama",
    "5_KABUL": "kabul",
}
#: Aşamaların raporda okunur adları (Telegram etiketleriyle aynı ruh).
_PHASE_LABEL: dict[str, str] = {
    "1_VIZYON_VE_CEKIRDEK": "🧭 Vizyon & çekirdek",
    "2_YARATICI_DERINLIK": "🎨 Yaratıcı derinlik",
    "3_DENEYIM_VE_CILA": "✨ Deneyim & cila",
    "4_DOGRULAMA_VE_SUNUCU": "🧪 Doğrulama & sunucu",
    "5_KABUL": "🏁 Kabul",
}


def _phase_short(phase: str) -> str:
    """Aşama anahtarını rapor için kısa ve okunur biçime çevirir."""
    key = (phase or "").strip()
    return _PHASE_SHORT.get(key) or _summarize_one_line(key, 24) or "?"


def _clamp_report(text: str, *, limit: int | None = None) -> str:
    """Teslim raporunu tek mesaja sığdırır; kuyruğu sessizce kesmez, işaretler.

    Kullanıcı sözleşmesi: "tek uzun mesaj olsun, önemli noktalar kalsın, gereksiz
    uzamasın". Sınır aşılırsa son satırlar atılır ve bunun görünür bir notu
    eklenir (sessiz veri kaybı yok).
    """
    body = (text or "").strip()
    cap = max(1000, int(limit if limit is not None else REPORT_MAX_CHARS))
    if len(body) <= cap:
        return body
    note = "\n… (rapor kısaltıldı; ayrıntı için /durum ve /rapor)"
    keep = cap - len(note)
    trimmed = body[:keep].rstrip()
    cut = trimmed.rfind("\n")
    if cut > keep // 2:
        trimmed = trimmed[:cut]
    return f"{trimmed}{note}"


def _summarize_one_line(text: str, limit: int = 160) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


#: Tür sürekliliği ayarlarının **tek kaynağı**. Aynı sayılar daha önce
#: orkestratörde, HTTP isteğinde, CLI'da ve Telegram'da ayrı ayrı duruyordu;
#: biri değişince diğerleri sessizce eski değerde kalıyordu.
#:
#: Zamanlama felsefesi: `max` çağrıları arasındaki **nazik aralık tele giden
#: yolda** (`RequestQueue`, `REQUEST_GAP_*`) uygulanır. Orkestratörün kendi tur
#: aralığı bu yüzden küçüktür; ikisi birlikte eskiden tur başına ~45 sn saf
#: bekleme üretiyordu (ölçüm: docs/DENGE_VE_3_HESAP_ANALIZ.md §2.2).

def _flat(text: str) -> str:
    return " ".join((text or "").replace("\u0130", "i").replace("\u0131", "i").lower().split())


def _tool_evidence_text(reply: Any) -> str:
    """Araç kayıtlarının doğrulama izi (şablon metni değil, gerçek çıktı).

    `format_sandbox_evidence()` bilinçli olarak "test çalıştırdığını iddia
    ediyorsa..." gibi uyarı cümleleri içerir; o metni kanıt saymak ajanın hiç
    araç çalıştırmadığı turu bile "doğrulandı" gösteriyordu. Burada yalnız araç
    alanları (komut özeti, çıktı önizlemesi, çıkış kodu) okunur.
    """
    chunks: list[str] = []
    for tool in getattr(reply, "tools", []) or []:
        parts = [
            str(getattr(tool, "tool_name", "") or ""),
            str(getattr(tool, "summary", "") or ""),
            str(getattr(tool, "status", "") or ""),
            str(getattr(tool, "stdout_preview", "") or ""),
            str(getattr(tool, "stderr_preview", "") or ""),
        ]
        exit_code = getattr(tool, "exit_code", None)
        if exit_code is not None:
            parts.append(f"exit_code={exit_code}")
        chunks.append(" ".join(part for part in parts if part))
    return "\n".join(chunks)


def _evidence_fingerprint(reply: Any) -> tuple[int, str]:
    """Tur içi ilerleme ölçütü: araç sayısı + araç kanıt metni."""
    return (len(getattr(reply, "tools", []) or []), _tool_evidence_text(reply))


def _has_verification_evidence(evidence: str) -> bool:
    """Doğrulama izi var mı (test çıktısı, HTTP kodu, sunucu satırı)?"""
    haystack = _flat(evidence)
    return any(marker in haystack for marker in MICRO_TURN_VERIFICATION_MARKERS)


def is_micro_turn(reply: Any, *, elapsed: float) -> tuple[bool, str]:
    """Ajan turu "tek küçük adım"da mı kapandı? (tur sayılmaması için)

    Ölçüt kasıtlı olarak **kanıt** temelli: kısa süren ama test/HTTP çıktısı
    üreten bir tur gerçek iştir. Buna karşılık araç çağırmadan, doğrulama
    üretmeden kapanan ya da tek araçla "sırada şu var" diyen tur mikro turdur.
    """
    text = (reply.text or "").strip() if getattr(reply, "text", "") else ""
    tools = len(getattr(reply, "tools", []) or [])
    # Doğrulama **araç** ister: yalnız metinde "test geçti / 200 döndü" yazması
    # kanıt değildir (ajan hiç çalışmamış olabilir). Araç varsa metin de sayılır,
    # çünkü ajan çıktıyı özete taşır.
    verified = tools > 0 and _has_verification_evidence(
        f"{text}\n{_tool_evidence_text(reply)}"
    )

    if tools == 0 and not verified:
        return True, "hiç araç çalıştırmadı, doğrulama yok"
    if (
        tools < MICRO_TURN_MIN_TOOL_CALLS
        and not verified
        and len(text) < MICRO_TURN_MIN_REPLY_CHARS
    ):
        return True, "tek araç, doğrulama yok"
    if elapsed < MICRO_TURN_MIN_SECONDS and not verified:
        return True, f"tur {elapsed / 60:.0f} dk sürdü, doğrulama yok"
    return False, ""


def build_continuation_nudge(
    *, reason: str, attempt: int, limit: int
) -> str:
    """Aynı tur içinde ajana gönderilen **kısa** "durma, sürdür" mesajı.

    Yeni tur değildir: tur numarası artmaz, geçmiş şişmez. Talimat **tekrar
    edilmez** — Agent aynı sohbette duruyor ve orijinal iş paketini zaten
    görüyor. Uzun talimatı her dürtmede yinelemek tur başına ~1.900 karakter
    boşa token demekti (ölçüm: docs/AUTOPILOT.md §1.5.5).
    """
    return "\n".join(
        [
            "⏱️ AYNI TURDA DEVAM — tur sayılmadı, görev aynı.",
            f"Tur erken kapandı: {reason}.",
            "Şimdi: kalan maddeleri sırayla bitir, en az bir doğrulama komutu "
            "(test/build/sunucu isteği) çalıştır ve çıktısını göster. "
            "Madde listesi bitmeden yanıt verme.",
            f"(Devam {attempt}/{limit})",
        ]
    )


def merge_agent_replies(first: AgentMessage, second: AgentMessage) -> AgentMessage:
    """Aynı turda birleşen iki ajana ait yanıtı tek kayda indirger."""
    first_text = getattr(first, "text", "") or ""
    second_text = getattr(second, "text", "") or ""
    text = "\n\n".join(part for part in (first_text, second_text) if part)
    return AgentMessage(
        id=getattr(second, "id", "") or getattr(first, "id", ""),
        role=getattr(second, "role", "") or getattr(first, "role", "") or "assistant",
        text=text,
        pending=bool(getattr(second, "pending", False)),
        requires_review=bool(getattr(second, "requires_review", False)),
        manifest_node_id=getattr(second, "manifest_node_id", None)
        or getattr(first, "manifest_node_id", None),
        started_at=getattr(first, "started_at", None),
        completed_at=getattr(second, "completed_at", None)
        or getattr(first, "completed_at", None),
        tools=[
            *(getattr(first, "tools", []) or []),
            *(getattr(second, "tools", []) or []),
        ],
    )

TURN_GAP_MIN_SECONDS = 0.0
TURN_GAP_MAX_SECONDS = 3.0
#: Mikro tur eşiği. Kullanıcı şikâyeti (2026-12): "sistem 3-5 dakikalık işi 20
#: mesaja bölüyor, her tur tek küçük adım". Ajan turu bu eşiklerin altında
#: kapanırsa **tur sayılmaz**: talimat aynı tur içinde sürdürülür.
MICRO_TURN_MIN_TOOL_CALLS = 2
#: Bir tur "iş paketi" sayılır: 10 dakikanın altında kapanan ve hiç doğrulama
#: üretmeyen tur mikro turdur. Kullanıcı beklentisi: 1-2 saatlik tek çalışma
#: normaldir; bu yüzden eşik dakikalar değil **on dakika** ölçeğindedir.
MICRO_TURN_MIN_SECONDS = 600.0
MICRO_TURN_MIN_REPLY_CHARS = 600
#: Bir turda en fazla kaç kez "aynı turda devam" gönderilir (sonsuz döngü freni).
MICRO_TURN_MAX_CONTINUATIONS = 4
#: Doğrulama kanıtı sayılan işaretler. Varsa tur **gerçek iş** yapmış demektir;
#: kısa sürmüş olsa bile mikro tur sayılmaz.
MICRO_TURN_VERIFICATION_MARKERS: tuple[str, ...] = (
    "exit_code", "exit code", "passed", "geçti", "gecdi", "failed", "hata",
    "200", "201", "204", "404", "500", "test", "pytest", "npm run", "npm test",
    "uvicorn", "curl", "http://", "https://", "localhost", "0.0.0.0", "sunucu",
)
#: Otomatik projeler artık 7–10 kısa turu teslim hedefi saymaz. 24 başlangıç
#: zarfı ve dinamik uzatma, uzun Agent çalışmalarının yarım kesilmesini önler.
DEFAULT_AUTOPILOT_MAX_TURNS = 24
#: Kullanıcının tek seferde seçebileceği başlangıç zarfı. Otomatik uzatma bu
#: değerin ötesine geçebilir; bu sayı teslim/çalışma tavanı değildir.
MAX_CONFIGURED_AUTOPILOT_TURNS = 60
#: Kaçak bir döngüye karşı son acil fren (varsayılan / 24 saatlik bütçe için).
#: Normal bitiş bu sayıya değil kabul kanıtına bağlıdır; tavana gelirse durum
#: kalıcı ve /devam ile sürdürülebilirdir. Daha uzun bütçelerde fren büyür:
#: `turn_ceiling_for_duration()`.
MAX_AUTOPILOT_TURNS = 240
#: Uzun bütçede **her saat** için ayrılan emniyet turu. Ölçüm: bir Agent turu
#: (talimat + sandbox çalışması + Max değerlendirmesi) ~40–60 dk sürebiliyor;
#: saatte 2 tur ayırmak 168 saatlik bütçede %50 pay bırakır ve tur freninin
#: süreden önce dolmasını engeller.
TURNS_PER_HOUR_CEILING = 2
#: Bütçeden bağımsız üst sınır: 7 günlük bütçede bile fren bu sayıyı aşmaz.
MAX_AUTOPILOT_TURNS_HARD_CAP = 1000
AUTO_PLAN_MIN_TURNS = 12
#: `max` 429 / geçici yoğunluk verdiğinde kademeli dinlenme (sn). İlk basamaklar
#: kısa tutulur: 5 dakika beklemek yerine 1 dakikada yoklamak daha çok tur kazandırır;
#: son basamak yine sabırlıdır.
MAX_COOLDOWN_SCHEDULE: tuple[float, ...] = (60.0, 180.0, 420.0, 900.0)
#: `TAKILDI` kararı koşuyu hemen öldürmez: en fazla bu kadar "kurtarma turu"
#: verilir, sonra koşu `stopped` durumuna alınır (yeniden başlatılabilir kalır).
MAX_STUCK_RECOVERIES = 1
#: Bir turda oluşan geçici hatada (ağ/olay akışı) koşuyu öldürmeden önce
#: yapılacak yeniden deneme sayısı.
MAX_TRANSIENT_TURN_RETRIES = 2
#: Agent turu **geçici** hatayla düştüğünde (ağ kopması, 502/503, akış kesintisi)
#: koşu hemen durmaz: bu takvimle kademeli beklenir. Kullanıcı sözleşmesi:
#: "bedava API ajan yürürken basit bir sorundan durmasın".
AGENT_RETRY_SCHEDULE: tuple[float, ...] = (30.0, 60.0, 120.0, 300.0, 600.0)
#: Geçici hatalarda toplam beklenecek süre (sn). Dolunca koşu `failed` değil
#: `stopped` olur; tur geçmişi/Agent sohbeti korunur ve `/devam` ile sürer.
#: 0 = eski davranış (yalnız `MAX_TRANSIENT_TURN_RETRIES` deneme).
AGENT_PATIENCE_SECONDS = 1800.0
#: Teslim raporunun Telegram'a gidecek azami uzunluğu (karakter). Kullanıcı
#: sözleşmesi: "tek uzun mesaj olsun ama gereksiz uzamasın". 8000 karakter
#: ~2 Telegram mesajı; önemli kanıt ve hedefler korunur, kuyruk kısaltılır.
REPORT_MAX_CHARS = 8000
#: Teslim özeti Agent'tan istenirken azami bekleme (sn). Ajan yavaşsa koşu
#: raporu **yerel** olarak kurar; rapor için dakikalarca beklenmez.
HANDOFF_ASK_TIMEOUT_SECONDS = 180.0
#: Upstream kotası (429) dolduğunda tur **ölmeden** beklenecek süreler. Dış
#: trafik (başka bir istemci/otopilot olmayan çağrı) hesabı doldurduğunda koşu
#: kalıcı olarak durmak yerine pencerenin açılmasını bekler; `/durdur` her an
#: keser. Sıra bitince (üç bekleme) koşu `stopped` olur ve `/devam` ile sürer.
MAX_QUOTA_WAIT_SCHEDULE: tuple[float, ...] = (300.0, 900.0, 1800.0)
#: En düşük başlangıçtan acil frene kadar verilebilecek toplam ek tur sayısı
#: (varsayılan 24 saatlik bütçe için; gerçek sınır `effective_turn_ceiling`).
MAX_TURN_EXTENSIONS = MAX_AUTOPILOT_TURNS - 1
#: Tur tavanı dolunca otomatik modda eklenecek tur sayısı.
TURN_LIMIT_AUTO_EXTEND = 3
#: Süre bütçesinin sonunda yeni bir Agent turu başlatmak için gereken asgari süre.
#: Bundan az süre kaldıysa tur yarıda kesilmez; kanıtlı teslim raporu üretilir.
DEADLINE_MIN_TURN_SECONDS = 300.0
#: Tur sürerken "ne olduğu / ne kadar kaldı" bilgisini Telegram'a kaç saniyede
#: bir yazacağız. 0 = kapalı. Kullanıcı geri bildirimi: uzun turda hiçbir şey
#: görünmediği için süreç anlaşılmıyordu.
TURN_HEARTBEAT_SECONDS = 600.0

#: Agent'a talimat gönderildikten sonra sunucudan **kabul** (HTTP 200 + `seq`)
#: bu süre içinde gelmezse kullanıcıya kritik uyarı gider. Saha: sohbette
#: `pending` işaretli eski bir tur kalınca koşu hiç mesaj göndermiyor, Telegram
#: yalnızca "talimat gönderildi" diyordu. Sessiz yalan yasak.
AGENT_SEND_ACK_SECONDS = 180.0

#: Agent'tan bu kadar süre **tek olay** gelmezse "hâlâ bekliyorum" notu düşer.
#: Bu bir süre **sınırı değildir**: tur kesilmez, yalnız sessizlik bildirilir
#: (kullanıcı sözleşmesi: "tur süreyle bitmez, ama sessiz de kalmaz").
SILENT_TURN_NOTICE_SECONDS = 1200.0

#: Kalp atışı aynı ilerlemeyi tekrarlamaz; ama canlılık kanıtı tamamen de
#: susmaz: değişiklik olmasa bile en geç bu sürede bir satır yayınlanır.
TURN_HEARTBEAT_MAX_GAP_SECONDS = 3600.0
#: Tur başına en çok sessizlik notu (20/40/60. dk). Son notta "bundan sonra
#: sessizce bekliyorum" denir; tur yine de kesilmez, `/durum` her an bakılabilir.
SILENT_NOTICE_MAX_PER_TURN = 3

#: Telegram'a "ilerleme güncellemesi" (tur başlangıcı, kalp atışı) yazma aralığı.
#: Tur ~5 dk sürdüğünde her tur için ayrı mesaj = saatte 12 mesaj demekti; bu
#: sınır güncellemeleri yarım saatte bire indirir. Kritik mesajlar (plan, kabul,
#: duraklatma, hata, teslim raporu) bu sınırı **beklemez**.
TELEGRAM_UPDATE_GAP_SECONDS = 1800.0
#: Faz/hedef değişimi gibi ara dönüm noktalarının en sık yazılma aralığı.
TELEGRAM_MILESTONE_GAP_SECONDS = 600.0
#: Sert tavan: kritik olmayan mesajların saatte en fazla kaç kez yazılacağı.
#: Tek tek frenler yetmezse (ör. çok kısa turlar) bu tavan devreye girer.
TELEGRAM_MAX_NONCRITICAL_PER_HOUR = 24
#: Max karar motoru üst üste cevap veremezse koşu `failed` olmaz: bu süre
#: boyunca soğuma takvimi döngüye alınır. Süre dolunca koşu **duraklatılır**
#: (`stopped`) ve `/devam` ile aynı yerden sürdürülür. Gerekçe: dış servis
#: kesintisi koşunun işini (Agent sohbeti, tur geçmişi, hafıza) yok etmemeli.
MAX_BRIDGE_PATIENCE_SECONDS = 10800.0


@dataclass(slots=True)
class AutopilotConfig:
    """Tek bir otopilot koşusunun çalışma parametreleri."""

    project_idea: str
    max_turns: int = DEFAULT_AUTOPILOT_MAX_TURNS
    # Alt seviye yapılandırmada açık seçim gerekir; kullanıcıya dönük API/manager
    # varsayılanı otomatik moddur. Böylece açıkça sabit tavan veren çağrılar uzamaz.
    auto_turns: bool = False
    min_turns_before_complete: int | None = None
    # None eski/tek-hedef davranışıdır; kullanıcıya dönük API varsayılanı 24 saattir.
    work_duration_seconds: float | None = None
    #: Kaçak döngü freni. Varsayılan bütçeye göre `turn_ceiling_for_duration()`
    #: ile hesaplanır (24 saat → 240; 168 saat → 576; sert üst sınır 1000).
    turn_ceiling: int = 0
    scheduled_start_at: datetime | None = None
    evolution_mode: str = "coherent"
    respect_night_window: bool = False
    night_start_hour: int = 22
    night_end_hour: int = 7
    gap_min_seconds: float = TURN_GAP_MIN_SECONDS
    gap_max_seconds: float = TURN_GAP_MAX_SECONDS
    max_cooldown_schedule: tuple[float, ...] = MAX_COOLDOWN_SCHEDULE
    state_file: Path | None = None
    run_id: str = field(default_factory=lambda: f"auto_{random_suffix(12)}")
    append_guardrails_on_first_turn: bool = True
    enable_handoff_report: bool = True
    #: Teslim özeti için Agent'tan yanıt bekleme üst sınırı (sn) ve rapor tavanı.
    handoff_timeout_seconds: float = HANDOFF_ASK_TIMEOUT_SECONDS
    report_max_chars: int = REPORT_MAX_CHARS
    max_stuck_recoveries: int = MAX_STUCK_RECOVERIES
    max_transient_turn_retries: int = MAX_TRANSIENT_TURN_RETRIES
    #: Geçici Agent hatalarında kademeli bekleme takvimi ve toplam sabır bütçesi.
    agent_retry_schedule: tuple[float, ...] = AGENT_RETRY_SCHEDULE
    agent_patience_seconds: float = AGENT_PATIENCE_SECONDS
    #: Kota (429) dolduğunda turu öldürmeden beklenecek süreler (sn).
    quota_wait_schedule: tuple[float, ...] = MAX_QUOTA_WAIT_SCHEDULE
    #: True ise koşu **hiçbir LLM'e sormadan** yerel aşama motoruyla yürür
    #: (`max` olayı kaldırıldığında varsayılan). Kararlar `local_engine.py`.
    local_decisions: bool = False
    #: True ise Max cevap veremediğinde koşu duraklamaz: yerel motora geçip sürer.
    #: Kullanıcı sözleşmesi: "basit bir sorundan durmasın".
    local_fallback_on_outage: bool = True
    #: Telegram gürültü freni: ilerleme güncellemeleri arasındaki en kısa süre
    #: (sn). 0 = eski davranış (tur başında ve her kalp atışında mesaj).
    telegram_update_gap_seconds: float = TELEGRAM_UPDATE_GAP_SECONDS
    #: Ara dönüm noktaları için en kısa aralık (sn).
    telegram_milestone_gap_seconds: float = TELEGRAM_MILESTONE_GAP_SECONDS
    #: Max karar motoru cevapsızken sabredilecek toplam süre (sn); sonunda koşu
    #: `failed` değil `stopped` olur (`/devam` ile sürer).
    max_bridge_patience_seconds: float = MAX_BRIDGE_PATIENCE_SECONDS
    #: Kaç kez tur uzatıldığı (kalıcı durumda saklanır; yeniden başlatmada korunur).
    turn_extensions: int = 0
    #: True ise aynı-hesap koruması engellemez, yalnız uyarır
    #: (`Settings.allow_same_account_agent_max` deney anahtarından gelir).
    allow_same_account_agent_max: bool = False

    @property
    def effective_min_turns(self) -> int:
        raw = (
            self.min_turns_before_complete
            if self.min_turns_before_complete is not None
            else compute_min_turns_before_completion(self.max_turns)
        )
        return max(1, min(self.max_turns, raw))

    def validate(self) -> None:
        if not self.project_idea or not self.project_idea.strip():
            raise ValueError("Proje fikri (project_idea) boş olamaz.")
        ceiling = self.effective_turn_ceiling
        if self.max_turns < 1 or self.max_turns > ceiling:
            raise ValueError(f"max_turns 1 ile {ceiling} arasında olmalıdır.")
        if self.turn_ceiling < 0:
            raise ValueError("turn_ceiling negatif olamaz.")
        if self.min_turns_before_complete is not None and (
            self.min_turns_before_complete < 1
            or self.min_turns_before_complete > self.max_turns
        ):
            raise ValueError("min_turns_before_complete 1 ile max_turns arasında olmalıdır.")
        if self.work_duration_seconds is not None and not (
            3600 <= self.work_duration_seconds <= 7 * 24 * 3600
        ):
            raise ValueError("Çalışma süresi 1 saat ile 7 gün arasında olmalıdır.")
        if self.scheduled_start_at is not None and self.scheduled_start_at.tzinfo is None:
            raise ValueError("scheduled_start_at saat dilimi içermelidir.")
        if self.evolution_mode not in {"coherent", "conservative"}:
            raise ValueError("evolution_mode coherent veya conservative olmalıdır.")
        if not (0 <= self.night_start_hour <= 23 and 0 <= self.night_end_hour <= 23):
            raise ValueError("night_start_hour / night_end_hour 0..23 aralığında olmalıdır.")
        if self.gap_min_seconds < 0 or self.gap_max_seconds < self.gap_min_seconds:
            raise ValueError("gap_min_seconds / gap_max_seconds aralığı geçersiz.")


    # ---------------------------------------------------------------- tur uzatma
    @property
    def effective_turn_ceiling(self) -> int:
        """Bu bütçe için kaçak döngü freni (açık değer > bütçeye göre hesap)."""
        if self.turn_ceiling > 0:
            return self.turn_ceiling
        return turn_ceiling_for_duration(self.work_duration_seconds)

    def can_extend_turns(self) -> bool:
        """Koşu, son acil frene ulaşmadan uzatılabilir mi?"""
        ceiling = self.effective_turn_ceiling
        return (
            self.max_turns < ceiling
            and self.turn_extensions < ceiling - 1
        )

    def extend_turns(self, extra_turns: int) -> int:
        """Tavanı uzatır ve uzatma hakkını düşer; yeni tavanı döndürür.

        `max_turns_reached` artık **koşunun ölümü değildir**: istenirse aynı
        Agent sohbetinde (aynı dosyalar, aynı sunucular) yeni turlar eklenebilir.
        """
        ceiling = self.effective_turn_ceiling
        allowed = max(
            0,
            min(
                int(extra_turns),
                ceiling - 1 - self.turn_extensions,
                ceiling - self.max_turns,
            ),
        )
        if allowed <= 0:
            # Tavan doldu: çağıran taraf "hayır"ı bilmeli ama koşu **çökmemeli**
            # (süreklilik ilkesi). Durum değişmez, mevcut tavan döner.
            logger.info(
                "autopilot_turn_extend_exhausted",
                extensions=self.turn_extensions,
                limit=MAX_TURN_EXTENSIONS,
            )
            return self.max_turns
        self.max_turns += allowed
        self.turn_extensions += allowed
        return self.max_turns


@dataclass(slots=True)
class AutopilotTurnRecord:
    """Tamamlanmış tek bir turun gizli değer içermeyen kaydı."""

    turn: int
    phase: str
    max_status: str
    max_evaluation: str
    sent_to_agent: str
    agent_message_id: str
    agent_reply_text: str
    sandbox_evidence: str
    tool_count: int
    bash_count: int
    error_tool_count: int
    duration_seconds: float
    completed_at: str
    #: Bu turda "aynı turda devam" kaç kez gönderildi (mikro tur birleştirme).
    continuations: int = 0


@dataclass(slots=True)
class AutopilotRunState:
    """Otopilot koşusunun anlık ve kalıcı durumu (secret içermez)."""

    run_id: str
    chat_id: str
    project_idea: str
    target_domain: str = ""
    # starting | waiting_window | running | completed | stopped | failed | max_turns_reached
    status: str = "starting"
    current_turn: int = 0
    max_turns: int = DEFAULT_AUTOPILOT_MAX_TURNS
    planned_turns: int = 0
    auto_turns: bool = False
    respect_night_window: bool = False
    work_duration_seconds: float | None = None
    scheduled_start_at: str = ""
    work_started_at: str = ""
    deadline_at: str = ""
    evolution_mode: str = "coherent"
    active_goal: str = ""
    learnings: str = ""
    idea_ledger: str = ""
    goal_cycle: int = 0
    goal_history: list[dict[str, str]] = field(default_factory=list)
    current_phase: str = "1_VIZYON_VE_CEKIRDEK"
    #: Karar motoru: "max" (dış/süreç içi) ya da "local" (Max'sız yerel motor).
    #: Durum dosyasına yazılır; restart sonrası `/devam` aynı motorla sürer.
    decision_mode: str = "max"
    memory_summary: str = ""
    evening_plan: str = ""
    handoff_report: str = ""
    started_at: str = field(default_factory=_utc_iso)
    updated_at: str = field(default_factory=_utc_iso)
    stop_reason: str = ""
    error_detail: str = ""
    pending_turn: int = 0
    pending_instruction: str = ""
    pending_evaluation: str = ""
    #: Kaç kez tur uzatıldığı ve kaç kez `TAKILDI` kurtarması kullanıldığı
    #: (yeniden başlatmada da korunur; sonsuz döngüyü engeller).
    turn_extensions: int = 0
    stuck_recoveries: int = 0
    turns: list[AutopilotTurnRecord] = field(default_factory=list)

    @property
    def agent_url(self) -> str:
        if self.target_domain and self.chat_id:
            return f"https://{self.target_domain}/agent/{self.chat_id}"
        return ""

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["agent_url"] = self.agent_url
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AutopilotRunState:
        raw_turns = data.get("turns") or []
        turns = [
            AutopilotTurnRecord(**item)
            for item in raw_turns
            if isinstance(item, dict)
        ]
        return cls(
            run_id=str(data.get("run_id") or ""),
            chat_id=str(data.get("chat_id") or ""),
            project_idea=str(data.get("project_idea") or ""),
            target_domain=str(data.get("target_domain") or ""),
            status=str(data.get("status") or "starting"),
            current_turn=int(data.get("current_turn") or 0),
            max_turns=int(data.get("max_turns") or DEFAULT_AUTOPILOT_MAX_TURNS),
            planned_turns=int(data.get("planned_turns") or 0),
            auto_turns=bool(data.get("auto_turns", False)),
            respect_night_window=bool(data.get("respect_night_window", False)),
            work_duration_seconds=(
                float(data["work_duration_seconds"])
                if data.get("work_duration_seconds") is not None
                else None
            ),
            scheduled_start_at=str(data.get("scheduled_start_at") or ""),
            work_started_at=str(data.get("work_started_at") or ""),
            deadline_at=str(data.get("deadline_at") or ""),
            evolution_mode=str(data.get("evolution_mode") or "coherent"),
            active_goal=str(data.get("active_goal") or ""),
            learnings=str(data.get("learnings") or ""),
            idea_ledger=str(data.get("idea_ledger") or ""),
            goal_cycle=int(data.get("goal_cycle") or 0),
            goal_history=[
                {str(k): str(v) for k, v in item.items()}
                for item in (data.get("goal_history") or [])
                if isinstance(item, dict)
            ],
            current_phase=str(data.get("current_phase") or "1_VIZYON_VE_CEKIRDEK"),
            decision_mode=str(data.get("decision_mode") or "max"),
            memory_summary=str(data.get("memory_summary") or ""),
            evening_plan=str(data.get("evening_plan") or ""),
            handoff_report=str(data.get("handoff_report") or ""),
            started_at=str(data.get("started_at") or _utc_iso()),
            updated_at=str(data.get("updated_at") or _utc_iso()),
            stop_reason=str(data.get("stop_reason") or ""),
            error_detail=str(data.get("error_detail") or ""),
            pending_turn=int(data.get("pending_turn") or 0),
            pending_instruction=str(data.get("pending_instruction") or ""),
            pending_evaluation=str(data.get("pending_evaluation") or ""),
            turn_extensions=int(data.get("turn_extensions") or 0),
            stuck_recoveries=int(data.get("stuck_recoveries") or 0),
            turns=turns,
        )


#: Akşam planı mesajında gösterilecek en fazla satır/karakter. Kullanıcı geri
#: bildirimi: plan uzun çıkıyordu ve ne okunacağı anlaşılmıyordu.
PLAN_MAX_LINES = 6
PLAN_MAX_CHARS = 620


def _compact_plan(text: str) -> str:
    """Plan metnini okunur bir blok hâline getirir (en fazla 6 satır)."""
    raw = (text or "").strip()
    if not raw:
        return ""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    out: list[str] = []
    used = 0
    for line in lines:
        if len(out) >= PLAN_MAX_LINES:
            out.append("…")
            break
        if used + len(line) > PLAN_MAX_CHARS:
            out.append(line[: max(20, PLAN_MAX_CHARS - used)] + "…")
            break
        out.append(line)
        used += len(line)
    return "\n".join(out)


ProgressCallback = Callable[[AutopilotRunState, str], None]


def _accepts_keyword(func: Callable[..., Any], name: str) -> bool:
    """Çağrılan fonksiyon bu anahtar sözcüğü kabul ediyor mu?"""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


class AutopilotOrchestrator:
    """Durumsuz `max` ile Sandbox'lu `AgentSessionClient` arasındaki proje döngüsü."""

    def __init__(
        self,
        *,
        config: AutopilotConfig,
        agent: AgentSessionClient,
        max_bridge: MaxBridge,
        alerter: TelegramAlerter | None = None,
        on_progress: ProgressCallback | None = None,
        on_agent_delta: DeltaCallback | None = None,
        resume_state: AutopilotRunState | None = None,
        now_fn: Callable[[], datetime] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        execution_semaphore: asyncio.Semaphore | None = None,
        morning_dispatcher: Callable[[str, str, float], None] | None = None,
    ) -> None:
        config.validate()
        self.config = config
        self.agent = agent
        self.max_bridge = max_bridge
        self.alerter = alerter
        self.on_progress = on_progress
        self.on_agent_delta = on_agent_delta
        #: Tur içi canlı ilerleme (heartbeat) zamanlayıcısı.
        self._last_heartbeat = 0.0
        self._turn_started_at = 0.0
        self._turn_activity = ""
        #: Agent'tan en son **herhangi bir olay** (metin/araç) geldiği an.
        self._last_agent_signal = 0.0
        self._last_silent_notice = 0.0
        #: Tur başına yayınlanan sessizlik notu sayısı (tavan: `SILENT_NOTICE_MAX_PER_TURN`).
        self._silence_notices_this_turn = 0
        #: Son kalp atışındaki ilerleme imzası (tur, biten sayısı, etkinlik).
        #: Aynı imza tekrar yayınlanmaz ("gereksiz mesaj" şikâyetinin çözümü).
        self._last_heartbeat_signature: tuple[int, int, str] | None = None
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._sleep_fn = sleep_fn
        self._execution_semaphore = execution_semaphore
        self._morning_dispatcher = morning_dispatcher
        self._stop_requested = False
        self._wake_event = asyncio.Event()
        #: Telegram gürültü freni: son gönderim anı ve o andan beri bastırılan
        #: ilerleme güncellemesi sayısı (bkz. `_notify_telegram`).
        self._last_telegram_at = 0.0
        self._last_update_at = 0.0
        self._last_milestone_at = 0.0
        self._telegram_suppressed = 0
        #: Son bir saatte gönderilen kritik olmayan mesajların zaman damgaları
        #: (saatlik sert tavan için).
        self._telegram_recent: list[float] = []
        #: Max cevapsızlığının başladığı an; sabır bütçesi buradan ölçülür.
        self._max_outage_started_at = 0.0
        #: Max'sız yerel karar motoru (yapılandırılmışsa ya da Max çöktüğünde).
        self._local_engine: LocalDecisionEngine | None = None

        if resume_state is not None:
            self.state = resume_state
            self.state.max_turns = config.max_turns
            self.state.auto_turns = config.auto_turns
            self.state.respect_night_window = config.respect_night_window
            if config.work_duration_seconds is not None:
                self.state.work_duration_seconds = config.work_duration_seconds
            self.state.evolution_mode = config.evolution_mode
            if config.scheduled_start_at is not None and not self.state.scheduled_start_at:
                self.state.scheduled_start_at = config.scheduled_start_at.isoformat()
            if not self.state.target_domain:
                self.state.target_domain = agent.config.target_domain
        else:
            self.state = AutopilotRunState(
                run_id=config.run_id,
                chat_id=agent.config.chat_id,
                project_idea=config.project_idea.strip(),
                target_domain=agent.config.target_domain,
                max_turns=config.max_turns,
                auto_turns=config.auto_turns,
                respect_night_window=config.respect_night_window,
                work_duration_seconds=config.work_duration_seconds,
                scheduled_start_at=(
                    config.scheduled_start_at.isoformat()
                    if config.scheduled_start_at is not None
                    else ""
                ),
                evolution_mode=config.evolution_mode,
            )

        # Yerel (Max'sız) motor: yapılandırılmışsa ya da sürdürülen koşu daha
        # önce yerel moda düşmüşse devralınır. `_ask_max_*` çağrıları bu motor
        # varsa ağa hiç çıkmaz.
        if config.local_decisions or self.state.decision_mode == "local":
            self._local_engine = LocalDecisionEngine(project_idea=self.state.project_idea)
            self._local_engine.sync(current_phase=self.state.current_phase)
            self.state.decision_mode = "local"

    def _switch_to_local_engine(self, reason: str) -> None:
        """Max cevap veremediğinde kararı yerel motora devreder; koşu sürer.

        Kullanıcı sözleşmesi: "basit bir sorundan durmasın". Dış karar motoru
        (429, boş yanıt, model yok, base URL hatası...) çöktüğünde tur geçmişi
        ve Agent sohbeti korunur; yalnız karar üreteci değişir.
        """
        if self._local_engine is not None:
            return
        self._local_engine = LocalDecisionEngine(project_idea=self.state.project_idea)
        self._local_engine.sync(current_phase=self.state.current_phase)
        self.state.decision_mode = "local"
        self._persist_state()
        detail = _summarize_one_line(reason, 200)
        logger.warning(
            "autopilot_switch_to_local_engine",
            run_id=self.state.run_id,
            reason=detail,
        )
        self._emit_progress(
            "🧭 Max karar motoru yanıt veremedi; yerel sistematik motora geçildi "
            f"(koşu durmadı). Neden: {detail}"
        )

    def _local_decision_ready(self) -> bool:
        return self._local_engine is not None

    def request_stop(self) -> None:
        """Döngüyü mevcut adım tamamlandığında güvenli biçimde durdurur."""
        self._stop_requested = True
        # Frenler sıfırlanır: `/simdi` sonrası ilk "Tur 1 başladı" satırı, gece
        # sırası mesajının kurduğu 10 dakikalık milestone aralığına takılıp
        # sessizlik yaratıyordu (kullanıcı: "niye başlamıyor?").
        self._last_milestone_at = 0.0
        self._last_update_at = 0.0
        self._wake_event.set()

    def bypass_night_window(self) -> None:
        """Gece penceresini bekleyen koşuyu derhal uyandırıp gündüz de çalıştırır."""
        self.config.respect_night_window = False
        self.state.respect_night_window = False
        if self.state.scheduled_start_at and not self.state.work_started_at:
            # Kullanıcı "şimdi başlat" dedi: planlı başlangıç öne çekilir.
            self.state.scheduled_start_at = self._now_fn().isoformat()
        self._wake_event.set()

    def _current_min_turns(self) -> int:
        if self.config.min_turns_before_complete is not None:
            return self.config.effective_min_turns
        if self.config.auto_turns and self.state.planned_turns > 0:
            base = compute_min_turns_before_completion(self.state.planned_turns)
            # Otomatik modda da çok erken (1.-2. turda) kaçmayı önlemek için en az 3-4 tur tabanı:
            floor = min(self.config.max_turns, max(min(4, self.config.max_turns), base))
            return max(1, floor)
        return self.config.effective_min_turns

    @property
    def _timed_mission(self) -> bool:
        return self.config.work_duration_seconds is not None

    def _deadline_reached(self) -> bool:
        if not self.state.deadline_at:
            return False
        return self._now_fn() >= datetime.fromisoformat(self.state.deadline_at)

    def _remaining_seconds(self) -> float | None:
        if not self.state.deadline_at:
            return None
        return max(
            0.0,
            (datetime.fromisoformat(self.state.deadline_at) - self._now_fn()).total_seconds(),
        )

    def _in_final_reserve(self) -> bool:
        """Teslim öncesi sigorta dilimi: yeni büyük hedef açmak yerine doğrulama yapılır."""
        remaining = self._remaining_seconds()
        if remaining is None:
            return False
        duration = self.state.work_duration_seconds or self.config.work_duration_seconds or 0
        reserve = max(1800.0, min(3 * 3600.0, duration * 0.1))
        return remaining <= reserve

    async def _wait_for_scheduled_start_if_needed(self) -> bool:
        if self.state.work_started_at:
            if self.config.work_duration_seconds is not None and not self.state.deadline_at:
                # Eski checkpoint: başlangıç yazılmış ama bitiş hesaplanmamış.
                self.state.deadline_at = (
                    datetime.fromisoformat(self.state.work_started_at)
                    + timedelta(seconds=self.config.work_duration_seconds)
                ).isoformat()
                self._persist_state()
            return not self._stop_requested
        planned = (
            datetime.fromisoformat(self.state.scheduled_start_at)
            if self.state.scheduled_start_at
            else self._now_fn()
        )
        if self._now_fn() < planned:
            self.state.status = "scheduled"
            self._emit_progress(
                "🗓️ Planlanan başlangıç bekleniyor: "
                + planned.astimezone(TR_TZ).strftime("%Y-%m-%d %H:%M TR")
            )
        while not self._stop_requested and self._now_fn() < planned:
            step = min(30.0, max(1.0, (planned - self._now_fn()).total_seconds()))
            if self._sleep_fn is not None:
                await self._sleep_fn(step)
            else:
                self._wake_event.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake_event.wait(), timeout=step)
        if self._stop_requested:
            return False
        now = self._now_fn()
        self.state.work_started_at = max(now, planned).isoformat()
        if self.config.work_duration_seconds is not None and not self.state.deadline_at:
            self.state.deadline_at = (
                planned + timedelta(seconds=self.config.work_duration_seconds)
            ).isoformat()
        self.state.status = "running"
        self._persist_state()
        return True

    def _apply_product_state(self, decision: MaxDecision) -> None:
        if decision.active_goal.strip():
            self.state.active_goal = decision.active_goal.strip()
        if decision.learnings.strip():
            self.state.learnings = decision.learnings.strip()
        if decision.idea_ledger.strip():
            self.state.idea_ledger = decision.idea_ledger.strip()

    def _remaining_seconds_note(self) -> str:
        remaining = self._remaining_seconds()
        if remaining is None:
            return "Süre sınırı yok; hedefler kabul edildikçe döngü sürer."
        return f"Kalan süre: {remaining / 3600:.1f} saat"

    async def _advance_completed_goal(self, decision: MaxDecision) -> MaxDecision:
        old_goal = self.state.active_goal or decision.active_goal or "Önceki ürün hedefi"
        self.state.goal_history.append(
            {
                "cycle": str(self.state.goal_cycle or 1),
                "goal": old_goal,
                "evidence": decision.evaluation,
                "learnings": decision.learnings or self.state.learnings,
                "idea_ledger": decision.idea_ledger or self.state.idea_ledger,
                "next_goal_rationale": decision.raw_response[-400:],
                "completed_at": _utc_iso(),
            }
        )
        self.state.goal_cycle = max(1, self.state.goal_cycle) + 1
        next_goal = decision.next_goal.strip()
        self._apply_product_state(decision)
        self.state.active_goal = next_goal
        self._persist_state()
        await self._notify_telegram(
            # Hedef kabulü seyrek ve anlamlı bir dönüm noktası: frenlenmez.
            kind="critical",
            text="\n".join(
                [
                    f"✅ Hedef {self.state.goal_cycle - 1} kabul edildi",
                    f"Tamamlanan: {_summarize_one_line(old_goal, 180)}",
                    f"➡️ Yeni hedef: {_summarize_one_line(self.state.active_goal, 180)}",
                    self._remaining_seconds_note(),
                "Ürün sahibi onayı beklenmeden tutarlı evrim döngüsü devam ediyor.",
                ]
            )
        )
        decision.status = "DEVAM"
        decision.active_goal = self.state.active_goal
        return decision

    async def _finish_deadline(self) -> AutopilotRunState:
        accepted = len(self.state.goal_history)
        self.state.status = "deadline_reached"
        self.state.stop_reason = (
            f"Çalışma penceresi doldu; {accepted} hedef kanıtla kabul edildi ve mevcut "
            "kararlı durum teslim edildi. Sürenin dolması tek başına tamamlanma sayılmaz."
        )
        self._emit_progress("⏰ Çalışma süresi doldu; kanıtlı teslim hazırlanıyor.")
        ledger = [
            "• Hedef "
            f"{item.get('cycle', '?')} kabul: "
            f"{_summarize_one_line(item.get('goal', ''), 120)}"
            for item in self.state.goal_history[-8:]
        ]
        await self._notify_telegram(
            kind="critical",
            text="\n".join(
                [
                    "⏰ Çalışma penceresi doldu — kısmi ama kanıtlı teslim",
                    *self._project_header_lines(),
                    f"Kabul edilen hedef sayısı: {accepted}",
                    *ledger,
                    (
                        "Aktif (yarıda kalan) hedef: "
                        f"{_summarize_one_line(self.state.active_goal, 160)}"
                        if self.state.active_goal
                        else ""
                    ),
                    "Süre dolması tamamlanma değildir; kalan fikirler defterde korunuyor.",
                ]
            ).strip()
        )
        await self._collect_and_dispatch_morning_report(
            headline="⏰ Süre Sonu Teslim Raporu"
        )
        return self.state

    async def _wait_for_night_window_if_needed(self, *, stage_note: str) -> bool:
        """Gece penceresi (`22:00–07:00` TR) kapalıysa açılana dek `max`'a dokunmadan bekler.

        Dönüş: Devam edilebiliyorsa ``True``, beklerken durdurma istendiyse ``False``.
        """
        if not self.config.respect_night_window:
            return not self._stop_requested

        start_h = self.config.night_start_hour
        end_h = self.config.night_end_hour
        now = self._now_fn()
        if is_in_night_window(now, start_hour=start_h, end_hour=end_h):
            return not self._stop_requested

        win_label = f"{start_h:02d}:00–{end_h:02d}:00 TR"
        local_str = now.astimezone(TR_TZ).strftime("%H:%M")
        self.state.status = "waiting_window"
        self._emit_progress(
            f"🌙 Gece penceresi ({win_label}) bekleniyor (şu an {local_str} TR · {stage_note}) "
            "— Max'a istek gönderilmiyor."
        )
        await self._notify_telegram(
            kind="milestone",
            text="\n".join(
                [
                    f"🌙 ApiWrapper Autopilot gece sırasına alındı ({win_label})",
                    *self._project_header_lines(),
                    f"Durum: Şu an saat {local_str} TR; Max aktif kullanıldığı için "
                    f"saat {start_h:02d}:00'de otomatik başlayacak/devam edecek.",
                    f"Hemen başlatmak isterseniz: /simdi {self.state.run_id}",
                ]
            )
        )

        while (
            not self._stop_requested
            and self.config.respect_night_window
            and not is_in_night_window(
                self._now_fn(), start_hour=start_h, end_hour=end_h
            )
        ):
            rem = seconds_until_window_opens(
                self._now_fn(), start_hour=start_h, end_hour=end_h
            )
            step = min(30.0, max(1.0, rem))
            if self._sleep_fn is not None:
                await self._sleep_fn(step)
            else:
                self._wake_event.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake_event.wait(), timeout=step)

        if self._stop_requested:
            return False

        self.state.status = "running"
        self._emit_progress("⚡ Çalışma penceresi aktif; otopilot yürütülüyor...")
        return True

    def _verify_separate_accounts(self) -> None:
        if self._local_engine is not None:
            # Yerel modda Max oturumu hiç kullanılmaz: çakışma riski yok.
            return
        agent_sub = self.agent.account_identity()
        max_subs = self.max_bridge.account_identities()
        if agent_sub and max_subs and agent_sub in max_subs:
            if self.config.allow_same_account_agent_max:
                logger.warning(
                    "autopilot_same_account_guard_disabled",
                    run_id=self.state.run_id,
                    detail=(
                        "Agent ve Max aynı Google hesabını kullanıyor; "
                        "koruma deney anahtarıyla (ALLOW_SAME_ACCOUNT_AGENT_MAX) kapalı."
                    ),
                )
                return
            raise SameAccountError(
                "Agent cURL'ü ile Max cURL'ü AYNI Google hesabına (aynı oturum kimliğine) "
                "ait! Aynı hesabı iki modda birden kullanmak oturumları düşürür. "
                "Lütfen Agent Mode ve Max için iki ayrı Google hesabı kullanın."
            )

    def _persist_state(self) -> None:
        self.state.updated_at = _utc_iso()
        if self.config.state_file is None:
            return
        target = self.config.state_file
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self.state.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, target)

    def _emit_progress(self, note: str) -> None:
        self._persist_state()
        if self.on_progress is not None:
            self.on_progress(self.state, note)

    async def _notify_telegram(
        self,
        text: str,
        *,
        kind: Literal[
            "critical", "milestone", "update", "silence", "heartbeat"
        ] = "update",
    ) -> bool:
        """Telegram'a mesaj yazar; **gürültü freni** burada uygulanır.

        Kullanıcı şikâyeti: "Telegram'a gereksiz mesaj geliyor". Tur ~5 dk
        sürerken tur başına bir "başladı" mesajı + 10 dk'da bir kalp atışı,
        saatte onlarca satır üretiyordu. Bu yüzden mesajlar beş sınıfa ayrıldı:

        ``critical``
            Plan, kabul, duraklatma, hata, teslim raporu. **Her zaman** gider.
        ``milestone``
            Faz/hedef değişimi gibi ara dönüm noktaları; en sık
            `telegram_milestone_gap_seconds` (vars. 10 dk) aralıkla.
        ``update``
            Tur başlangıcı; en sık `telegram_update_gap_seconds` (vars. 30 dk)
            aralıkla. Bastırılanlar sayılır ve bir sonraki mesajda
            "(+N güncelleme atlandı)" olarak tek satırda özetlenir.
        ``heartbeat``
            Tur sürerken "ne yapılıyor" satırı. Kendi freni var: ilerleme
            imzası (tur, biten sayısı, etkinlik) değişmedikçe tekrar yazmaz.
        ``silence``
            Sessizlik nöbetçisi. Kendi tavanı var (turda en çok 3); bu yüzden
            ayrıca frenlenmez.

        Ayrıca kritik olmayan her mesaj için **saatlik sert tavan** vardır
        (`TELEGRAM_MAX_NONCRITICAL_PER_HOUR`): çok kısa turlarda bile Telegram
        saatte en fazla o kadar satır alır.

        Dönüş: mesaj gerçekten gönderildiyse ``True``. Fren yüzünden atlandıysa
        ``False`` (çağıran taraf davranışını değiştirmez).
        """
        if self.alerter is None or not self.alerter.enabled:
            return False
        now = time.monotonic()
        # Fren tür başına ölçülür: kritik bir mesaj (plan, kabul) araya girdiğinde
        # ilk tur başlangıcı satırını yutmaz.
        if kind == "update":
            gap = max(0.0, float(self.config.telegram_update_gap_seconds))
            last = self._last_update_at
        elif kind == "milestone":
            gap = max(0.0, float(self.config.telegram_milestone_gap_seconds))
            last = self._last_milestone_at
        else:
            # `heartbeat`/`silence` kendi iç frenlerini taşır (ilerleme imzası,
            # turda en çok 3 not); burada ikinci kez frenlenmez.
            gap, last = 0.0, 0.0
        if kind not in {"critical", "silence"}:
            # Sert tavan: kısa turlarda art arda gelen satırlar saatte en fazla
            # `TELEGRAM_MAX_NONCRITICAL_PER_HOUR` kez Telegram'a yazılır.
            cutoff = now - 3600.0
            self._telegram_recent = [t for t in self._telegram_recent if t > cutoff]
            if len(self._telegram_recent) >= TELEGRAM_MAX_NONCRITICAL_PER_HOUR:
                self._telegram_suppressed += 1
                logger.info(
                    "autopilot_telegram_hourly_cap",
                    run_id=self.state.run_id,
                    kind=kind,
                    cap=TELEGRAM_MAX_NONCRITICAL_PER_HOUR,
                )
                return False
        if gap > 0 and last > 0.0:
            elapsed = now - last
            if elapsed < gap:
                self._telegram_suppressed += 1
                logger.info(
                    "autopilot_telegram_throttled",
                    run_id=self.state.run_id,
                    kind=kind,
                    elapsed_seconds=round(elapsed, 1),
                    gap_seconds=gap,
                    suppressed=self._telegram_suppressed,
                )
                return False
        if kind == "update":
            self._last_update_at = now
        elif kind == "milestone":
            self._last_milestone_at = now
        if kind not in {"critical", "silence"}:
            self._telegram_recent.append(now)
        self._last_telegram_at = now
        suppressed, self._telegram_suppressed = self._telegram_suppressed, 0
        if suppressed:
            text = f"{text}\n⤷ (bu arada {suppressed} ilerleme güncellemesi atlandı)"
        # Etiket, Telegram'daki "sessiz mod"u mümkün kılar: `/sessiz` yalnız
        # "autopilot" (ilerleme) etiketini susturur; plan/kabul/duraklatma/hata
        # gibi kritik satırlar "autopilot_critical" etiketiyle gelmeye devam eder.
        label = (
            AUTOPILOT_CRITICAL_LABEL if kind == "critical" else AUTOPILOT_PROGRESS_LABEL
        )
        for chunk in split_notification_chunks(text):
            await self.alerter.send(chunk, label=label)
        return True

    async def _collect_and_dispatch_morning_report(self, *, headline: str) -> None:
        """Geliştirme bitince Agent'tan teslim raporunu alır ve (geceyse 07:00'de) iletir."""
        should_ask_agent = (
            self.config.enable_handoff_report
            and len(self.state.turns) >= 1
            and not self._stop_requested
            and (
                self.state.status in {"completed", "deadline_reached"}
                or self.config.respect_night_window
            )
        )
        if should_ask_agent and not self.state.handoff_report.strip():
            try:
                await self._sleep_gap()
                self._emit_progress("Sabah teslim özeti Agent'tan alınıyor...")
                summary_reply = await asyncio.wait_for(
                    self.agent.send_and_wait(
                        AGENT_MORNING_HANDOFF_PROMPT,
                        on_delta=self.on_agent_delta,
                    ),
                    timeout=max(1.0, float(self.config.handoff_timeout_seconds)),
                )
                if summary_reply.text.strip():
                    self.state.handoff_report = summary_reply.text.strip()
                    self._persist_state()
            except Exception as exc:
                logger.warning(
                    "autopilot_handoff_report_failed",
                    run_id=self.state.run_id,
                    error_type=type(exc).__name__,
                )

        body_section = (
            self.state.handoff_report.strip()
            or self._local_report_body()
            or self.state.memory_summary.strip()
            or _summarize_one_line(self.state.stop_reason, 400)
        )
        report_text = _clamp_report(
            "\n".join(
                [
                    headline,
                    *self._project_header_lines(),
                    f"Tamamlanan Tur: {len(self.state.turns)}",
                    "",
                    "📋 Teslim Özeti (Neler Yapıldı & Sonraki Adımlar):",
                    body_section,
                ]
            ),
            limit=self.config.report_max_chars,
        )

        delay = (
            seconds_until_morning_hour(
                self._now_fn(),
                night_start_hour=self.config.night_start_hour,
                morning_hour=self.config.night_end_hour,
            )
            if self.config.respect_night_window
            else 0.0
        )
        if (
            delay > 0
            and self._morning_dispatcher is not None
            and self.alerter is not None
            and self.alerter.enabled
        ):
            self._emit_progress(
                f"✅ Proje tamamlandı; sabah teslim raporu hazırlandı "
                f"(saat {self.config.night_end_hour:02d}:00 TR'de Telegram'a iletilecek)."
            )
            self._morning_dispatcher(self.state.run_id, report_text, delay)
        else:
            await self._notify_telegram(report_text, kind="critical")

    async def _sleep_interruptible(self, total_seconds: float) -> bool:
        """`/durdur` geldiğinde kesilebilen bekleme (`True`=bitti, `False`=durduruldu)."""
        remaining = max(0.0, float(total_seconds))
        while remaining > 0:
            if self._stop_requested:
                return False
            step = min(1.0, remaining)
            await asyncio.sleep(step)
            remaining -= step
        return not self._stop_requested

    @staticmethod
    def _is_transient_turn_error(exc: BaseException) -> bool:
        """Bu hata "tekrar denemeye değer" mi?

        Yalnız ağ/zaman aşımı/protokol hataları geçicidir. Kota (`429`/kilit),
        kimlik reddi ve `recaptcha` **geçici değildir**: yeniden denemek kilidi
        uzatır, o yüzden tur yeniden denenmez; koşu duraklatılıp `/devam`a
        bırakılır.
        """
        return isinstance(
            exc, (UpstreamTimeout, UpstreamNetworkError, UpstreamProtocolError)
        )

    def _turn_start_line(self, turn: int, outgoing: str) -> str:
        """Tur başlarken gönderilen **tek bakışta anlaşılır** satır bloğu."""
        done = len(self.state.turns)
        planned = self.state.planned_turns or self.config.max_turns
        next_step = self._next_step_line() or _summarize_one_line(outgoing, 160)
        plan_note = (
            f"plan tahmini ~{planned}"
            if self.config.auto_turns
            else f"sabit plan {planned}"
        )
        return "\n".join(
            [
                f"▶️ Tur {turn} başladı ({done} tur bitti · {plan_note} · "
                f"emniyet zarfı {self.config.max_turns})",
                f"🎯 Bu turun işi: {_summarize_one_line(next_step, 180)}",
                "⏱️ Süre sınırı yok: aşamanın kabul kanıtları tamamlanana kadar "
                "çalışır · ilerleme oldukça durum güncellemesi (aynısı tekrarlanmaz)",
            ]
        )

    def _note_agent_activity(self, delta: Any) -> None:
        """Akıştan gelen olayla 'şu an ne yapılıyor' satırını tazeler."""
        self._last_agent_signal = time.monotonic()
        kind = getattr(delta, "kind", "")
        if kind == "tool_input" or kind == "tool_output":
            tool = getattr(delta, "tool_name", "") or "araç"
            self._turn_activity = f"{tool} çalıştırıyor"
        elif kind == "text":
            self._turn_activity = "açıklama yazıyor"

    def _turn_status_line(self) -> str:
        """Tur sürerken: geçen süre + ne yapıldığı.

        Kullanıcı itirazı: "65 dk kaldı" bir **sınır** gibi okunuyordu. Değil:
        `AgentSessionClient.turn_timeout` varsayılanı `None`, yani tur süreyle
        kesilmez. Bu yüzden burada "kaldı" yerine **görece ölçek** yazıyoruz ve
        süre aşımı bir uyarı değil, yalnız bilgi oluyor.
        """
        if not self._turn_started_at:
            return ""
        elapsed_min = (time.monotonic() - self._turn_started_at) / 60.0
        done = len(self.state.turns)
        planned = self.state.planned_turns or self.config.max_turns
        next_step = self._next_step_line()
        tail = f" · Sıradaki: {_summarize_one_line(next_step, 90)}" if next_step else ""
        plan_note = (
            f"plan tahmini ~{planned}"
            if self.config.auto_turns
            else f"sabit plan {planned}"
        )
        return (
            f"⏳ Tur {self.state.current_turn}: {elapsed_min:.0f} dk geçti"
            f" ({done} tur bitti · {plan_note} · emniyet zarfı {self.config.max_turns}) · "
            f"{self._turn_activity or 'çalışıyor'}{tail} · süre sınırı yok"
        )

    async def _heartbeat_tick(self) -> bool:
        """Bir kalp atışı vakti geldiyse satırı yayınlar; yayınladıysa ``True``.

        Neden ayrı: tur bekleyişi tek bir `await` içinde olduğu için "60 dakikadır
        ses yok" durumu fark edilmiyordu. Hem hatırlatmayı hem **sessizlik
        nöbetçisini** bu tek noktadan yayınlıyoruz.

        Gereksiz tekrar yok: kalp atışı, ilerleme imzası (tur, biten sayısı,
        etkinlik) değişmedikçe atlanır; sessizlik notu tur başına en çok
        `SILENT_NOTICE_MAX_PER_TURN` kez çıkar. Tur hiçbir koşulda kesilmez.
        """
        if not self._turn_started_at:
            return False
        now = time.monotonic()
        silent = now - self._last_agent_signal
        line = self._turn_status_line()
        if not line:
            return False
        # Sıra önemli: kalp atışı (10 dk) sessizlikten (20 dk) **önce** tetiklenir;
        # önce kalp atışına bakılsaydı sessizlik notu hiçbir zaman yayınlanmazdı.
        if (
            SILENT_TURN_NOTICE_SECONDS > 0
            and silent >= SILENT_TURN_NOTICE_SECONDS
            and now - self._last_silent_notice >= SILENT_TURN_NOTICE_SECONDS
            and self._silence_notices_this_turn < SILENT_NOTICE_MAX_PER_TURN
        ):
            self._last_heartbeat = now
            self._last_silent_notice = now
            self._silence_notices_this_turn += 1
            quiet_after = (
                self._silence_notices_this_turn >= SILENT_NOTICE_MAX_PER_TURN
            )
            text = (
                f"😴 Tur {self.state.current_turn}: {silent / 60:.0f} dk'dır Agent'tan "
                "yeni olay gelmedi (hâlâ çalışıyor olabilir).\n"
                "Sistem bekliyor, turu **kesmiyor**. İstersen `/durdur` ile "
                "durdurup `/devam` ile kaldığı yerden sürdürebilirsin."
            )
            if quiet_after:
                text += (
                    "\nBu turda başka sessizlik notu yazmayacağım; "
                    "`/durum` ile her an bakabilirsin."
                )
            self._emit_progress(line)
            await self._notify_telegram(text, kind="silence")
            return True
        if (
            TURN_HEARTBEAT_SECONDS > 0
            and now - self._last_heartbeat >= TURN_HEARTBEAT_SECONDS
        ):
            signature = (
                self.state.current_turn,
                len(self.state.turns),
                self._turn_activity,
            )
            forced = now - self._last_heartbeat >= TURN_HEARTBEAT_MAX_GAP_SECONDS
            if signature != self._last_heartbeat_signature or forced:
                self._last_heartbeat = now
                self._last_heartbeat_signature = signature
                self._emit_progress(line)
                await self._notify_telegram(line, kind="heartbeat")
                return True
            # Aynı ilerleme: atla. `_last_heartbeat` korunur; böylece zorunlu
            # aralık (`TURN_HEARTBEAT_MAX_GAP_SECONDS`) dolunca yine yayınlanır.
            return False
        return False

    async def _maybe_heartbeat(self) -> None:
        """Ana döngüden çağrılan kalp atışı (bekleyiş yoksa da çalışır)."""
        await self._heartbeat_tick()

    async def _connect_with_patience(self) -> Any:
        """Agent oturumuna **sabırla** bağlanır; ağ/DNS/5xx koşuyu öldürmez.

        `agent.startup()` + `connect()` çağrıları geçici hatada
        `agent_retry_schedule` (30/60/120/300/600 sn) ile `agent_patience_seconds`
        bütçesi boyunca tekrarlanır. Bütçe dolarsa `UpstreamException` yukarı
        çıkar; çağıran onu `failed` değil `stopped` olarak işler.
        """
        schedule = tuple(self.config.agent_retry_schedule) or (30.0,)
        patience = max(0.0, float(self.config.agent_patience_seconds))
        waited = 0.0
        attempt = 0
        while True:
            try:
                await self.agent.startup()
                return await self.agent.connect(wait_if_busy=True)
            except UpstreamException as exc:
                if self._stop_requested or not self._is_transient_turn_error(exc):
                    raise
                wait_sec = max(0.0, schedule[min(attempt, len(schedule) - 1)])
                if patience <= 0.0 or waited + wait_sec > patience:
                    # Sabır bütçesi yok/doldu: yukarı çıkar, çağıran `stopped`
                    # (yeniden başlatılabilir) durumuna alır — `failed` değil.
                    raise
                attempt += 1
                waited += wait_sec
                mins, secs = divmod(int(round(wait_sec)), 60)
                human_wait = (
                    f"{mins} dk {secs} sn"
                    if mins and secs
                    else (f"{mins} dk" if mins else f"{wait_sec:.0f} sn")
                )
                line = (
                    "⏳ Agent oturumuna bağlanılamadı "
                    f"({type(exc).__name__}); koşu durdurulmuyor, {human_wait} "
                    f"sonra yeniden denenecek (deneme {attempt}, kalan sabır "
                    f"{max(0.0, patience - waited) / 60:.0f} dk)."
                )
                self._emit_progress(line)
                if attempt == 1:
                    # İlk kesintide kullanıcıya haber ver: aksi hâlde `/simdi`
                    # sonrası ekran sessiz kalıyor ve "başlamadı" sanılıyor.
                    await self._notify_telegram(
                        "\n".join(
                            [
                                "⏳ Agent'a bağlanılamadı — koşu DURMADI",
                                *self._project_header_lines(),
                                f"Neden: {type(exc).__name__}",
                                f"Plan: {human_wait} sonra yeniden denenecek "
                                f"(kalan sabır {max(0.0, patience - waited) / 60:.0f} dk).",
                                "Sürmek için bir şey yapmanız gerekmiyor; "
                                "`/durum` ile izleyebilirsiniz.",
                            ]
                        ),
                        kind="critical",
                    )
                if not await self._sleep_interruptible(wait_sec):
                    raise

    async def _send_turn_with_retries(
        self, outgoing: str, *, turn: int | None = None
    ) -> AgentMessage | None:
        """Ajan turunu geçici hatada yeniden dener; olmazsa koşuyu duraklatır.

        Dönen `None`, koşunun `stopped` durumuna alındığını bildirir (yeniden
        başlatılabilir; tur geçmişi ve hafıza korunur).

        İki ayrı bekleme politikası vardır:

        * **Ağ/akış hatası** (`UpstreamTimeout`/`Network`/`Protocol`): koşu
          durdurulmaz; `agent_retry_schedule` (30/60/120/300/600 sn) ile kademeli
          beklenir ve aynı tur tekrar denenir. Toplam bekleme
          `agent_patience_seconds` (vars. 30 dk) bütçesini aşarsa koşu `stopped`
          olur (tur geçmişi korunur, `/devam` ile sürer). Bütçe 0 ise yalnız
          `max_transient_turn_retries` hızlı deneme yapılır (eski davranış).
        * **Kota (429)**: dış trafik hesabı doldurmuş olabilir; koşuyu hemen
          öldürmek "ajan modu gereksiz yere durduruldu" demekti. Kota penceresi
          (`quota_wait_schedule`, vars. 5/15/30 dk) beklenir ve tur yeniden
          denenir. Bekleme `/durdur` ile kesilebilir.

        Kimlik reddi ve captcha beklemez: yeniden denemek kilidi uzatır, koşu
        `stopped` olur ve `/devam` ile sürer.
        """
        attempts = max(0, self.config.max_transient_turn_retries)
        quota_schedule = tuple(self.config.quota_wait_schedule)
        quota_attempt = 0
        attempt = 0
        waited = 0.0
        last_exc: BaseException | None = None
        while True:
            def _delta(delta: Any) -> None:
                self._note_agent_activity(delta)
                if self.on_agent_delta is not None:
                    self.on_agent_delta(delta)
                # Heartbeat uyandırıcıyı ana döngüde bırakmak yerine buradan
                # tetiklemek yeterli: tur bekleyişi tek bir await içinde.
                now = time.monotonic()
                due = TURN_HEARTBEAT_SECONDS > 0 and (
                    now - self._last_heartbeat >= TURN_HEARTBEAT_SECONDS
                )
                silent_due = (
                    SILENT_TURN_NOTICE_SECONDS > 0
                    and now - self._last_agent_signal >= SILENT_TURN_NOTICE_SECONDS
                    and now - self._last_silent_notice >= SILENT_TURN_NOTICE_SECONDS
                    and self._silence_notices_this_turn < SILENT_NOTICE_MAX_PER_TURN
                )
                if due or silent_due:
                    with contextlib.suppress(RuntimeError):
                        asyncio.get_running_loop().create_task(self._heartbeat_tick())

            _on_sent, _is_send_accepted = self._make_send_hooks(turn)

            watchdog = asyncio.create_task(
                self._warn_if_send_stalls(_is_send_accepted, turn=turn)
            )
            try:
                return await self._call_agent_send(
                    outgoing, on_delta=_delta, on_sent=_on_sent
                )
            except UpstreamException as exc:
                last_exc = exc
                if isinstance(exc, UpstreamQuotaExceeded) and quota_attempt < len(
                    quota_schedule
                ):
                    wait_sec = max(0.0, float(quota_schedule[quota_attempt]))
                    quota_attempt += 1
                    self._emit_progress(
                        "⏳ Upstream kotası doldu (dış trafik hesabı doldurmuş "
                        f"olabilir); koşu durdurulmuyor, {wait_sec / 60:.0f} dk "
                        f"beklenip aynı tur yeniden denenecek "
                        f"({quota_attempt}/{len(quota_schedule)})."
                    )
                    if not await self._sleep_interruptible(wait_sec):
                        return None
                    continue
                if not self._is_transient_turn_error(exc):
                    break
                schedule = tuple(self.config.agent_retry_schedule) or (30.0,)
                patience = max(0.0, float(self.config.agent_patience_seconds))
                if patience <= 0.0 and attempt >= attempts:
                    # Sabır bütçesi kapalı: eski davranış (hızlı denemeler sonra dur).
                    break
                wait_sec = max(0.0, schedule[min(attempt, len(schedule) - 1)])
                if patience > 0.0 and waited + wait_sec > patience:
                    break
                attempt += 1
                waited += wait_sec
                mins, secs = divmod(int(round(wait_sec)), 60)
                human_wait = (
                    f"{mins} dk {secs} sn"
                    if mins and secs
                    else (f"{mins} dk" if mins else f"{wait_sec:.0f} sn")
                )
                self._emit_progress(
                    f"⏳ Geçici Agent hatası ({type(exc).__name__}); koşu durdurulmuyor, "
                    f"{human_wait} sonra aynı tur yeniden denenecek "
                    f"(deneme {attempt}, kalan sabır {max(0.0, patience - waited) / 60:.0f} dk)."
                )
                if not await self._sleep_interruptible(wait_sec):
                    return None
            finally:
                watchdog.cancel()

        if last_exc is None:
            return None
        self.state.status = "stopped"
        captcha_stop = isinstance(last_exc, RecaptchaRejected)
        auth_stop = isinstance(last_exc, UpstreamAuthRejected)
        if captcha_stop or auth_stop:
            self.state.stop_reason = (
                "Agent oturumu reddedildi (reCAPTCHA/kimlik); taze /agent_curl "
                "yükleyip /devam yazınca kaldığı yerden sürer: "
                f"{_summarize_one_line(str(last_exc), 200)}"
            )
        else:
            self.state.stop_reason = (
                "Agent turu tamamlanamadı (ağ/akış hatası); taze cURL ile /devam "
                "yazınca kaldığı yerden sürer: "
                f"{_summarize_one_line(str(last_exc), 200)}"
            )
        self.state.error_detail = str(last_exc)[:1000]
        self._persist_state()
        self._emit_progress(
            "⏸️ Otopilot duraklatıldı; taze Agent cURL ile /devam yazınca "
            "kaldığı yerden sürer."
        )
        await self._notify_telegram(
            kind="critical",
            text="\n".join(
                [
                    "🔐 Otopilot duraklatıldı (Agent oturumu reddedildi)"
                    if (captcha_stop or auth_stop)
                    else "⏸️ Otopilot duraklatıldı (geçici olmayan Agent hatası)",
                    *self._project_header_lines(),
                    f"Tur: {self.state.current_turn}",
                    f"Neden: {self.state.stop_reason}",
                    f"Kaldığı yerden sürdürmek için: /devam {self.state.run_id}",
                ]
            )
        )
        return None

    def _make_send_hooks(
        self, turn: int | None
    ) -> tuple[Callable[[str, int | None], None], Callable[[], bool]]:
        """Tur başına "kabul edildi mi?" sinyali.

        `send_and_wait` sunucudan 200 + `seq` aldığında `on_sent` çağırır; nöbetçi
        bu bayrağa bakıp sessizliği kritik uyarıya çevirir.
        """
        flag = {"done": False}

        def on_sent(message_id: str, seq: int | None) -> None:
            flag["done"] = True
            if not message_id:
                # Kabul sinyali vermeyen ajan vekili: yalan söyleme, sus.
                self._turn_activity = "talimat gönderildi"
                return
            self._turn_activity = (
                f"talimat kabul edildi (seq={seq})"
                if seq is not None
                else "talimat kabul edildi"
            )
            self._last_agent_signal = time.monotonic()
            self._emit_progress(
                f"📨 Tur {turn if turn is not None else '-'}: talimat Agent "
                "tarafından kabul edildi; yanıt bekleniyor."
            )

        def is_accepted() -> bool:
            return bool(flag["done"])

        return on_sent, is_accepted

    async def _call_agent_send(
        self,
        outgoing: str,
        *,
        on_delta: Callable[[Any], None],
        on_sent: Callable[[str, int | None], None],
    ) -> Any:
        """`send_and_wait` çağrısı; `on_sent` desteklemeyen ajanlarda güvenli düşüş."""
        if self._agent_supports_on_sent():
            return await self.agent.send_and_wait(
                outgoing, on_delta=on_delta, on_sent=on_sent
            )
        # Vekil/test ajanları kabul sinyali vermez: nöbetçi yanlış alarm
        # vermesin diye "kabul" varsayılır, `seq` bilinmediği için sessiz işaret.
        on_sent("", None)
        return await self.agent.send_and_wait(outgoing, on_delta=on_delta)

    def _agent_supports_on_sent(self) -> bool:
        cached = getattr(self, "_on_sent_supported", None)
        if cached is None:
            cached = _accepts_keyword(self.agent.send_and_wait, "on_sent")
            self._on_sent_supported = cached
        return bool(cached)

    async def _warn_if_send_stalls(
        self, is_accepted: Callable[[], bool], *, turn: int | None
    ) -> None:
        """Talimat kabul edilmezse sessiz kalma: kritik Telegram uyarısı."""
        try:
            await asyncio.sleep(AGENT_SEND_ACK_SECONDS)
        except asyncio.CancelledError:
            return
        if is_accepted() or self._stop_requested:
            return
        logger.warning(
            "autopilot_send_not_accepted",
            run_id=self.state.run_id,
            turn=turn,
            seconds=AGENT_SEND_ACK_SECONDS,
        )
        await self._notify_telegram(
            kind="critical",
            text="\n".join(
                [
                    "⏳ Agent'a talimat iletilemedi — koşu hâlâ deniyor",
                    *self._project_header_lines(),
                    f"Tur: {turn if turn is not None else '-'} · "
                    f"{AGENT_SEND_ACK_SECONDS / 60:.0f} dk oldu, sunucudan kabul yanıtı yok",
                    "Muhtemel neden: sohbette bitmemiş bir tur ya da ağ beklemesi.",
                    "Yapılacak: Arena sohbetindeki çalışan turu durdurun; "
                    "sürmezse taze /agent_curl yükleyip /devam yazın.",
                    f"Sürdürmek için: /devam {self.state.run_id}",
                ]
            ),
        )

    async def _sleep_gap(self) -> None:
        if self._stop_requested:
            return
        hi = self.config.gap_max_seconds
        lo = self.config.gap_min_seconds
        if hi <= 0:
            return
        delay = lo if hi <= lo else random.uniform(lo, hi)
        if delay > 0:
            await self._sleep_interruptible(delay)

    def _next_step_line(self) -> str:
        """Hafızadaki yol haritasından **sıradaki tek** maddeyi seçer.

        Amaç: `max` her turda yeni sohbet açtığı için "ne yapılacaktı?" sorusunun
        cevabını kendisi uydurup yapılmış işi tekrar istemesi. Burada tek satır
        verilir; birden fazla madde verilirse kapsam yeniden genişliyor.
        """
        for raw_line in (self.state.memory_summary or "").splitlines():
            line = raw_line.strip()
            if not line.startswith(("-", "*", "•")):
                continue
            head = line[:6].lower()
            if "[x]" in head or "✅" in head:
                continue
            if "[ ]" in head:
                body = line.lstrip("-*• ").strip()
                body = re.sub(r"^(?:\[[ xX]\]|✅)\s*", "", body).strip()
                if body:
                    return f"- {body}"
        return ""

    def _build_digests(self) -> list[TurnDigest]:
        out: list[TurnDigest] = []
        for rec in self.state.turns:
            tools_brief = (
                f"{rec.tool_count} araç ({rec.bash_count} bash, {rec.error_tool_count} hata)"
                if rec.tool_count
                else "0 araç (yalnız metin)"
            )
            out.append(
                TurnDigest(
                    turn=rec.turn,
                    phase=rec.phase,
                    max_summary=_summarize_one_line(rec.sent_to_agent, 120),
                    agent_tools_summary=tools_brief,
                )
            )
        return out

    def _local_report_body(self) -> str:
        """Teslim özetini **yerelde** kurar: hedefler, kanıt, kalan işler.

        Rapor için dış karar motoruna (Max) hiç sorulmaz; Agent yavaş/yanıtsız
        kalsa bile teslim mesajı saniyeler içinde hazır olur. İçerik yalnız
        gerçek tur kayıtlarından (kanıt metinleri) ve kontrol listesinden gelir.
        """
        lines: list[str] = []
        accepted = self.state.goal_history[-5:]
        if accepted:
            lines.append("✅ Kabul edilen hedefler:")
            for item in accepted:
                goal = _summarize_one_line(item.get("goal", ""), 120)
                evidence = _summarize_one_line(item.get("evidence", ""), 120)
                cycle = item.get("cycle", "?")
                lines.append(
                    f"• Hedef {cycle}: {goal}" + (f" — kanıt: {evidence}" if evidence else "")
                )
            lines.append("")

        recent = [rec for rec in self.state.turns if rec.sandbox_evidence.strip()][-3:]
        if recent:
            lines.append("🔬 Son kanıt:")
            for rec in recent:
                evidence = _summarize_one_line(rec.sandbox_evidence, 140)
                lines.append(f"• Tur {rec.turn} [{_phase_short(rec.phase)}]: {evidence}")
            lines.append("")

        pending: list[str] = []
        for raw_line in (self.state.memory_summary or "").splitlines():
            line = raw_line.strip()
            head = line[:6].lower()
            if "[ ]" in head or "bekliyor" in line.lower():
                body = re.sub(r"^[-*•]\s*(\[[ xX]\])?\s*", "", line).strip()
                if body:
                    pending.append(f"• {_summarize_one_line(body, 110)}")
        if pending:
            lines.append("📌 Kalan işler:")
            lines.extend(pending[:5])

        if not lines:
            return ""
        if self.state.stop_reason.strip():
            lines.append("")
            lines.append(f"🧾 Durum: {_summarize_one_line(self.state.stop_reason, 240)}")
        return "\n".join(lines)

    def _project_header_lines(self) -> list[str]:
        lines = [
            f"Run: {self.state.run_id}",
            f"Proje: {_summarize_one_line(self.state.project_idea, 100)}",
        ]
        if self.state.agent_url:
            lines.append(f"Agent: {self.state.agent_url}")
        else:
            lines.append(f"Agent Sohbet: {self.state.chat_id}")
        return lines

    @staticmethod
    def _is_fatal_max_error(exc: Exception) -> bool:
        """Beklemekle düzelmeyecek kalıcı kimlik/sürüm/yapılandırma hatalarını ayırır.

        Not: `429` (`prompt failed` / hız sınırı / kota), `/v1/ask 'problem'` ve
        `recaptcha_rejected` üretim ölçümlerinde bekleyince kendiliğinden geçtiği
        için kalıcı ölüm sayılmaz; kademeli soğuma ile beklenir.
        """
        lowered = str(exc).lower()
        if any(
            marker in lowered
            for marker in (
                "401",
                "409",
                "400",
                "404",
                "unauthorized",
                "invalid_api_key",
                "authentication",
                "refresh_required",
                "model_not_found",
                "invalid_request",
            )
        ):
            return True
        return "403" in lowered and "recaptcha" not in lowered and "captcha" not in lowered

    async def _complete_max_safe(self, *, system_prompt: str, user_prompt: str) -> str:
        """`max` hız sınırı (`429` / `/v1/ask problem` / geçici yoğunluk) verdiğinde
        güm güm istek atıp hesabı zorlamak yerine kademeli dinlenip devam eder.

        Sabır bütçesi (`max_bridge_patience_seconds`, vars. 3 saat): soğuma
        takvimi bir kez tükenince koşu **ölmez**. Takvim döngüye alınır ve dış
        servis (base URL + şifre doğru olsa bile) geçici olarak hata döndürdüğü
        sürece beklenir. Bütçe dolunca `MaxBridgeError` fırlar; çağıran taraf
        bunu `failed` değil **duraklatma** (`stopped`, `/devam`) olarak işler.
        """
        schedule = tuple(self.config.max_cooldown_schedule) or (60.0,)
        patience = max(0.0, float(self.config.max_bridge_patience_seconds))
        if self._max_outage_started_at <= 0.0:
            self._max_outage_started_at = time.monotonic()
        deadline = self._max_outage_started_at + patience
        attempt = 0
        while True:
            try:
                reply = await self.max_bridge.complete(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                )
            except MaxBridgeError as exc:
                if (
                    self._stop_requested
                    or self._is_fatal_max_error(exc)
                    or self._deadline_reached()
                    or (patience > 0 and time.monotonic() >= deadline)
                ):
                    raise
                # Takvim tükendiyse son basamağı döngüye al: hata geçiciyse
                # (dış servis 5xx/429/boş yanıt) koşu ayakta kalır.
                if patience <= 0 and attempt >= len(schedule):
                    # Sabır bütçesi yok: takvim bir kez denenir, sonra hata
                    # yukarı çıkar (çağıran yerel motora geçer ya da duraklatır).
                    # Aksi hâlde 0 sn beklemeli sonsuz döngü oluşuyordu.
                    raise
                wait_sec = max(0.0, float(schedule[min(attempt, len(schedule) - 1)]))
                attempt += 1
                mins, secs = divmod(int(round(wait_sec)), 60)
                human_wait = (
                    f"{mins} dk {secs} sn"
                    if mins and secs
                    else (f"{mins} dk" if mins else f"{wait_sec:.0f} sn")
                )
                remaining = max(0.0, deadline - time.monotonic())
                logger.warning(
                    "autopilot_max_cooldown_wait",
                    run_id=self.state.run_id,
                    attempt=attempt,
                    wait_seconds=wait_sec,
                    patience_left_seconds=round(remaining, 1),
                    reason=str(exc),
                )
                self._emit_progress(
                    f"⏳ Max geçici hata/yoğunluk bildirdi; hesabı zorlamamak için "
                    f"{human_wait} dinlenip kaldığı yerden devam edilecek "
                    f"(deneme {attempt}, kalan sabır {remaining / 60:.0f} dk)..."
                )
                completed_sleep = await self._sleep_interruptible(wait_sec)
                if not completed_sleep:
                    raise MaxBridgeError("Dinlenme sırasında durdurma istendi.") from exc
                continue
            self._max_outage_started_at = 0.0
            return reply

    async def _pause_on_service_outage(
        self,
        exc: BaseException,
        *,
        service: str = "Agent",
        headline: str = "⏸️ ApiWrapper Autopilot duraklatıldı (dış servis yanıt vermedi)",
    ) -> AutopilotRunState:
        """Dış servis (Agent ya da karar köprüsü) cevap vermediğinde **öldürmeden** duraklatır.

        Canlı doğrulamada görülen kusur: Agent `connect()` ağ hatası verdiğinde
        koşu `failed` (kırmızı alarm) oluyordu — oysa bu geçici bir ağ/DNS
        sorunudur. Artık `stopped` olur: tur geçmişi, hafıza ve Agent sohbeti
        korunur, `/devam` ile aynı yerden sürer.
        """
        self._persist_state()
        if self._stop_requested:
            return await self._finish_stopped("Kullanıcı tarafından durduruldu.")
        self.state.status = "stopped"
        self.state.stop_reason = (
            f"{service} geçici olarak cevap veremedi; koşu silinmedi. "
            f"Kaldığı yerden sürdürmek için: /devam {self.state.run_id} "
            f"({_summarize_one_line(str(exc), 160)})"
        )
        self.state.error_detail = _summarize_one_line(str(exc), 900)
        self._persist_state()
        self._emit_progress(
            f"⏸️ {service} cevap veremedi; otopilot duraklatıldı (tur geçmişi "
            "korundu, /devam ile sürer)."
        )
        await self._notify_telegram(
            "\n".join(
                [
                    headline,
                    *self._project_header_lines(),
                    f"Tur: {self.state.current_turn}",
                    f"Neden: {_summarize_one_line(str(exc), 200)}",
                    f"Sürdürmek için: /devam {self.state.run_id}",
                    "Not: bu geçici bir ağ/servis sorunudur; koşu ve Agent sohbeti "
                    "olduğu gibi duruyor.",
                ]
            ),
            kind="critical",
        )
        return self.state

    async def _pause_on_max_outage(self, exc: MaxBridgeError) -> AutopilotRunState:
        """Max karar motoru cevap veremediğinde koşuyu **öldürmeden** duraklatır.

        Kullanıcı sözleşmesi: "ajan modu gereksiz yere durdurulmamalı". Dış
        servis geçici olarak hata döndürdüğünde tur geçmişi, hafıza ve Agent
        sohbeti korunur; koşu `failed` (kırmızı alarm) olmaz, `stopped` olur ve
        `/devam` ile aynı yerden sürer. Durdurma istenmişse neden o yazılır.
        """
        self._persist_state()
        if self._stop_requested:
            return await self._finish_stopped("Kullanıcı tarafından durduruldu.")
        self.state.status = "stopped"
        self.state.stop_reason = (
            "Max karar motoru geçici olarak cevap veremedi; koşu silinmedi. "
            f"Kaldığı yerden sürdürmek için: /devam {self.state.run_id} "
            f"({_summarize_one_line(str(exc), 160)})"
        )
        self.state.error_detail = _summarize_one_line(str(exc), 900)
        self._persist_state()
        self._emit_progress(
            "⏸️ Max cevap veremedi; otopilot duraklatıldı (tur geçmişi korundu, "
            "/devam ile sürer)."
        )
        await self._notify_telegram(
            "\n".join(
                [
                    "⏸️ ApiWrapper Autopilot duraklatıldı (Max yanıt vermedi)",
                    *self._project_header_lines(),
                    f"Tur: {self.state.current_turn}",
                    f"Neden: {_summarize_one_line(str(exc), 200)}",
                    f"Sürdürmek için: /devam {self.state.run_id}",
                    "Not: base URL ve şifre doğruysa bu genellikle dış servisin "
                    "geçici hatasıdır; koşu ve Agent sohbeti olduğu gibi duruyor.",
                ]
            ),
            kind="critical",
        )
        return self.state

    async def _ask_max_for_kickoff(
        self,
        *,
        existing_reply: AgentMessage | None = None,
    ) -> MaxDecision:
        if self._local_engine is not None:
            decision = self._local_engine.kickoff(
                max_turns=self.config.max_turns,
                planned_turns=self.state.planned_turns,
                deadline_note=self._remaining_seconds_note(),
            )
            self._apply_product_state(decision)
            if not self.state.active_goal:
                self.state.active_goal = decision.active_goal
            if self.state.goal_cycle == 0:
                self.state.goal_cycle = 1
            if self.config.auto_turns and decision.planned_turns is not None:
                low_floor = min(AUTO_PLAN_MIN_TURNS, self.config.max_turns)
                self.state.planned_turns = max(
                    low_floor, min(self.config.max_turns, decision.planned_turns)
                )
            return decision
        try:
            return await self._ask_max_for_kickoff_max(existing_reply=existing_reply)
        except MaxBridgeError as exc:
            if not self.config.local_fallback_on_outage or self._stop_requested:
                raise
            self._switch_to_local_engine(str(exc))
            return await self._ask_max_for_kickoff(existing_reply=existing_reply)

    async def _ask_max_for_kickoff_max(
        self,
        *,
        existing_reply: AgentMessage | None = None,
    ) -> MaxDecision:
        existing_ev = (
            format_sandbox_evidence(existing_reply)
            if existing_reply is not None and existing_reply.tools
            else ""
        )
        existing_txt = (
            existing_reply.text
            if existing_reply is not None and existing_ev
            else ""
        )
        user_prompt = build_kickoff_user_prompt(
            project_idea=self.state.project_idea,
            max_turns=self.config.max_turns,
            min_turns=self._current_min_turns(),
            auto_turns=self.config.auto_turns,
            existing_agent_reply=existing_txt,
            existing_sandbox_evidence=existing_ev,
        )
        raw = await self._complete_max_safe(
            system_prompt=MAX_SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        decision = parse_max_decision(raw, fallback_memory=self.state.memory_summary)
        self._apply_product_state(decision)
        if not self.state.active_goal:
            self.state.active_goal = "Çekirdek ürün akışını çalışır ve kanıtlanmış hale getir."
        if self.state.goal_cycle == 0:
            self.state.goal_cycle = 1
        if self.config.auto_turns and decision.planned_turns is not None:
            low_floor = min(AUTO_PLAN_MIN_TURNS, self.config.max_turns)
            self.state.planned_turns = max(
                low_floor, min(self.config.max_turns, decision.planned_turns)
            )
        if (
            decision.status in {"TAMAMLANDI", "HEDEF_TAMAM"}
            or not decision.message_to_agent.strip()
        ):
            # Başlangıçta henüz hiçbir tur çalışmadan TAMAMLANDI dönülemez
            decision = MaxDecision(
                status="DEVAM",
                phase="1_VIZYON_VE_CEKIRDEK",
                evaluation=decision.evaluation or "Başlangıç vizyon ve çekirdek adımı.",
                updated_memory=decision.updated_memory or self.state.memory_summary,
                message_to_agent=(
                    decision.message_to_agent.strip()
                    or (
                        f"Bu projeyi ('{self.state.project_idea}') sıradan bir şablon "
                        "olmaktan çıkarıp özgün ve derinlikli bir ürün olarak kuralım. "
                        "Önce çalışma dizinini incele, ardından gerçek veri katmanını, "
                        "karakterli arayüz iskeletini, gerçekçi Türkçe başlangıç "
                        "verilerini ve çalışan çekirdek akışı kurup doğrula."
                    )
                ),
                raw_response=decision.raw_response,
                planned_turns=decision.planned_turns,
            )
        return decision

    @staticmethod
    def _is_waf_html_block(exc: Exception) -> bool:
        """Render/Cloudflare güvenlik duvarının HTML `403 <title>Blocked</title>` yanıtı mı?"""
        lowered = str(exc).lower()
        return "403" in lowered and (
            "<title>blocked</title>" in lowered or "<!doctype html" in lowered
        )

    async def _ask_max_for_next_step(
        self,
        *,
        completed_turns: int,
        last_sent: str,
        agent_reply: AgentMessage,
        sandbox_evidence: str,
        anti_loop_warning: str = "",
        early_exit_rejection_note: str = "",
    ) -> MaxDecision:
        has_blocker = any(t.is_interactive_blocker for t in agent_reply.tools) or (
            "ETKİLEŞİM ENGELİ" in sandbox_evidence
        )
        if self._local_engine is not None:
            decision = self._local_engine.next_step(
                completed_turns=completed_turns,
                max_turns=self.config.max_turns,
                # Olgunluk kapısı: yerel motor `TAMAMLANDI`yı asgari tur
                # sayısından önce üretmesin (yoksa orkestratör onu reddedip
                # Max-formatlı yedek talimata düşüyordu).
                planned_turns=max(
                    self.state.planned_turns, self._current_min_turns()
                ) or self.config.max_turns,
                current_phase=self.state.current_phase,
                agent_reply_text=agent_reply.text,
                sandbox_evidence=sandbox_evidence,
                has_blocker=has_blocker,
                anti_loop_warning=anti_loop_warning,
            )
            self._apply_product_state(decision)
            return decision
        try:
            return await self._ask_max_for_next_step_max(
                completed_turns=completed_turns,
                last_sent=last_sent,
                agent_reply=agent_reply,
                sandbox_evidence=sandbox_evidence,
                anti_loop_warning=anti_loop_warning,
                early_exit_rejection_note=early_exit_rejection_note,
            )
        except MaxBridgeError as exc:
            if not self.config.local_fallback_on_outage or self._stop_requested:
                raise
            self._switch_to_local_engine(str(exc))
            return await self._ask_max_for_next_step(
                completed_turns=completed_turns,
                last_sent=last_sent,
                agent_reply=agent_reply,
                sandbox_evidence=sandbox_evidence,
                anti_loop_warning=anti_loop_warning,
                early_exit_rejection_note=early_exit_rejection_note,
            )

    async def _ask_max_for_next_step_max(
        self,
        *,
        completed_turns: int,
        last_sent: str,
        agent_reply: AgentMessage,
        sandbox_evidence: str,
        anti_loop_warning: str = "",
        early_exit_rejection_note: str = "",
    ) -> MaxDecision:
        has_blocker = any(t.is_interactive_blocker for t in agent_reply.tools) or (
            "ETKİLEŞİM ENGELİ" in sandbox_evidence
        )
        next_turn_label = min(completed_turns + 1, self.config.max_turns)
        user_prompt = build_turn_user_prompt(
            project_idea=self.state.project_idea,
            turn=next_turn_label,
            max_turns=self.config.max_turns,
            current_phase=self.state.current_phase,
            memory_summary=self.state.memory_summary,
            turn_digests=self._build_digests(),
            chained_next_line=self._next_step_line(),
            last_sent_to_agent=last_sent,
            agent_reply_text=agent_reply.text,
            sandbox_evidence=sandbox_evidence,
            anti_loop_warning=anti_loop_warning,
            completed_turns=completed_turns,
            min_turns=self._current_min_turns(),
            planned_turns=self.state.planned_turns or None,
            auto_turns=self.config.auto_turns,
            active_goal=self.state.active_goal,
            learnings=self.state.learnings,
            idea_ledger=self.state.idea_ledger,
            timed_mission=self._timed_mission,
            has_interactive_blocker=has_blocker,
            early_exit_rejection_note=early_exit_rejection_note,
        )
        try:
            raw = await self._complete_max_safe(
                system_prompt=MAX_SYSTEM_PROMPT,
                user_prompt=user_prompt,
            )
        except MaxBridgeError as exc:
            if not self._is_waf_html_block(exc) or self._stop_requested:
                raise
            logger.warning("autopilot_waf_block_compact_retry", run_id=self.state.run_id)
            fallback_prompt = build_turn_user_prompt(
                project_idea=self.state.project_idea,
                turn=next_turn_label,
                max_turns=self.config.max_turns,
                current_phase=self.state.current_phase,
                memory_summary=self.state.memory_summary,
                turn_digests=self._build_digests(),
                last_sent_to_agent="",
                agent_reply_text="(Ajan turu tamamladı; yalnız sayısal sandbox karnesi iletildi.)",
                sandbox_evidence=sandbox_evidence,
                anti_loop_warning=anti_loop_warning,
                completed_turns=completed_turns,
                min_turns=self._current_min_turns(),
                planned_turns=self.state.planned_turns or None,
                auto_turns=self.config.auto_turns,
                active_goal=self.state.active_goal,
                learnings=self.state.learnings,
                idea_ledger=self.state.idea_ledger,
                timed_mission=self._timed_mission,
                has_interactive_blocker=has_blocker,
                early_exit_rejection_note=early_exit_rejection_note,
            )
            raw = await self._complete_max_safe(
                system_prompt=MAX_SYSTEM_PROMPT,
                user_prompt=fallback_prompt,
            )
        decision = parse_max_decision(raw, fallback_memory=self.state.memory_summary)
        self._apply_product_state(decision)
        return decision

    async def _guard_premature_completion(
        self,
        decision: MaxDecision,
        *,
        completed_turns: int,
        last_sent: str,
        agent_reply: AgentMessage,
        sandbox_evidence: str,
        anti_loop_warning: str = "",
    ) -> MaxDecision:
        """Erken proje kapanışını engeller ve kabul edilen hedefi yeni hedefe bağlar."""
        in_reserve = self._timed_mission and self._in_final_reserve()
        if decision.status == "HEDEF_TAMAM":
            if in_reserve:
                return self._final_hardening_decision(decision)
            return await self._advance_completed_goal(decision)

        min_turns = self._current_min_turns()
        if (
            decision.status == "TAMAMLANDI"
            and self._timed_mission
            and (in_reserve or self._deadline_reached())
        ):
            # Sigorta diliminde/bitişte bağımsız kabul tamamlanabilir.
            return decision
        timed_early_close = (
            self._timed_mission
            and decision.status == "TAMAMLANDI"
            and not self._deadline_reached()
            and not in_reserve
        )
        if (
            decision.status != "TAMAMLANDI"
            or (
                not timed_early_close
                and (
                    completed_turns >= min_turns
                    or completed_turns >= self.config.max_turns
                )
            )
        ):
            return decision

        logger.info(
            "autopilot_premature_completion_intercepted",
            run_id=self.state.run_id,
            completed_turns=completed_turns,
            min_turns=min_turns,
        )
        if decision.updated_memory.strip():
            self.state.memory_summary = decision.updated_memory.strip()

        self._emit_progress(
            f"Tur {completed_turns}: Erken bitirme engellendi "
            f"({completed_turns}/{min_turns} olgunluk kapısı); derinleştirme adımı alınıyor..."
        )
        if timed_early_close:
            rejection_note = (
                "Aktif hedef bitmiş olabilir ama uzun süreli çalışma penceresi sürüyor. "
                "Bütün projeye TAMAMLANDI deme. Bu hedefi HEDEF_TAMAM olarak kabul et; "
                "çalışırken öğrenilenlerden ürünün çekirdek vaadiyle tutarlı en değerli "
                "yeni hedefi SONRAKI_HEDEF içine seç ve onu başlatan AJANA_MESAJ üret."
            )
        else:
            rejection_note = (
                f"Az önce {completed_turns}. tur sonunda erken TAMAMLANDI verdin; "
                f"asgari ürün olgunluk kapısı {min_turns} turdur. İlk iskelette kaçma; "
                "imza özellik, UX/uç durum veya gerçek test + canlı sunucu kanıtından "
                "sıradakini DEVAM ve dolu AJANA_MESAJ ile üret."
            )
        retried = await self._ask_max_for_next_step(
            completed_turns=completed_turns,
            last_sent=last_sent,
            agent_reply=agent_reply,
            sandbox_evidence=sandbox_evidence,
            anti_loop_warning=anti_loop_warning,
            early_exit_rejection_note=rejection_note,
        )
        if retried.status == "HEDEF_TAMAM":
            return await self._advance_completed_goal(retried)
        if retried.status == "DEVAM" and retried.message_to_agent.strip():
            return retried

        # Çok nadir durumda ikinci denemede bile erken bitirmeye diretirse güvenli derinleştirme:
        return MaxDecision(
            status="DEVAM",
            phase="2_YARATICI_DERINLIK",
            evaluation=(
                retried.evaluation
                or f"Olgunluk kapısı ({completed_turns}/{min_turns}) nedeniyle derinleştirme turu."
            ),
            updated_memory=retried.updated_memory or self.state.memory_summary,
            message_to_agent=build_early_exit_fallback_instruction(
                project_idea=self.state.project_idea,
                completed_turns=completed_turns,
                max_turns=self.config.max_turns,
            ),
            raw_response=retried.raw_response,
        )

    def _final_hardening_decision(self, decision: MaxDecision) -> MaxDecision:
        """Son dilimde yeni kapsam açtırmaz; doğrulama ve stabil teslim istetir."""
        self._emit_progress(
            "🛡️ Teslim öncesi sigorta dilimi: yeni hedef yerine doğrulama ve sağlamlaştırma."
        )
        if decision.status == "HEDEF_TAMAM" and self.state.active_goal:
            self.state.goal_history.append(
                {
                    "cycle": str(self.state.goal_cycle or 1),
                    "goal": self.state.active_goal,
                    "evidence": decision.evaluation,
                    "learnings": decision.learnings or self.state.learnings,
                    "idea_ledger": decision.idea_ledger or self.state.idea_ledger,
                    "next_goal_rationale": decision.raw_response[-400:],
                    "completed_at": _utc_iso(),
                }
            )
            self.state.goal_cycle = max(1, self.state.goal_cycle) + 1
        self._apply_product_state(decision)
        self.state.active_goal = (
            "Teslim öncesi regresyon, güvenlik, performans ve çalıştırma doğrulaması"
        )
        decision.status = "DEVAM"
        decision.active_goal = self.state.active_goal
        decision.message_to_agent = build_early_exit_fallback_instruction(
            project_idea=self.state.project_idea,
            completed_turns=len(self.state.turns),
            max_turns=self.config.max_turns,
        )
        self._persist_state()
        return decision

    def _auto_extend_on_turn_limit(self) -> bool:
        """Tur tavanı dolduğunda ürün bitmediyse otomatik olarak tur ekler.

        Yalnız `auto_turns` koşularında ve uzatma hakkı varken çalışır; sabit
        tavan seçen kullanıcıya sürpriz yapılmaz.
        """
        if not self.config.auto_turns or self._stop_requested:
            return False
        if not self.config.can_extend_turns():
            return False
        try:
            self.config.extend_turns(TURN_LIMIT_AUTO_EXTEND)
        except ValueError:
            return False
        self.state.max_turns = self.config.max_turns
        self.state.turn_extensions = self.config.turn_extensions
        self._persist_state()
        return True

    async def _recover_from_stuck(
        self,
        decision: MaxDecision,
        *,
        completed_turns: int,
        last_sent: str,
        agent_reply: AgentMessage,
        sandbox_evidence: str,
        anti_loop_warning: str = "",
    ) -> MaxDecision | None:
        """`TAKILDI` kararını koşuyu öldürmeden kurtarmayı dener.

        Tek bir kötü karar 8 saatlik geceyi bitirmemeli. Önce `max`'a "sorunu
        küçült, farklı taktik" notuyla bir kez daha sorulur; kurtarma hakkı
        bittiyse koşu `failed` yerine `stopped` durumuna alınır (yeniden
        başlatılabilir kalır) ve `None` döner.
        """
        reason = decision.evaluation or "Max ilerleme sağlanamadığını bildirdi."
        if (
            self.state.stuck_recoveries < self.config.max_stuck_recoveries
            and not self._stop_requested
            and completed_turns < self.config.max_turns
        ):
            self.state.stuck_recoveries += 1
            self._persist_state()
            self._emit_progress(
                f"♻️ Tur {completed_turns}: Max 'TAKILDI' dedi; koşu kapatılmadan "
                f"kurtarma turu denenecek ({self.state.stuck_recoveries}/"
                f"{self.config.max_stuck_recoveries})."
            )
            note = (
                "Ajanın son turunda ilerleme sağlanamadı ve sen <DURUM>TAKILDI</DURUM> "
                "verdin. Koşuyu bitirmiyorum. Aynı hatayı tekrarlamak yerine sorunu "
                "KÜÇÜLT: tek bir küçük adım seç, gerekirse önce hatayı yeniden üretip "
                "kök nedeni oku, alternatif kütüphane/yaklaşım dene ve <DURUM>DEVAM</DURUM> "
                "ile net tek bir talimat ver."
            )
            try:
                retried = await self._ask_max_for_next_step(
                    completed_turns=completed_turns,
                    last_sent=last_sent,
                    agent_reply=agent_reply,
                    sandbox_evidence=sandbox_evidence,
                    anti_loop_warning=anti_loop_warning,
                    early_exit_rejection_note=note,
                )
            except MaxBridgeError as exc:
                logger.warning(
                    "autopilot_stuck_recovery_failed",
                    run_id=self.state.run_id,
                    error_type=type(exc).__name__,
                )
                retried = None
            if (
                retried is not None
                and retried.status == "DEVAM"
                and retried.message_to_agent.strip()
            ):
                return retried

        # Kurtarma hakkı bitti (ya da `max` yine takıldı): koşuyu öldürme, duraklat.
        self.state.status = "stopped"
        self.state.stop_reason = reason
        self._emit_progress(f"⏸️ Otopilot duraklatıldı: {_summarize_one_line(reason, 200)}")
        await self._notify_telegram(
            kind="critical",
            text="\n".join(
                [
                    "⏸️ ApiWrapper Autopilot duraklatıldı (koşu silinmedi)",
                    *self._project_header_lines(),
                    f"Tur: {completed_turns}",
                    f"Neden: {_summarize_one_line(reason, 240)}",
                    "Devam: /devam <run_id> (aynı Agent sohbeti, aynı dosyalar)",
                ]
            )
        )
        return None

    async def _finish_stopped(self, reason: str) -> AutopilotRunState:
        self.state.status = "stopped"
        self.state.stop_reason = reason
        self._emit_progress(reason)
        await self._notify_telegram(
            kind="critical",
            text="\n".join(
                [
                    "🛑 ApiWrapper Autopilot durduruldu",
                    *self._project_header_lines(),
                    f"Tamamlanan Tur: {len(self.state.turns)}/{self.config.max_turns}",
                ]
            )
        )
        return self.state

    async def _acquire_night_slot_or_wake(self) -> bool:
        """Gece sıralı yürütme kilidini bekler; `/durdur` veya `/simdi` gelirse anında uyanır.

        Dönüş:
        - ``True``: semafor alındı (iş bitince ``release()`` çağrılmalı).
        - ``False``: semafor alınmadı (ya `/durdur` geldi ya da `/simdi` ile gece kilidi kalktı).
        """
        sem = self._execution_semaphore
        if sem is None or not self.config.respect_night_window:
            return False
        if sem.locked():
            self.state.status = "waiting_window"
            self._emit_progress(
                "⏳ Önceki gece projesinin tamamlanması bekleniyor (sıralı yürütme)..."
            )
        acquire_task = asyncio.create_task(sem.acquire())
        try:
            while not acquire_task.done():
                if self._stop_requested or not self.config.respect_night_window:
                    acquire_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await acquire_task
                    return False
                self._wake_event.clear()
                wait_wake = asyncio.create_task(self._wake_event.wait())
                try:
                    await asyncio.wait(
                        {acquire_task, wait_wake},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if not wait_wake.done():
                        wait_wake.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await wait_wake
            await acquire_task
            if self._stop_requested:
                sem.release()
                return False
            return True
        except BaseException:
            if (
                acquire_task.done()
                and not acquire_task.cancelled()
                and acquire_task.exception() is None
            ):
                sem.release()
            else:
                acquire_task.cancel()
            raise

    async def run(self) -> AutopilotRunState:
        """Otopilot döngüsünü baştan (veya `resume_state`'ten) sonuna dek yürütür."""
        self._verify_separate_accounts()

        if not await self._wait_for_scheduled_start_if_needed():
            return await self._finish_stopped("Planlanan başlangıcı beklerken durduruldu.")
        if self._deadline_reached():
            return await self._finish_deadline()

        # Gece penceresi aktifse ve saat henüz 22:00 olmadıysa hiçbir ağ bağlantısı
        # ve Max çağrısı yapmadan pencere açılışını bekle.
        if not await self._wait_for_night_window_if_needed(stage_note="başlangıç öncesi"):
            return await self._finish_stopped("Gece penceresini beklerken durduruldu.")

        acquired_slot = await self._acquire_night_slot_or_wake()
        if self._stop_requested:
            if acquired_slot and self._execution_semaphore is not None:
                self._execution_semaphore.release()
            return await self._finish_stopped("Sıra beklerken durduruldu.")

        try:
            return await self._run_inside_slot()
        except UpstreamException as exc:
            # Bağlantı/tur dışı ağ hatası (ör. Agent connect sırasında DNS/5xx).
            # Bu bir koşu ölümü değildir: `/devam` ile aynı yerden sürer.
            logger.warning(
                "autopilot_upstream_outage_pause",
                run_id=self.state.run_id,
                error_type=type(exc).__name__,
                detail=str(exc)[:200],
            )
            return await self._pause_on_service_outage(exc)

        except asyncio.CancelledError:
            if self.state.status not in {
                "completed",
                "deadline_reached",
                "max_turns_reached",
                "failed",
            }:
                self.state.status = "stopped"
                if not self.state.stop_reason:
                    self.state.stop_reason = "Kullanıcı tarafından zorla durduruldu."
                self._persist_state()
            raise
        finally:
            if acquired_slot and self._execution_semaphore is not None:
                self._execution_semaphore.release()

    async def _run_inside_slot(self) -> AutopilotRunState:
        if not await self._wait_for_night_window_if_needed(stage_note="sıra alındı"):
            return await self._finish_stopped("Sıra beklerken durduruldu.")

        try:
            # Yerel modda Max köprüsü hiç kurulmaz/açılmaz: dış çağrı yok.
            if self._local_engine is None:
                await self.max_bridge.startup()
            self.state.status = "running"
            self._emit_progress("Agent oturumuna bağlanılıyor...")
            connected_state = await self._connect_with_patience()
            self._emit_progress(f"Agent sohbetine bağlandı (chat_id={self.state.chat_id}).")

            # Eğer önceki koşuda Agent'a talimat gönderildikten sonra (ör. zaman aşımı
            # veya durdurma ile) bağlantı koptuysa ve Agent bulutta o turu bitirdiyse,
            # bitmiş yanıtı `turns` defterine kaydedip aynı turu tekrarlamadan ilerle:
            live_head = connected_state.last_assistant_message
            known_ids = {rec.agent_message_id for rec in self.state.turns if rec.agent_message_id}
            if (
                self.state.pending_turn > len(self.state.turns)
                and self.state.pending_instruction.strip()
                and live_head is not None
                and not live_head.pending
                and live_head.id not in known_ids
            ):
                rec_ev = format_sandbox_evidence(live_head)
                rec_bash = sum(1 for t in live_head.tools if t.tool_name == "bash")
                rec_err = sum(1 for t in live_head.tools if t.is_error)
                self.state.turns.append(
                    AutopilotTurnRecord(
                        turn=self.state.pending_turn,
                        phase=self.state.current_phase,
                        max_status="DEVAM",
                        max_evaluation=self.state.pending_evaluation,
                        sent_to_agent=self.state.pending_instruction,
                        agent_message_id=live_head.id,
                        agent_reply_text=live_head.text,
                        sandbox_evidence=rec_ev,
                        tool_count=len(live_head.tools),
                        bash_count=rec_bash,
                        error_tool_count=rec_err,
                        duration_seconds=live_head.duration_seconds or 0.0,
                        completed_at=_utc_iso(),
                    )
                )
                self.state.pending_turn = 0
                self.state.pending_instruction = ""
                self.state.pending_evaluation = ""
                self._persist_state()

            # Devam (resume) modunda önceki turun son ajan cevabından karar üreterek başla;
            # sıfırdan başlıyorsak 1. tur kickoff talimatını üret ve Akşam Planını gönder.
            next_decision: MaxDecision | None = None
            start_turn = len(self.state.turns) + 1

            if start_turn > self.config.max_turns:
                old_limit = self.config.max_turns
                if self._auto_extend_on_turn_limit():
                    self.state.max_turns = self.config.max_turns
                    self._emit_progress(
                        f"↔️ Önceki {old_limit} turluk zarf dolmuştu; bitmemiş otomatik "
                        f"proje için tavan {self.config.max_turns} tura uzatıldı."
                    )
                else:
                    self.state.status = "max_turns_reached"
                    self.state.stop_reason = "Mevcut tur sayısı azami sınıra zaten ulaşmış."
                    self._emit_progress(self.state.stop_reason)
                    return self.state

            if start_turn == 1:
                self._emit_progress("Tur 1: Max akşam proje planını ve ilk talimatı hazırlıyor...")
                next_decision = await self._ask_max_for_kickoff(
                    existing_reply=connected_state.last_assistant_message
                )
                self.state.evening_plan = (
                    next_decision.evening_plan.strip()
                    or next_decision.updated_memory.strip()
                    or next_decision.evaluation.strip()
                )
                self._persist_state()
                if self.config.auto_turns:
                    estimate = (
                        f"~{self.state.planned_turns} tur plan tahmini · "
                        if self.state.planned_turns
                        else ""
                    )
                    plan_desc = (
                        f"{estimate}Geçerli emniyet zarfı: {self.config.max_turns} "
                        "(kabul yoksa uzar)"
                    )
                else:
                    plan_desc = f"Sabit tur tavanı: {self.config.max_turns}"
                plan_lines = [
                    "🌆 Plan hazır — geliştirme başlıyor",
                    *self._project_header_lines(),
                    f"Plan: {plan_desc} · Tur süresi sınırsız; kabul kanıtları "
                    "tamamlanmadan teslim yok",
                ]
                if self.state.evening_plan:
                    # Plan metni artık 5 satıra zorlanıyor (AMAC/OZELLIK/MIMARI/
                    # ILK_TUR/TUR_SAYISI). Yine de uzun gelirse kırpılır: Telegram
                    # mesajı bir bakışta okunmalı.
                    plan_lines.extend(
                        ["", "📋 Ne yapacağız:", _compact_plan(self.state.evening_plan)]
                    )
                await self._notify_telegram("\n".join(plan_lines), kind="critical")
            else:
                await self._notify_telegram(
                    kind="critical",
                    text="\n".join(
                        [
                            "🔄 ApiWrapper Autopilot kaldığı yerden devam ediyor",
                            *self._project_header_lines(),
                            f"Başlangıç Turu: {start_turn}/{self.config.max_turns}",
                        ]
                    )
                )
                prev = self.state.turns[-1]
                live_msg = connected_state.last_assistant_message
                if live_msg is not None and live_msg.tools:
                    resume_msg = live_msg
                    resume_evidence = format_sandbox_evidence(live_msg)
                    prev.sandbox_evidence = resume_evidence
                    self._persist_state()
                else:
                    resume_msg = AgentMessage(
                        id=prev.agent_message_id,
                        role="assistant",
                        text=prev.agent_reply_text,
                    )
                    resume_evidence = prev.sandbox_evidence
                done_so_far = len(self.state.turns)
                self._emit_progress(f"Tur {start_turn}: Kaldığı yerden Max kararı alınıyor...")
                next_decision = await self._ask_max_for_next_step(
                    completed_turns=done_so_far,
                    last_sent=prev.sent_to_agent,
                    agent_reply=resume_msg,
                    sandbox_evidence=resume_evidence,
                )
                next_decision = await self._guard_premature_completion(
                    next_decision,
                    completed_turns=done_so_far,
                    last_sent=prev.sent_to_agent,
                    agent_reply=resume_msg,
                    sandbox_evidence=resume_evidence,
                )
                if self._deadline_reached():
                    return await self._finish_deadline()
                if next_decision.status == "TAMAMLANDI":
                    self.state.status = "completed"
                    self.state.stop_reason = next_decision.evaluation or "Proje kabul edildi."
                    self._emit_progress("✅ Proje kaldığı yerden tamamlandı ve kabul edildi!")
                    await self._collect_and_dispatch_morning_report(
                        headline="🌅 Sabah Teslim Raporu — Proje Tamamlandı"
                    )
                    return self.state
                if next_decision.status == "TAKILDI":
                    recovered = await self._recover_from_stuck(
                        next_decision,
                        completed_turns=done_so_far,
                        last_sent=prev.sent_to_agent,
                        agent_reply=resume_msg,
                        sandbox_evidence=resume_evidence,
                    )
                    if recovered is None:
                        return self.state
                    next_decision = recovered

            turn = start_turn
            while turn <= self.config.max_turns:
                if self._stop_requested:
                    return await self._finish_stopped("Kullanıcı tarafından durduruldu.")
                if self._deadline_reached():
                    return await self._finish_deadline()

                # Sabah 07:00 olduysa yeni tura girmeden durakla ve 22:00'yi bekle
                if not await self._wait_for_night_window_if_needed(
                    stage_note=f"Tur {turn} öncesi"
                ):
                    return await self._finish_stopped("Gece penceresini beklerken durduruldu.")

                assert next_decision is not None
                self.state.current_turn = turn
                self.state.current_phase = next_decision.phase
                if next_decision.updated_memory.strip():
                    self.state.memory_summary = next_decision.updated_memory.strip()

                if next_decision.status == "TAMAMLANDI":
                    self.state.status = "completed"
                    self.state.stop_reason = (
                        next_decision.evaluation or "Max projeyi kabul etti ve tamamladı."
                    )
                    self._emit_progress(
                        f"✅ Proje tamamlandı (Tur {turn - 1} sonunda kabul edildi)."
                    )
                    await self._collect_and_dispatch_morning_report(
                        headline="🌅 Sabah Teslim Raporu — Proje Tamamlandı"
                    )
                    return self.state

                if next_decision.status == "TAKILDI":
                    self.state.status = "failed"
                    self.state.stop_reason = (
                        next_decision.evaluation
                        or "Max ilerleme sağlanamadığını bildirdi (TAKILDI)."
                    )
                    self._emit_progress(f"⚠️ Otopilot durdu: {self.state.stop_reason}")
                    await self._notify_telegram(
                        kind="critical",
                        text="\n".join(
                            [
                                "⚠️ ApiWrapper Autopilot takıldı",
                                *self._project_header_lines(),
                                f"Tur: {turn}",
                                f"Neden: {_summarize_one_line(self.state.stop_reason, 240)}",
                            ]
                        )
                    )
                    return self.state

                # Ajana gidecek mesajı hazırla:
                # 1. turda tam çalışma/sunucu kurallarını, 2..N turlarında ise her tur
                # kesin ask_user / onay penceresi yasağını otomatik ekle.
                outgoing = next_decision.message_to_agent.strip()
                if self.config.append_guardrails_on_first_turn:
                    if turn == 1:
                        outgoing = outgoing + AGENT_OPERATING_GUARDRAILS
                    elif "ask_user" not in outgoing.lower():
                        outgoing = outgoing + AGENT_FOLLOWUP_NO_ASK_GUARDRAIL

                await self._sleep_gap()
                if self._stop_requested:
                    return await self._finish_stopped("Kullanıcı tarafından durduruldu.")

                self.state.pending_turn = turn
                self.state.pending_instruction = next_decision.message_to_agent.strip()
                self.state.pending_evaluation = next_decision.evaluation
                self._persist_state()

                t0 = time.monotonic()
                self._turn_started_at = t0
                # Sessizlik nöbetçisi tur başında sıfırlanır: yeni tur "yeni sinyal".
                # Saatler `t0`'a kurulur (0.0'a değil): 0.0 "önyükleme anı" demekti;
                # makine 20 dk'dan yeniyse ilk sessizlik notu yutuluyor, 10 dk'dan
                # yeniyse ilk kalp atışı tur satırının hemen ardından (çift mesaj)
                # çıkıyordu. Tur sayaçları tura göre işlemeli.
                self._last_agent_signal = t0
                self._last_silent_notice = t0
                self._last_heartbeat = t0
                self._silence_notices_this_turn = 0
                self._last_heartbeat_signature = None
                self._turn_activity = "talimat gönderiliyor"
                self._emit_progress(
                    f"Tur {turn}/{self.config.max_turns} [{self.state.current_phase}]: "
                    "Talimat Agent'a gönderiliyor ve sandbox çalışması bekleniyor..."
                )
                remaining = self._remaining_seconds()
                if remaining is not None and remaining <= DEADLINE_MIN_TURN_SECONDS:
                    return await self._finish_deadline()
                # İlk turun başlangıcı **kritik**: kullanıcı `/proje` ya da
                # `/simdi` dedikten sonra "gerçekten başladı mı?" sorusunun
                # cevabını anında görmeli. Sonraki turlar milestone frenine tabidir.
                await self._notify_telegram(
                    self._turn_start_line(turn, outgoing),
                    kind="critical" if turn == 1 and not self.state.turns else "milestone",
                )
                agent_reply = await self._send_turn_with_retries(
                    outgoing, turn=turn
                )
                if agent_reply is None:
                    return self.state

                # --- Mikro tur birleştirme -------------------------------------
                # Ajan tek küçük adımda dönüp turu kapatırsa tur numarası
                # ARTMAZ: aynı tur içinde "devam" talimatı gönderilir. Böylece
                # 3-5 dakikalık iş 20 ayrı tura bölünmez (kullanıcı şikâyeti,
                # 2026-12) ve tur bütçesi gerçek iş paketlerine harcanır.
                continuations = 0
                while continuations < MICRO_TURN_MAX_CONTINUATIONS:
                    if self._stop_requested:
                        break
                    micro, micro_reason = is_micro_turn(
                        agent_reply, elapsed=time.monotonic() - t0
                    )
                    if not micro:
                        break
                    before_fingerprint = _evidence_fingerprint(agent_reply)
                    continuations += 1
                    self._emit_progress(
                        f"Tur {turn}: ajan erken durdu ({micro_reason}); "
                        "tur sayılmadı, aynı turda sürdürülüyor "
                        f"({continuations}/{MICRO_TURN_MAX_CONTINUATIONS})."
                    )
                    nudge = build_continuation_nudge(
                        reason=micro_reason,
                        attempt=continuations,
                        limit=MICRO_TURN_MAX_CONTINUATIONS,
                    )
                    extra = await self._send_turn_with_retries(
                        nudge, turn=turn
                    )
                    if extra is None:
                        return self.state
                    agent_reply = merge_agent_replies(agent_reply, extra)
                    if _evidence_fingerprint(agent_reply) == before_fingerprint:
                        # İlerleme yok: dürtmek sadece API ve ajan süresi yakar.
                        self._emit_progress(
                            f"Tur {turn}: dürtme ilerleme üretmedi, tur kapatılıyor."
                        )
                        break

                elapsed = round(time.monotonic() - t0, 2)
                evidence = format_sandbox_evidence(agent_reply)

                bash_count = sum(1 for t in agent_reply.tools if t.tool_name == "bash")
                err_count = sum(1 for t in agent_reply.tools if t.is_error)

                record = AutopilotTurnRecord(
                    turn=turn,
                    phase=self.state.current_phase,
                    max_status=next_decision.status,
                    max_evaluation=next_decision.evaluation,
                    sent_to_agent=next_decision.message_to_agent.strip(),
                    agent_message_id=agent_reply.id,
                    agent_reply_text=agent_reply.text,
                    sandbox_evidence=evidence,
                    tool_count=len(agent_reply.tools),
                    bash_count=bash_count,
                    error_tool_count=err_count,
                    duration_seconds=elapsed,
                    completed_at=_utc_iso(),
                    continuations=continuations,
                )
                self.state.turns.append(record)
                self.state.pending_turn = 0
                self.state.pending_instruction = ""
                self.state.pending_evaluation = ""
                self._persist_state()
                self._emit_progress(
                    f"Tur {turn} Agent yanıtı alındı ({elapsed:.1f} sn, "
                    f"{len(agent_reply.tools)} araç çağrısı)."
                )

                if self._stop_requested:
                    return await self._finish_stopped(
                        "Kullanıcı tarafından tur sonunda durduruldu."
                    )
                if self._deadline_reached():
                    return await self._finish_deadline()

                # Son tura ulaştıysak son kez Max'tan kabul/değerlendirme kararı alalım:
                await self._sleep_gap()
                anti_loop_note = ""
                if len(self.state.turns) >= 2:
                    prev_msg = self.state.turns[-2].sent_to_agent
                    curr_msg = self.state.turns[-1].sent_to_agent
                    if similarity_ratio(prev_msg, curr_msg) >= 0.80:
                        anti_loop_note = (
                            "Önceki iki turda ajana neredeyse aynı talimatı verdin! "
                            "Aynı cümleyi tekrarlama: ya somut farklı bir teknik yön ver "
                            "ya da iş tamamlandıysa <DURUM>TAMAMLANDI</DURUM> ile bitir."
                        )

                done_so_far = len(self.state.turns)
                self._emit_progress(
                    f"Tur {turn} değerlendirmesi: Max sandbox kanıtlarını inceliyor..."
                )
                next_decision = await self._ask_max_for_next_step(
                    completed_turns=done_so_far,
                    last_sent=record.sent_to_agent,
                    agent_reply=agent_reply,
                    sandbox_evidence=evidence,
                    anti_loop_warning=anti_loop_note,
                )
                next_decision = await self._guard_premature_completion(
                    next_decision,
                    completed_turns=done_so_far,
                    last_sent=record.sent_to_agent,
                    agent_reply=agent_reply,
                    sandbox_evidence=evidence,
                    anti_loop_warning=anti_loop_note,
                )
                if self._deadline_reached():
                    return await self._finish_deadline()
                if next_decision.updated_memory.strip():
                    self.state.memory_summary = next_decision.updated_memory.strip()
                self.state.current_phase = next_decision.phase

                if next_decision.status == "TAMAMLANDI":
                    self.state.status = "completed"
                    self.state.stop_reason = (
                        next_decision.evaluation or "Max projeyi kabul etti ve tamamladı."
                    )
                    self._emit_progress(f"✅ Proje Tur {turn} sonunda tamamlandı ve kabul edildi!")
                    await self._collect_and_dispatch_morning_report(
                        headline="🌅 Sabah Teslim Raporu — Proje Tamamlandı"
                    )
                    return self.state

                if next_decision.status == "TAKILDI":
                    recovered = await self._recover_from_stuck(
                        next_decision,
                        completed_turns=done_so_far,
                        last_sent=record.sent_to_agent,
                        agent_reply=agent_reply,
                        sandbox_evidence=evidence,
                        anti_loop_warning=anti_loop_note,
                    )
                    if recovered is None:
                        return self.state
                    next_decision = recovered
                    if next_decision.updated_memory.strip():
                        self.state.memory_summary = next_decision.updated_memory.strip()
                    self.state.current_phase = next_decision.phase

                if turn >= self.config.max_turns:
                    old_limit = self.config.max_turns
                    if self._auto_extend_on_turn_limit():
                        self.state.max_turns = self.config.max_turns
                        self._emit_progress(
                            f"↔️ {old_limit} turluk emniyet zarfı doldu; proje kabul "
                            f"edilmediği için tavan otomatik {self.config.max_turns} oldu."
                        )
                turn += 1

            self.state.status = "max_turns_reached"
            self.state.stop_reason = (
                next_decision.evaluation
                if next_decision and next_decision.evaluation
                else f"Azami tur sınırına ({self.config.max_turns}) ulaşıldı."
            )
            self._emit_progress(f"⏹️ Azami tur sınırına ({self.config.max_turns}) ulaşıldı.")
            # `max_turns_reached` artık "ölüm" değil, "duraklama": teslim raporu
            # hazırlanır ve koşu `/devam` (ya da yeni `extend` ucu) ile aynı Agent
            # sohbetinde sürdürülebilir. Bu yüzden `failed` işaretlenmez.
            await self._collect_and_dispatch_morning_report(
                headline=(
                    "🌅 Sabah Teslim Raporu — Tur Sınırına Ulaşıldı "
                    f"({self.config.max_turns} tur)"
                )
            )
            return self.state

        except MaxBridgeError as exc:
            # Max karar motoru (dış `/v1/ask`, `/v1/chat/completions` ya da süreç
            # içi filo) cevap veremedi. Bu bir **koşu ölümü değil**: tur geçmişi,
            # hafıza ve Agent sohbeti korunur; `/devam` ile aynı yerden sürer.
            # Kullanıcı sözleşmesi: "ajan modu gereksiz yere durdurulmamalı".
            logger.warning(
                "autopilot_max_unavailable_pause",
                run_id=self.state.run_id,
                reason=str(exc)[:300],
            )
            return await self._pause_on_max_outage(exc)
        except UpstreamException as exc:
            # Agent bağlantısı/turu dış ağ hatası (DNS, 5xx, akış kopması).
            # Canlı doğrulamada koşu `failed` oluyordu; artık `stopped`:
            # tur geçmişi ve Agent sohbeti korunur, `/devam` aynı yerden sürer.
            logger.warning(
                "autopilot_upstream_outage_pause",
                run_id=self.state.run_id,
                error_type=type(exc).__name__,
                detail=str(exc)[:200],
            )
            return await self._pause_on_service_outage(exc)
        except asyncio.CancelledError:
            if self.state.status not in {
                "completed",
                "deadline_reached",
                "max_turns_reached",
                "failed",
            }:
                self.state.status = "stopped"
                if not self.state.stop_reason:
                    self.state.stop_reason = "Kullanıcı tarafından zorla durduruldu."
                self._persist_state()
            raise
        except Exception as exc:
            safe_detail = error_excerpt(str(exc), limit=240)
            self.state.status = "failed"
            self.state.error_detail = (
                f"{type(exc).__name__}: {safe_detail}"
                if safe_detail
                else type(exc).__name__
            )
            if not self.state.stop_reason:
                self.state.stop_reason = self.state.error_detail
            self._persist_state()
            logger.error(
                "autopilot_run_failed",
                run_id=self.state.run_id,
                error_type=type(exc).__name__,
            )
            alert_lines = [
                "🔴 ApiWrapper Autopilot hata ile durdu",
                *self._project_header_lines(),
                f"Tur: {self.state.current_turn}",
                f"Hata türü: {type(exc).__name__}",
            ]
            if safe_detail:
                alert_lines.append(f"Detay: {safe_detail}")
            await self._notify_telegram("\n".join(alert_lines), kind="critical")
            raise
        finally:
            if self._local_engine is None:
                await self.max_bridge.shutdown()
            await self.agent.shutdown()
