"""Arıza bildirimleri: Telegram'a **anlamlı** ve **spam olmayan** mesaj.

Bu sürümde tek besleme kaynağı `/v1/ask`'tir (ayrı bir saatlik probe döngüsü
yoktur). Modül, gelen sonucu yorumlayıp yalnızca gerçekten haber değeri olan
anlarda Telegram'a yazar:

* **Yeni arıza** (ilk kez görülen hata kodu) → hemen bildirilir.
* **Aynı arıza devam ediyor** → en fazla `TELEGRAM_ALERT_REPEAT_SECONDS` (vars. 6 saat)
  aralıkla tek bir hatırlatma; yoksa saatlik mesajlar spam'e dönüşür.
* **Arıza kodu değişti** (örn. kota → zaman aşımı) → haberdar edilir.
* **Düzeldi** → tek bir "toparlandı" mesajı ve ne kadar sürdüğü bilgisi.

Metinler `app/core/diagnostics.py` üzerinden üretilir: aynı kod her yerde aynı
cümleyle anlatılır, hiçbir gizli değer (sağlayıcı anahtarı/token) mesaja girmez.

Kaynak `/v1/ask`'tir: karşı sisteme yalnız "problem" denir; **ayrıntı buradan
operatöre gider**. Aynı arıza sürerken gelen her istek ayrı mesaj üretmez,
sayılır; düzelme mesajı kaç isteğin "problem" aldığını (yani yedeğe gittiğini)
söyler.

Filo arızası olmayan yerel olaylar (hız sınırı, istemci kopması) arıza kaydı
açmaz; `notify_event` ile tür başına seyreltilmiş tek mesaj olarak gider.

Arıza kaydı tektir: filo bir bütün olarak izlenir (sağlayıcı bazlı ayrıntı
`/v1/admin/providers` ve `/metrics` üzerinden görülür).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from app.core.config import Settings
from app.core.diagnostics import explain_failure
from app.core.logging import get_logger

#: Jeton/API anahtarı gibi görünen uzun opak diziler (secret sızmasın).
_OPAQUE_RUN = re.compile(r"[A-Za-z0-9_\-.=+/%]{40,}")


def _redact(match: re.Match[str]) -> str:
    run = match.group(0)
    # Token/JWT/base64: büyük harf, küçük harf ve rakam bir arada bulunur.
    # `daily_spend_limit_reached_for_account` gibi uzun kodlar bu kalıba uymaz.
    looks_opaque = (
        any(ch.isdigit() for ch in run)
        and any(ch.islower() for ch in run)
        and any(ch.isupper() for ch in run)
    )
    return "[gizlendi]" if looks_opaque else run


def error_excerpt(text: str, limit: int = 200) -> str:
    """Hata gövdesinin tek satırlık, gizli değer taşımayan özeti."""
    flat = " ".join((text or "").split())
    flat = _OPAQUE_RUN.sub(_redact, flat)
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


logger = get_logger(__name__)

_TELEGRAM_API = "https://api.telegram.org"

#: Telegram mesajı için "insan" okunur zaman.
def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def human_duration(seconds: float) -> str:
    """Süreyi Telegram mesajında okunacak biçimde yazar (``45 sn``, ``12 dk``)."""
    return _human_duration(seconds)


def _human_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} sn"
    minutes = seconds // 60
    if minutes < 90:
        return f"{minutes} dk"
    hours, minutes = divmod(minutes, 60)
    if hours < 36:
        return f"{hours} sa {minutes} dk" if minutes else f"{hours} sa"
    days, hours = divmod(hours, 24)
    return f"{days} gün {hours} sa" if hours else f"{days} gün"


@dataclass(slots=True)
class AskResult:
    """Tek bir dış isteğin (`/v1/ask`) uçtan uca özeti.

    Tek üretici `/v1/ask`'tir: ayrı bir saatlik probe döngüsü bu sürümde yoktur.
    """

    ok: bool
    status_code: int | None = None
    #: Servisin döndürdüğü OpenAI hata kodu (örn. ``upstream_timeout``).
    code: str = ""
    duration_ms: float = 0.0
    checked_at: str = field(default_factory=_stamp)
    #: Arıza mesajına eklenecek satırlar (sağlayıcının cevabı, istek kimliği, süreler).
    details: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        """Bildirim durumu için kararlı anahtar."""
        if self.ok:
            return "ok"
        if self.code:
            return self.code
        return f"http_{self.status_code}" if self.status_code else "unknown"


@dataclass(slots=True)
class _AlertState:
    """Bildirim seyreltme durumu."""

    active_key: str | None = None
    active_since: float = 0.0
    last_sent_at: float = 0.0
    failures: int = 0
    total_alerts: int = 0
    #: Bu arıza boyunca "problem" cevabı alan `/v1/ask` isteği sayısı.
    ask_problems: int = 0


def _kind_line(severity: str) -> str:
    """Operatöre "bekle mi, müdahale mi" sorusunun tek satırlık cevabı."""
    if severity == "critical":
        return "Tür: KALICI — elle müdahale gerekir."
    return "Tür: GEÇİCİ sayılır — önce bekleyin, dokunmayın."


def _http_label(status_code: int | None) -> str:
    return f"HTTP {status_code if status_code is not None else '-'}"


def format_event(
    code: str,
    status_code: int | None = None,
    details: tuple[str, ...] = (),
) -> str:
    """Arıza kaydı açmayan yerel bir olayın (örn. sıra dolu) bildirim metni."""
    hint = explain_failure(status_code, code)
    lines = [
        '⚠️ ApiWrapper — dış istek cevaplanamadı; karşı sisteme "problem" döndü.',
        f"Ne oldu: {hint.title} [{code}]",
        f"Yapılacak: {hint.action}",
        *details,
        _stamp(),
    ]
    return "\n".join(lines)


#: Reddedilen dış istekte operatöre söylenecek adım (HTTP durumuna göre).
_REJECTED_ACTIONS: dict[int, str] = {
    401: (
        "Karşı sistemdeki API anahtarını kontrol edin: 'Authorization: Bearer <anahtar>' "
        "başlığı servisteki ASK_API_KEYS (ya da API_KEYS) değerlerinden biriyle birebir "
        "aynı olmalı."
    ),
    404: (
        "Karşı sistemin gönderdiği 'model' alanını kaldırın ya da GET /v1/models "
        "listesindeki bir adla değiştirin. Karşı sistem model göndermiyorsa "
        "servisteki ASK_DEFAULT_MODEL değeri yanlıştır."
    ),
}
_REJECTED_DEFAULT_ACTION = (
    "Karşı sistemin gönderdiği gövdeyi kontrol edin: {\"prompt\": \"...\"} biçiminde, "
    "boş olmayan bir metin olmalı (çok uzun metin MAX_PROMPT_CHARS sınırına takılır)."
)


def format_rejected(
    code: str,
    status_code: int,
    detail: str,
    details: tuple[str, ...] = (),
) -> str:
    """Karşı sistemin **kendi hatası** yüzünden reddedilen dış isteğin bildirimi.

    Karşı sistem HTTP 4xx'i de "problem" sayıp yedeğine geçer. Yanlış anahtar ya
    da yanlış model adı gibi bir kurulum hatası bildirilmezse her soru sessizce
    yedeğe gider ve asıl sistemin hiç kullanılmadığı fark edilmez.
    """
    hint = explain_failure(status_code, code)
    action = _REJECTED_ACTIONS.get(status_code, _REJECTED_DEFAULT_ACTION)
    lines = [
        "⚠️ ApiWrapper — dış istek REDDEDİLDİ (isteğin kendisi hatalı); karşı sistem "
        "bunu \"problem\" sayıp yedeğine geçer.",
        f"Ne oldu: {hint.title} [{code}]",
        "Tür: KURULUM HATASI — düzeltilene dek aynı istekler hep yedeğe gider. "
        "Upstream'de sorun yok.",
        f"Yapılacak: {action}",
        f"Sunucunun cevabı: {_http_label(status_code)} · {detail}" if detail else "",
        *details,
        _stamp(),
    ]
    return "\n".join(line for line in lines if line)


class AlertPolicy:
    """Hangi durumda mesaj üretileceğine karar verir (yan etkisiz)."""

    def __init__(self, repeat_seconds: float = 21600.0) -> None:
        self.repeat_seconds = max(0.0, float(repeat_seconds))
        self.state = _AlertState()

    def evaluate(
        self, result: AskResult, now: float | None = None
    ) -> str | None:
        """Mesaj metni döndürür; sessiz kalınacaksa ``None``."""
        current = time.monotonic() if now is None else now
        state = self.state

        if result.ok:
            if state.active_key is None:
                return None
            previous = state.active_key
            elapsed = current - state.active_since
            affected = state.ask_problems
            state.active_key = None
            state.failures = 0
            state.active_since = 0.0
            state.ask_problems = 0
            hint = explain_failure(result.status_code, previous)
            text = "\n".join(
                (
                    "✅ ApiWrapper — sağlayıcı filosu yeniden çalışıyor.",
                    f"Önceki arıza: {previous} ({hint.title})",
                    f"Süre: {_human_duration(elapsed)} · {result.checked_at} · "
                    f"{_http_label(result.status_code)}",
                )
            )
            if affected:
                text += f'\nArıza boyunca "problem" cevabı alan dış istek: {affected}'
            return text

        key = result.key
        hint = explain_failure(result.status_code, result.code)

        if state.active_key != key:
            # Yeni arıza ya da arıza türü değişti: her zaman bildir.
            if state.active_key is None:
                state.active_since = current
                state.failures = 0
                state.ask_problems = 0
            state.active_key = key
            state.failures += 1
            state.ask_problems += 1
            state.last_sent_at = current
            state.total_alerts += 1
            severity = "🔴" if hint.severity == "critical" else "⚠️"
            headline = 'dış istek cevaplanamadı; karşı sisteme "problem" döndü.'
            # Dış istekte wrapper'ın iç durum kodu (örn. 401 için 502) yazılmaz:
            # karşı sistem HTTP 200 + "problem" görmüştür ve hemen üstteki satır
            # sağlayıcının kendi cevabını zaten taşır; iki farklı kod kafa karıştırır.
            footer = result.checked_at
            lines = [
                f"{severity} ApiWrapper — {headline}",
                f"Ne oldu: {hint.title} [{key}]",
                _kind_line(hint.severity),
                f"Yapılacak: {hint.action}",
                *result.details,
                footer,
            ]
            return "\n".join(lines)

        # Aynı arıza sürüyor: yalnızca hatırlatma aralığı dolduysa yaz.
        state.failures += 1
        state.ask_problems += 1
        if self.repeat_seconds <= 0 or current - state.last_sent_at >= self.repeat_seconds:
            state.last_sent_at = current
            state.total_alerts += 1
            text = "\n".join(
                (
                    "⏳ ApiWrapper — arıza sürüyor.",
                    f"Ne oldu: {hint.title} [{key}]",
                    f"Yapılacak: {hint.action}",
                    f"Üst üste {state.failures}. başarısız deneme · {result.checked_at} · "
                    f"başlangıçtan {_human_duration(current - state.active_since)} "
                    "önce başladı",
                )
            )
            if state.ask_problems:
                text += f'\nŞimdiye dek "problem" cevabı alan dış istek: {state.ask_problems}'
            return text
        return None


class TelegramAlerter:
    """AlertPolicy + Telegram Bot API gönderimi."""

    def __init__(
        self,
        bot_token: str,
        chat_id: int,
        *,
        repeat_seconds: float = 21600.0,
        timeout: float = 10.0,
    ) -> None:
        self.bot_token = bot_token.strip()
        self.chat_id = chat_id
        self.timeout = timeout
        #: Filo bütününün arıza kaydı.
        self.policy = AlertPolicy(repeat_seconds)
        #: Yerel olay türü → son bildirim anı / o günden beri bastırılan olay sayısı.
        self._event_sent_at: dict[str, float] = {}
        self._event_suppressed: dict[str, int] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token) and self.chat_id is not None

    def evaluate(self, result: AskResult, now: float | None = None) -> str | None:
        return self.policy.evaluate(result, now)

    async def notify(self, result: AskResult) -> str | None:
        """Gerekliyse mesajı gönderir; gönderilen metni döndürür."""
        policy = self.policy
        text = policy.evaluate(result)
        if text is None:
            logger.debug(
                "telegram_alert_suppressed",
                code=result.key,
                failures=policy.state.failures,
            )
            return None
        await self.send(text, label=policy.state.active_key or "recovered")
        return text

    async def notify_event(
        self,
        code: str,
        text: str,
        *,
        min_interval: float = 3600.0,
        now: float | None = None,
    ) -> str | None:
        """Arıza kaydı açmayan yerel bir olayı bildirir (tür başına seyreltilmiş).

        Hız sınırı gibi olaylar doğası gereği kesiklidir; her biri için "arıza /
        düzeldi" çifti üretmek spam olurdu. Aynı tür ``min_interval`` içinde bir
        kez yazılır, aradakiler sayılıp bir sonraki mesaja eklenir.
        """
        current = time.monotonic() if now is None else now
        last = self._event_sent_at.get(code)
        if last is not None and current - last < min_interval:
            self._event_suppressed[code] = self._event_suppressed.get(code, 0) + 1
            logger.debug("telegram_event_suppressed", code=code)
            return None
        self._event_sent_at[code] = current
        suppressed = self._event_suppressed.pop(code, 0)
        if suppressed:
            text += f"\n(Önceki bildirimden beri aynı türden {suppressed} olay daha oldu.)"
        await self.send(text, label=code)
        return text

    async def send(self, text: str, *, label: str | None = None) -> bool:
        url = f"{_TELEGRAM_API}/bot{self.bot_token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                response = await client.post(
                    url,
                    json={
                        "chat_id": self.chat_id,
                        "text": text,
                        "disable_web_page_preview": True,
                    },
                )
        except Exception as exc:
            # URL token içerir: hata metni yerine yalnızca tür loglanır.
            logger.warning("telegram_alert_failed", error_type=type(exc).__name__)
            return False
        if response.status_code >= 400:
            logger.warning("telegram_alert_failed", status_code=response.status_code)
            return False
        logger.info(
            "telegram_alert_sent",
            code=label or self.policy.state.active_key or "recovered",
            alerts=self.policy.state.total_alerts,
        )
        return True


def build_alerter(settings: Settings) -> TelegramAlerter | None:
    """Ayarlardan Telegram bildirimcisi kurar; eksikse ``None`` döndürür.

    Bildirimci, gömülü Telegram botundan bağımsızdır: bot kapalıyken de (kota
    tasarrufu için) arıza bildirimi alınabilir.
    """
    if not settings.telegram_alerts_enabled:
        logger.info("telegram_alerts_disabled")
        return None

    # Döngüsel import yok: TelegramSettings yapılandırmayı ayrı okur.
    from app.telegram.bot import TelegramSettings

    try:
        telegram = TelegramSettings()
    except ValueError:
        logger.warning("telegram_alerts_configuration_invalid")
        return None

    token = telegram.telegram_bot_token.strip()
    chat_id = telegram.alert_chat_id
    if not token or chat_id is None:
        logger.info(
            "telegram_alerts_not_configured",
            missing=[
                name
                for name, ok in (
                    ("TELEGRAM_BOT_TOKEN", bool(token)),
                    ("TELEGRAM_ALERT_CHAT_ID/TELEGRAM_ALLOWED_CHAT_IDS", chat_id is not None),
                )
                if not ok
            ],
        )
        return None

    logger.info("telegram_alerts_enabled", repeat_seconds=settings.telegram_alert_repeat_seconds)
    return TelegramAlerter(
        token,
        chat_id,
        repeat_seconds=settings.telegram_alert_repeat_seconds,
    )
