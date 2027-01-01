"""Sağlayıcı yuvası başına **günlük** deneme sayacı ve isteğe bağlı kalıcılık.

Neden gerekli: `FleetRouter` dakikalık pencereyi ve cooldown'ı bellekte tutar ama
günlük tavanı bilmez. Ücretsiz katmanların çoğunda asıl kısıt günlüktür (Groq
1.000 istek/gün, OpenRouter kredisiz hesapta 50, Gemini flash-lite 500). Tavansız
bir filo, günün ikinci yarısında sürekli `429` üretir: her istek bir sağlayıcıyı
dener, reddedilir, sıradakine geçer — kota da gecikme de boşa gider.

Neden anahtar parmak izi: iki yuva **aynı** API anahtarını paylaşabilir
(`GROQ_API_KEY` ile `GROQ_API_KEY_2` aynıysa). Kota sağlayıcı tarafında anahtar/
hesap başına sayılır, yuva adına göre değil; yuva adıyla saymak çift sayım
yapardı. Bu yüzden tavan, yuva değil **anahtar** başına uygulanır.

Neden dosya: Render ücretsiz servisi boşta uyur ve her uyanış yeni bir süreçtir.
Sayaç yalnız bellekte olsaydı her uyanışta sıfırlanır, günlük tavan hiç temsil
edilmezdi. Dosya (`STATE_DIR`) verilirse sayaç UTC günü sınırında sıfırlanacak
şekilde diske yazılır; yazma atomiktir (`.tmp` + `replace`) ve her istekte değil,
en fazla `save_interval` saniyede bir yapılır.

Gizlilik: dosyada anahtar **tutulmaz**; yalnız SHA-256'nın ilk 12 karakteri
(`k_1a2b3c4d5e6f`) ve sayaçlar bulunur.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path


def utc_day(now: datetime | None = None) -> str:
    """Sayaçların bölündüğü UTC günü (`2026-12-12`)."""
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().isoformat()


def seconds_until_utc_midnight(now: datetime | None = None) -> float:
    """Bir sonraki UTC gece yarısına kalan saniye (en az 1.0).

    `retry-after` olarak kullanılır: günlük tavandaki bir yuva ancak gece
    yarısında açılır, dolayısıyla istemciye "birazdan tekrar dene" demek yanlış
    olurdu.
    """
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    tomorrow = (current + timedelta(days=1)).date()
    midnight = datetime.combine(tomorrow, datetime.min.time(), tzinfo=timezone.utc)
    return max(1.0, (midnight - current).total_seconds())


def key_fingerprint(api_key: str) -> str:
    """Anahtarı dosyaya yazılabilir, geri döndürülemez bir kimliğe çevirir."""
    digest = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:12]
    return f"k_{digest}"


def slot_fingerprint(provider: object) -> str:
    """Bir yuvanın **kota kimliği**: anahtar varsa o, yoksa sağlayıcı bazlı imza.

    Boş anahtar iki farklı sağlayıcıda aynı SHA-256 üretimine yol açıyordu
    (anahtarsız Kilo + anahtarsız Pollinations): sayaçlar birbirine yazılırdı.
    """
    key = str(getattr(provider, "api_key", "") or "").strip()
    if key:
        return key_fingerprint(key)
    name = str(getattr(provider, "name", "") or "")
    return key_fingerprint(f"anonymous:{name.rsplit('-', 1)[0] or name}")


@dataclass(slots=True)
class SlotUsage:
    """Bir **anahtar** için bugünkü kullanım."""

    day: str = ""
    used: int = 0
    #: Sağlayıcının `usage` alanından biriken token (gözlem amaçlı; karar vermez).
    tokens: int = 0


@dataclass(slots=True)
class DailyQuotaLedger:
    """Günlük istek sayacı; `state_file` verilirse süreç yeniden başlasa da sürer.

    `caps` anahtar parmak izi → günlük istek tavanı (0 = tavan yok). Aynı anahtar
    iki yuvada kullanılıyorsa tek tavan uygulanır; bu bilinçlidir (sağlayıcı da
    öyle sayar).
    """

    caps: dict[str, int] = field(default_factory=dict)
    state_file: Path | None = None
    save_interval: float = 30.0
    _usage: dict[str, SlotUsage] = field(default_factory=dict, repr=False)
    _day: str = field(default="", repr=False)
    _dirty: bool = field(default=False, repr=False)
    _saved_at: float = field(default=0.0, repr=False)
    _loaded: bool = field(default=False, repr=False)

    # ------------------------------------------------------------ durum
    def _roll(self, now: datetime | None = None) -> None:
        today = utc_day(now)
        if self._day == today:
            return
        self._day = today
        for usage in self._usage.values():
            usage.day = today
            usage.used = 0
            usage.tokens = 0
        self._dirty = True

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        self._roll()
        if self.state_file is None or not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict) or raw.get("day") != self._day:
            return  # dünün dosyası: yeni gün sıfırdan başlar
        slots = raw.get("slots")
        if not isinstance(slots, dict):
            return
        for fingerprint, payload in slots.items():
            if not isinstance(fingerprint, str) or not isinstance(payload, dict):
                continue
            usage = self._usage.setdefault(fingerprint, SlotUsage(day=self._day))
            usage.day = self._day
            usage.used = max(0, int(payload.get("used") or 0))
            usage.tokens = max(0, int(payload.get("tokens") or 0))

    def cap_for(self, fingerprint: str) -> int:
        """Bu anahtar için günlük tavan (0 = tavan yok)."""
        return max(0, int(self.caps.get(fingerprint, 0)))

    def used_today(self, fingerprint: str, now: datetime | None = None) -> int:
        self._ensure_loaded()
        self._roll(now)
        usage = self._usage.get(fingerprint)
        return usage.used if usage else 0

    def remaining(self, fingerprint: str, now: datetime | None = None) -> int | None:
        """Kalan istek; tavan yoksa ``None``."""
        cap = self.cap_for(fingerprint)
        if cap <= 0:
            return None
        return max(0, cap - self.used_today(fingerprint, now))

    def exhausted(self, fingerprint: str, now: datetime | None = None) -> bool:
        """Bu anahtar bugünkü tavanına ulaştı mı?"""
        cap = self.cap_for(fingerprint)
        if cap <= 0:
            return False
        return self.used_today(fingerprint, now) >= cap

    # ------------------------------------------------------------ yazma
    def record(self, fingerprint: str, *, tokens: int = 0, now: datetime | None = None) -> None:
        """Bir denemeyi sayar. Tavan aşımı burada **engellenmez**; karar çağıranındır."""
        self._ensure_loaded()
        self._roll(now)
        usage = self._usage.setdefault(fingerprint, SlotUsage(day=self._day))
        usage.used += 1
        if tokens > 0:
            usage.tokens += int(tokens)
        self._dirty = True
        self.maybe_save(now)

    # --------------------------------------------------------- kalıcılık
    def maybe_save(self, now: datetime | None = None) -> bool:
        """`save_interval` dolduysa diske yazar; yazdıysa ``True``."""
        if not self._dirty or self.state_file is None:
            return False
        stamp = time.monotonic()
        if self._saved_at and stamp - self._saved_at < self.save_interval:
            return False
        return self.save()

    def save(self) -> bool:
        """Durumu atomik olarak diske yazar. Yazamazsa sessizce yutar (bellek sürer)."""
        if self.state_file is None:
            return False
        self._ensure_loaded()
        payload = {
            "day": self._day,
            "slots": {
                fingerprint: {"used": usage.used, "tokens": usage.tokens}
                for fingerprint, usage in self._usage.items()
                if usage.used or usage.tokens
            },
        }
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.state_file)
        except OSError:
            return False
        self._dirty = False
        self._saved_at = time.monotonic()
        return True

    def snapshot(self, fingerprint: str, now: datetime | None = None) -> dict[str, object]:
        """Panel için: kullanım, tavan ve gece yarısına kalan süre."""
        self._ensure_loaded()
        self._roll(now)
        usage = self._usage.get(fingerprint)
        cap = self.cap_for(fingerprint)
        used = usage.used if usage else 0
        return {
            "day_utc": self._day,
            "daily_used": used,
            "daily_cap": cap or None,
            "daily_remaining": max(0, cap - used) if cap > 0 else None,
            "daily_tokens": usage.tokens if usage else 0,
            "daily_exhausted": cap > 0 and used >= cap,
            "daily_reset_in_seconds": round(seconds_until_utc_midnight(now), 1),
        }
