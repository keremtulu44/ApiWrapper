"""Ücretsiz sağlayıcılar arasında dengeli ve durum-farkındalıklı yönlendirme.

Karar mercii tek yerde toplanır; `stream()` üç kapıdan geçer:

1. **Cooldown ve dakikalık pencere** — sağlayıcının kendi söylediği sınır
   (`Retry-After`, `429`, `5xx`). Bellekte, süreç ömürlü.
2. **Günlük tavan** — ücretsiz katmanların asıl kısıtı; `DailyQuotaLedger`
   sayesinde `STATE_DIR` verildiğinde süreç yeniden başlasa da sürer.
3. **Eşzamanlılık** — yuva başına eşzamanlı istek sınırı. 429 fırtınasında aynı
   yuvaya on istek gitmesi cooldown'ı uzatıyordu.

Hepsi doluysa istek içeride öldürülmez: en erken açılacak yuva beklenir. Hiç
sağlıklı yuva yoksa `429` + `retry-after` döner (502 değil): bu bir **kapasite**
durumudur, sağlayıcı arızası değil — istemci bekleyip tekrar denemelidir.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from collections import deque
from collections.abc import AsyncIterator, Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from app.core.errors import APIWrapperError, UpstreamError
from app.core.logging import get_logger
from app.core.metrics import metrics
from app.providers.base import BaseProvider, ProviderError, is_busy_error
from app.providers.catalog import MODELS, CatalogModel
from app.providers.daily_quota import (
    DailyQuotaLedger,
    seconds_until_utc_midnight,
    slot_fingerprint,
    utc_day,
)
from app.providers.openai_compat import OpenAICompatProvider
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType, StreamEvent

logger = get_logger(__name__)

#: Sağlıklı yuva kalmadığında beklenecek en uzun süre. Daha uzaksa istek burada
#: asılı kalmaz; `429` + `retry-after` ile geri döner.
_MAX_INLINE_WAIT_SECONDS = 10.0


@dataclass(slots=True)
class ProviderState:
    """Secret içermeyen, süreç ömürlü sağlayıcı sağlık/kullanım durumu."""

    attempts: int = 0
    successes: int = 0
    failures: int = 0
    daily_attempts: int = 0
    day: str = ""
    cooldown_until: float = 0.0
    last_status: int | None = None
    last_error: str = ""
    last_used_at: float = 0.0
    #: Bugün boş akış dönen yuvada boş aramaya ara ver (aşağıdaki yorum).
    empty_today: int = 0
    minute_attempts: deque[float] = field(default_factory=deque)


class FleetRouter:
    """Sağlayıcıları round-robin başlatır ve ilk içerikten önce failover yapar.

    Hedef web sitesi bu yönlendiricinin parçası değildir. 429/401/5xx veya ağ
    hatası sağlayıcıyı geçici dinlenmeye alır; sonraki istek doğrudan sağlıklı
    sağlayıcıdan başlar. Böylece her istek Groq'tan başlayıp ilk kotayı erkenden
    tüketmez.
    """

    def __init__(
        self,
        providers: list[BaseProvider],
        order: list[str],
        *,
        rpm_per_slot: int = 20,
        rpm_limits: dict[str, int] | None = None,
        daily_caps: dict[str, int] | None = None,
        quota_ledger: DailyQuotaLedger | None = None,
        concurrency_per_slot: int = 0,
        concurrency_limits: dict[str, int] | None = None,
        shared_client: httpx.AsyncClient | None = None,
        cooldown_seconds: float = 60.0,
        max_attempts_per_request: int = 6,
        busy_retry_max: int = 1,
        busy_retry_seconds: float = 1.5,
    ) -> None:
        by_name = {provider.name: provider for provider in providers}
        # Mükerrer ad tek kez sayılır: `PROVIDER_ORDER=groq-1,groq-1` yuvayı
        # round-robin'de iki ağırlıklı yapıyor ve panelde iki satır gösteriyordu.
        ordered: list[BaseProvider] = []
        seen: set[str] = set()
        for name in order:
            if name in by_name and name not in seen:
                seen.add(name)
                ordered.append(by_name[name])
        self.providers = ordered
        self._states = {provider.name: ProviderState() for provider in self.providers}
        fallback_rpm = max(1, int(rpm_per_slot))
        limits = rpm_limits or {}
        self._rpm_limits = {
            provider.name: max(1, int(limits.get(provider.name, fallback_rpm)))
            for provider in self.providers
        }
        #: Yuva adı → anahtar parmak izi (asla ham anahtar değil).
        self._fingerprints = {
            provider.name: slot_fingerprint(provider) for provider in self.providers
        }
        #: Parmak izi → günlük istek tavanı (0 = tavan yok).
        self._daily_caps = {
            fingerprint: max(0, int((daily_caps or {}).get(fingerprint, 0)))
            for fingerprint in set(self._fingerprints.values())
        }
        self.quota = quota_ledger or DailyQuotaLedger()
        if quota_ledger is None:
            self.quota.caps = dict(self._daily_caps)
        else:
            merged = dict(quota_ledger.caps)
            merged.update(self._daily_caps)
            quota_ledger.caps = merged
        self._concurrency_limit = max(0, int(concurrency_per_slot))
        #: Yuva başına eşzamanlılık istisnası. Z.ai ücretsiz flash modeli **tek**
        #: eşzamanlı istek kabul ediyor; 3 göndermek 429 (1302/1305) üretiyordu.
        #: 0 = o yuvada eşzamanlılık sınırı yok, `None` = ortak değer.
        self._concurrency_limits = {
            name: max(0, int(value)) for name, value in (concurrency_limits or {}).items()
        }
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        #: Tüm yuvaların paylaştığı HTTP havuzu; kapanışı router yapar.
        self._shared_client = shared_client
        #: Zaman aşımı/ağ hatası gibi `retry-after` bildirmeyen hatalar için taban.
        self._default_cooldown = max(1.0, float(cooldown_seconds))
        #: İstek başına deneme tavanı (0 = sınırsız). Aşağıdaki gerekçeye bakın.
        self._max_attempts = max(0, int(max_attempts_per_request))
        #: Sağlayıcı "uç geçici yüklü" (Z.ai 1305) derse aynı (yuva, model) kaç kez
        #: daha denenir. 1305'te `Retry-After` gelmiyor ve kota bizim değil.
        # Tavan `Settings.busy_retry()` ile aynı: 3. Farklı olunca
              # `FLEET_BUSY_RETRY=3` sessizce 2'ye iniyordu.
        self._busy_retry_max = max(0, min(3, int(busy_retry_max)))
        self._busy_retry_seconds = max(0.05, float(busy_retry_seconds))
        self._cursor = 0
        self._model_cooldowns: dict[tuple[str, str], float] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.providers)

    # ------------------------------------------------------------- sınırlar
    @staticmethod
    def _retry_after_seconds(raw: str | None, default: float) -> float:
        if not raw:
            return default
        try:
            return max(1.0, float(raw))
        except ValueError:
            try:
                target = parsedate_to_datetime(raw)
                if target.tzinfo is None:
                    target = target.replace(tzinfo=timezone.utc)
                return max(1.0, (target - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                return default

    def _cooldown_seconds(self, error: ProviderError) -> float:
        if is_busy_error(error) and error.status_code == 429 and not error.retry_after:
            # Uç "şu an meşgul" diyor: hesabımız bitmedi. Kısa bekle yeterli;
            # 60 sn'lik kota cezası sağlıklı bir yuvayı gereksiz yere döver.
            return min(15.0, self._default_cooldown)
        if error.status_code == 429:
            return self._retry_after_seconds(error.retry_after, self._default_cooldown)
        if error.status_code in {401, 403, 404}:
            return 300.0
        if error.status_code in {400, 422}:
            return 120.0
        return min(30.0, self._default_cooldown)

    def _concurrency_for(self, name: str) -> int:
        """Yuva için geçerli eşzamanlılık tavanı (0 = sınırsız)."""
        override = self._concurrency_limits.get(name)
        return self._concurrency_limit if override is None else override

    def _semaphore(self, name: str) -> asyncio.Semaphore | None:
        limit = self._concurrency_for(name)
        if limit <= 0:
            return None
        semaphore = self._semaphores.get(name)
        if semaphore is None:
            semaphore = asyncio.Semaphore(limit)
            self._semaphores[name] = semaphore
        return semaphore

    def _daily_exhausted(self, provider: BaseProvider) -> bool:
        return self.quota.exhausted(self._fingerprints[provider.name])

    # ------------------------------------------------------------- seçim
    def _prune_minute(self, state: ProviderState, now: float) -> None:
        while state.minute_attempts and now - state.minute_attempts[0] >= 60.0:
            state.minute_attempts.popleft()

    def _ordered_available(
        self,
        *,
        preferred_order: Sequence[str] | None = None,
        allowed_names: Collection[str] | None = None,
    ) -> tuple[list[BaseProvider], float | None]:
        """Sıraya dizilmiş **kullanılabilir** yuvalar ve en erken açılma süresi."""
        candidates = self.providers
        if allowed_names is not None:
            allowed = set(allowed_names)
            candidates = [p for p in candidates if p.name in allowed]
        if not candidates:
            return [], None

        now = time.monotonic()
        if preferred_order:
            by_name = {p.name: p for p in candidates}
            ordered: list[BaseProvider] = []
            seen: set[str] = set()
            for name in preferred_order:
                prov = by_name.get(name)
                if prov is not None and name not in seen:
                    ordered.append(prov)
                    seen.add(name)
            for prov in candidates:
                if prov.name not in seen:
                    ordered.append(prov)
            rotated = ordered
        else:
            start = self._cursor % len(candidates)
            self._cursor = (self._cursor + 1) % len(candidates)
            rotated = candidates[start:] + candidates[:start]

        available: list[BaseProvider] = []
        waits: list[float] = []
        for provider in rotated:
            state = self._states[provider.name]
            self._prune_minute(state, now)
            cooldown_wait = max(0.0, state.cooldown_until - now)
            rpm_limit = self._rpm_limits[provider.name]
            rpm_wait = (
                max(0.0, 60.0 - (now - state.minute_attempts[0]))
                if len(state.minute_attempts) >= rpm_limit
                else 0.0
            )
            wait = max(cooldown_wait, rpm_wait)
            if wait <= 0:
                if self._daily_exhausted(provider):
                    # Günlük tavan: yuva ancak UTC gece yarısında açılır.
                    waits.append(seconds_until_utc_midnight())
                    continue
                if self._empty_quarantined(provider):
                    # Yuva ayakta ama bugün boş akış döndürdü; denenirse yine boş
                    # döner. Kısa bir bekleme bildir, sıradaki yuvaya geçilir.
                    waits.append(self._default_cooldown)
                    continue
                available.append(provider)
            else:
                waits.append(wait)
        return available, min(waits) if waits else None

    def _last_resort_candidates(
        self,
        *,
        preferred_order: Sequence[str] | None = None,
        allowed_names: Collection[str] | None = None,
    ) -> list[BaseProvider]:
        """Sağlıklı yuva kalmadığında en erken açılacak yuvaları sıraya koyar.

        Günlük tavanı dolmuş ve kimlik hatası (401/403/404) almış yuvalar sona
        atılır: hiçbiri çalışmıyorsa en az kotayı boşa harcayan denenir.
        """
        candidates = self.providers
        if allowed_names is not None:
            allowed = set(allowed_names)
            candidates = [p for p in candidates if p.name in allowed]
        if not candidates:
            return []
        order_index = (
            {name: idx for idx, name in enumerate(preferred_order)}
            if preferred_order
            else {}
        )
        return sorted(
            candidates,
            key=lambda p: (
                1 if self._daily_exhausted(p) else 0,
                1 if self._states[p.name].last_status in {401, 403, 404} else 0,
                self._states[p.name].cooldown_until,
                order_index.get(p.name, 999),
            ),
        )

    #: Bir yuva art arda kaç boş akış dönerse gün içinde bir daha boş denenmez.
    #: Ölçüm: reasoning modeli `max_tokens` ile kesilince HTTP 200 + görünür metin
    #: olmadan akış biter; katalog her denemeyi model başına tekrarladığı için
    #: bu, tek istekte düzinelerce boşa istek demekti (canlı denemede 24 çağrı).
    EMPTY_ATTEMPTS_BEFORE_QUARANTINE = 3

    def _empty_quarantined(self, provider: BaseProvider) -> bool:
        """Bugün çok kez boş akış dönen yuva geçici olarak atlanır."""
        state = self._states[provider.name]
        if state.day != utc_day():
            state.day = utc_day()
            state.empty_today = 0
        return state.empty_today >= self.EMPTY_ATTEMPTS_BEFORE_QUARANTINE

    def _rate_limited(self, provider: BaseProvider, now: float | None = None) -> bool:
        """Yuva 429 yüzünden dinleniyor mu? (Bilinen ret: hemen tekrar denenmez.)"""
        state = self._states[provider.name]
        current = time.monotonic() if now is None else now
        return state.last_status == 429 and state.cooldown_until > current

    def _hard_dead(self, provider: BaseProvider, now: float | None = None) -> bool:
        """Kimlik/izin hatası almış ve hâlâ dinlenen yuva.

        Böyle bir yuvayı "son çare" diye denemek bilinen bir `401` üretir: kota da
        gecikme de boşa gider. Sağlıklı yuva yoksa doğru cevap `429` + bekleme
        süresidir, sağlayıcıyı yeniden dövmek değil.
        """
        state = self._states[provider.name]
        current = time.monotonic() if now is None else now
        return (
            state.last_status in {401, 403, 404}
            and state.cooldown_until > current
        )

    # ------------------------------------------------------------- kayıt
    def _record_attempt(self, provider: BaseProvider) -> ProviderState:
        state = self._states[provider.name]
        day = utc_day()
        if state.day != day:
            state.day = day
            state.daily_attempts = 0
        state.attempts += 1
        state.daily_attempts += 1
        state.minute_attempts.append(time.monotonic())
        state.last_used_at = time.time()
        self.quota.record(self._fingerprints[provider.name])
        metrics.inc("apiwrapper_fleet_attempts_total", labels={"provider": provider.name})
        return state

    def _record_success(self, provider: BaseProvider, state: ProviderState) -> None:
        state.successes += 1
        state.last_status = 200
        state.last_error = ""
        state.cooldown_until = 0.0
        metrics.inc("apiwrapper_fleet_successes_total", labels={"provider": provider.name})
        metrics.set_gauge("apiwrapper_fleet_cooldown", 0.0, {"provider": provider.name})

    def _record_failure(
        self, provider: BaseProvider, state: ProviderState, error: ProviderError
    ) -> None:
        if error.status_code is None:
            # Ağ/boş akış: sağlayıcı HTTP kodu vermedi. Boş akış sayacı burada da
            # artmalı, yoksa katalog dışı yollarda karantina hiç devreye girmez.
            state.empty_today += 1
        state.failures += 1
        state.last_status = error.status_code
        detail = " ".join(str(error).split())[:220]
        state.last_error = (
            "network"
            if error.status_code is None
            else f"http_{error.status_code}"
        )
        cooldown = self._cooldown_seconds(error)
        state.cooldown_until = max(state.cooldown_until, time.monotonic() + cooldown)
        metrics.inc(
            "apiwrapper_fleet_failures_total",
            labels={"provider": provider.name, "reason": state.last_error},
        )
        metrics.set_gauge("apiwrapper_fleet_cooldown", 1.0, {"provider": provider.name})
        logger.warning(
            "fleet_provider_failed",
            provider=provider.name,
            model=getattr(provider, "model", None),
            status=error.status_code,
            retryable=error.retryable,
            cooldown_seconds=round(cooldown, 1),
            detail=detail,
        )

    def refresh_gauges(self) -> None:
        """Cooldown göstergesini gerçek duruma göre tazeler.

        Gösterge yalnız hata anında `1` yazılsaydı, kimse `snapshot()` çağırmadığı
        sürece metrik sonsuza dek `1` kalırdı. Lifespan'daki küçük görev bu
        yöntemi periyodik çağırır; ayrıca her `snapshot()` da çağırır.
        """
        now = time.monotonic()
        for provider in self.providers:
            state = self._states[provider.name]
            remaining = max(0.0, state.cooldown_until - now)
            metrics.set_gauge(
                "apiwrapper_fleet_cooldown",
                1.0 if remaining > 0 else 0.0,
                {"provider": provider.name},
            )
            metrics.set_gauge(
                "apiwrapper_fleet_daily_attempts",
                float(self.quota.used_today(self._fingerprints[provider.name])),
                {"provider": provider.name},
            )
            cap = self.quota.cap_for(self._fingerprints[provider.name])
            if cap > 0:
                metrics.set_gauge(
                    "apiwrapper_fleet_daily_cap",
                    float(cap),
                    {"provider": provider.name},
                )

    def flush_state(self) -> None:
        """Günlük sayaçları diske yazar (kapanışta ve periyodik görevde)."""
        self.quota.save()

    # ------------------------------------------------------------- akış
    async def _guarded_stream(
        self, provider: BaseProvider, request: ChatCompletionRequest
    ) -> AsyncIterator[StreamEvent]:
        """Sağlayıcı akışı; yuva başına eşzamanlılık sınırı uygulanır.

        Sınır akışın **tamamı** boyunca tutulur: amaç aynı yuvaya eşzamanlı
        yüklenmeyi engellemek, istek sayısını değil.
        """
        semaphore = self._semaphore(provider.name)
        if semaphore is None:
            async for event in provider.stream(request):
                yield event
            return
        await semaphore.acquire()
        try:
            async for event in provider.stream(request):
                yield event
        finally:
            semaphore.release()

    async def stream(
        self,
        request: ChatCompletionRequest,
        *,
        preferred_order: Sequence[str] | None = None,
        allowed_names: Collection[str] | None = None,
        selected_model: CatalogModel | None = None,
        catalog_fallback: bool = False,
        fallback_tier: str = "strong",
    ) -> AsyncIterator[StreamEvent]:
        if selected_model is not None:
            async for event in self._stream_catalog(request, selected_model, allowed_names):
                yield event
            return
        providers, earliest_retry = self._ordered_available(
            preferred_order=preferred_order,
            allowed_names=allowed_names,
        )
        short_wait = earliest_retry if earliest_retry is not None else None
        if not providers and short_wait is not None and short_wait <= _MAX_INLINE_WAIT_SECONDS:
            # Kısa bir bekleme isteği kurtarabilir; uzun beklemeyi istemciye bırak.
            await asyncio.sleep(max(0.05, short_wait))
            providers, earliest_retry = self._ordered_available(
                preferred_order=preferred_order,
                allowed_names=allowed_names,
            )
        if not providers and not catalog_fallback:
            # Tüm yuvalar günlük tavanda: sağlayıcıyı boşuna dövmek yerine
            # gece yarısını işaret eden 429 dön.
            exhaustion = self._exhaustion_error(allowed_names)
            if exhaustion is not None:
                raise exhaustion
            # Sağlıklı yuva yok. Kimlik hatası almış (401/403/404) yuvaları
            # denemek bilinen bir hatayı tekrarlar; onları at, kalan "en az
            # hasarlı" yuvaları dene, hiçbiri yoksa kapasite hatası dön.
            now = time.monotonic()
            providers = [
                provider
                for provider in self._last_resort_candidates(
                    preferred_order=preferred_order,
                    allowed_names=allowed_names,
                )
                # Ayrım: 429/401/403/404 cooldown'ı **bilinen** bir rettir — hemen
                # tekrar denemek sadece gecikme ve kota harcar, istemciye
                # `retry-after` ile doğru cevabı veririz. 5xx/ağ hatası ise geçici
                # olabilir; o yuvalar son çare denenmeye devam eder.
                if not self._hard_dead(provider)
                and not self._rate_limited(provider, now)
                and not self._empty_quarantined(provider)
            ]
        if not providers:
            if earliest_retry is not None:
                raise self._capacity_error(earliest_retry)
            raise UpstreamError("No free fleet provider is configured or available.")

        last_error: ProviderError | None = None
        #: Bu istekte görülen hatalar; hepsi 5xx olmayan (yeniden denenebilir)
        #: hataysa istemciye 502 yerine 429 + bekleme süresi dönmek daha dürüst.
        retryable_only = True
        # 0 = sınırsız: `FLEET_MAX_ATTEMPTS_PER_REQUEST=0` belgede "sınırsız"
        # diye tanımlı ama kod `budget == 0` ile **hiç denemeden** dönüyordu —
        # yani o değeri giren bir kurulumda her istek 503 alırdı.
        budget = self._max_attempts
        for provider in providers:
            if budget == 0 and self._max_attempts:
                break
            if budget:
                budget -= 1
            if catalog_fallback:
                state = self._states[provider.name]
                now = time.monotonic()
                self._prune_minute(state, now)
                model_id = f"{provider.name.rsplit('-', 1)[0]}/{getattr(provider, 'model', '')}"
                if (state.cooldown_until > now
                        or len(state.minute_attempts) >= self._rpm_limits[provider.name]
                        or self._model_cooldowns.get((provider.name, model_id), 0) > now
                        or self._daily_exhausted(provider)
                        or self._empty_quarantined(provider)):
                    continue
            visible = False
            pending_ws: list[str] = []
            state = self._record_attempt(provider)
            try:
                async for event in self._guarded_stream(provider, request):
                    if event.type is EventType.TEXT and event.text:
                        if not visible:
                            if not event.text.strip():
                                pending_ws.append(event.text)
                                continue
                            visible = True
                            if catalog_fallback and isinstance(provider, OpenAICompatProvider):
                                model_id = f"{provider.name.rsplit('-', 1)[0]}/{provider.model}"
                                yield StreamEvent(
                                    EventType.START,
                                    data={"model": model_id, "provider": provider.name},
                                )
                            if pending_ws:
                                yield StreamEvent(
                                    EventType.TEXT,
                                    text="".join(pending_ws) + event.text,
                                )
                                pending_ws.clear()
                                continue
                        yield event
                        continue
                    if event.type is not EventType.TEXT and visible:
                        yield event
                if not visible:
                    raise ProviderError(
                        provider.name,
                        "Provider returned an empty stream.",
                        retryable=True,
                    )
                self._record_success(provider, state)
                return
            except ProviderError as exc:
                last_error = exc
                if catalog_fallback and isinstance(provider, OpenAICompatProvider):
                    model_id = f"{provider.name.rsplit('-', 1)[0]}/{provider.model}"
                    self._record_catalog_failure(provider, state, model_id, exc)
                else:
                    self._record_failure(provider, state, exc)
                # Ağ hatası (status yok) veya 5xx: altyapı arızası → 502.
                # 401/403/404/429: sağlayıcı ayakta ama bizi reddediyor → 429.
                if exc.status_code is None or exc.status_code >= 500:
                    retryable_only = False
                # İstemciye metin gittikten sonra başka yanıtla karıştırma.
                if visible or not exc.retryable:
                    raise self._api_error(exc) from exc

        if catalog_fallback:
            selected = next((m for m in MODELS if m.tier == fallback_tier), MODELS[0])
            async for event in self._stream_catalog(
                request, selected, allowed_names, preferred_order=preferred_order
            ):
                yield event
            return
        # Hiçbir yuva cevap vermedi. Hata **kapasite** kaynaklıysa (hepsi
        # cooldown'da / günlük tavanda) istemciye 502 değil, ne zaman tekrar
        # deneyeceğini söyleyen 429 dön. 502 yalnız gerçek bir upstream arızası
        # için ayrılır. Ölçüldü: elle denemede dört yuva da doluyken 502 +
        # `retry-after` yok dönüyordu; istemci ne zaman deneyeceğini bilemiyordu.
        _, retry_wait = self._ordered_available(
            preferred_order=preferred_order,
            allowed_names=allowed_names,
        )
        if retry_wait is not None and retryable_only:
            raise self._capacity_error(retry_wait) from last_error
        if last_error is not None:
            raise self._api_error(last_error) from last_error
        raise UpstreamError("No free fleet provider is available.")

    @staticmethod
    def _capacity_error(wait: float) -> APIWrapperError:
        """Kapasite yok: 502 değil 429. İstemci bekleyip tekrar denemelidir."""
        # `ceil`: istemciye asla erken "tekrar dene" demeyelim (44.9 → 45).
        seconds = max(1, math.ceil(wait))
        return UpstreamError(
            "Every free provider slot is cooling down or has reached its daily cap; "
            f"retry in {seconds} seconds.",
            status_code=429,
            err_type="rate_limit_error",
            code="upstream_rate_limited",
            headers={"retry-after": str(seconds)},
        )

    def _exhaustion_error(
        self,
        allowed_names: Collection[str] | None = None,
    ) -> APIWrapperError | None:
        """Tüm yuvalar günlük tavanda ise gece yarısını işaret eden `429` üretir."""
        candidates = self.providers
        if allowed_names is not None:
            allowed = set(allowed_names)
            candidates = [p for p in candidates if p.name in allowed]
        if not candidates:
            return None
        if not all(self._daily_exhausted(p) for p in candidates):
            return None
        remaining = int(seconds_until_utc_midnight())
        return UpstreamError(
            "Every free provider slot has reached its daily quota; "
            f"quota resets in {remaining} seconds (UTC midnight).",
            status_code=429,
            err_type="rate_limit_error",
            code="upstream_quota_reached",
            headers={"retry-after": str(remaining)},
        )

    def _record_catalog_failure(
        self, provider: BaseProvider, state: ProviderState, model_id: str, exc: ProviderError
    ) -> None:
        # Auth, rate and transport errors affect the slot. Model errors (including
        # 403, 404, 410 and empty output) must not suppress its other models.
        # İSTİSNA (2027-01-01, Z.ai 1305): 429 her zaman hesap kotası değildir.
        # Sağlayıcı "şu an yüklüyüm" dediğinde yalnız O model çekilir; yuvanın
        # diğer modelleri denenmeye devam eder.
        if is_busy_error(exc):
            state.last_status = exc.status_code
            state.last_error = f"http_{exc.status_code}_busy"
            self._model_cooldowns[(provider.name, model_id)] = (
                time.monotonic() + self._cooldown_seconds(exc)
            )
            metrics.inc("apiwrapper_fleet_failures_total",
                        labels={"provider": provider.name, "reason": state.last_error})
            logger.warning("fleet_model_busy", provider=provider.name, model=model_id,
                           code=exc.upstream_code, status=exc.status_code)
            return
        if exc.status_code in {401, 429} or (
            exc.status_code is None and "network" in str(exc).lower()
        ):
            self._record_failure(provider, state, exc)
            return
        state.failures += 1
        state.last_status = exc.status_code
        state.last_error = f"http_{exc.status_code}" if exc.status_code else "empty"
        if exc.status_code is None:
            # Boş akış: sağlayıcı "sağlıklı" görünür (HTTP 200) ama işe yaramaz.
            # Bugünkü sayacı artır; eşik aşılınca yuva bir daha boş denenmez.
            state.empty_today = getattr(state, "empty_today", 0) + 1
        self._model_cooldowns[(provider.name, model_id)] = (
            time.monotonic() + self._cooldown_seconds(exc)
        )
        if exc.status_code is None:
            # Boş akış: sağlayıcı HTTP 200 döndü, yani "sağlıklı" görünür ama işe
            # yaramaz (reasoning modeli `max_tokens` ile kesilince tipik).
            # Katalog her modeli tek tek denediği için sayaç olmadan tek istek
            # düzinelerce boş çağrı üretiyordu (canlı denemede 6 Gemini çağrısı).
            state.empty_today += 1
        metrics.inc("apiwrapper_fleet_failures_total",
                    labels={"provider": provider.name, "reason": state.last_error})
        logger.warning("fleet_model_failed", provider=provider.name,
                       model=model_id, status=exc.status_code)

    async def _stream_catalog(
        self,
        request: ChatCompletionRequest,
        selected: CatalogModel,
        allowed_names: Collection[str] | None,
        *,
        preferred_order: Sequence[str] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Seçilen model, aynı sınıf, ardından diğer onaylı modeller.

        Kota hesap/yuvaya, model hatası model+hesaba bağlı tutulur. Seçim istek
        içinde taşınır; eşzamanlı isteklerde sağlayıcının varsayılanı değiştirilmez.
        """
        providers, _ = self._ordered_available(
            allowed_names=allowed_names, preferred_order=preferred_order
        )
        catalog_providers = [p for p in providers if isinstance(p, OpenAICompatProvider)]
        models = [selected] + [m for m in MODELS if m != selected and m.tier == selected.tier]
        models += [m for m in MODELS if m != selected and m.tier != selected.tier]
        attempts = [(p, m) for m in models for p in catalog_providers
                    if p.name.rsplit("-", 1)[0] == m.provider]
        last_error: ProviderError | None = None
        budget = self._max_attempts  # 0 = sınırsız
        #: Kalan geçici-yük (1305) tekrar bütçesi; istek boyunca bir kez kullanılır.
        busy_tries = self._busy_retry_max
        index = 0
        while index < len(attempts):
            if budget == 0 and self._max_attempts:
                break
            provider, model = attempts[index]
            index += 1
            if budget:
                budget -= 1
            state = self._states[provider.name]
            now = time.monotonic()
            self._prune_minute(state, now)
            if (state.cooldown_until > now
                    or len(state.minute_attempts) >= self._rpm_limits[provider.name]
                    or self._model_cooldowns.get((provider.name, model.id), 0) > now
                    or self._daily_exhausted(provider)
                    or self._empty_quarantined(provider)):
                continue
            self._record_attempt(provider)
            visible = False
            pending_ws: list[str] = []
            try:
                async for event in provider.stream_model(request, model.model):
                    if event.type is EventType.TEXT and event.text:
                        if not visible:
                            if not event.text.strip():
                                pending_ws.append(event.text)
                                continue
                            visible = True
                            yield StreamEvent(EventType.START, data={"model": model.id,
                                                                     "provider": provider.name})
                            if pending_ws:
                                event.text = "".join(pending_ws) + event.text
                        yield event
                    elif visible:
                        yield event
                if not visible:
                    raise ProviderError(provider.name, "Provider returned an empty stream.")
                self._record_success(provider, state)
                return
            except ProviderError as exc:
                last_error = exc
                self._record_catalog_failure(provider, state, model.id, exc)
                if visible or not exc.retryable:
                    raise self._api_error(exc) from exc
                if busy_tries > 0 and is_busy_error(exc):
                    # 1305 = modelin genel yükü; yuvayı cezalandırmıyoruz, o hâlde bu
                    # modeli bir kez daha deneyebiliriz. Kota sayılmadığı için bütçe
                    # yalnız `budget`ten düşer.
                    busy_tries -= 1
                    self._model_cooldowns.pop((provider.name, model.id), None)
                    metrics.inc(
                        "apiwrapper_fleet_busy_retry_total",
                        labels={"provider": provider.name},
                    )
                    logger.warning(
                        "fleet_busy_retry",
                        provider=provider.name,
                        model=model.id,
                        upstream_code=getattr(exc, "upstream_code", None),
                        wait_seconds=self._busy_retry_seconds,
                    )
                    await asyncio.sleep(self._busy_retry_seconds)
                    index -= 1
        if last_error:
            raise self._api_error(last_error) from last_error
        exhaustion = self._exhaustion_error(allowed_names)
        if exhaustion is not None:
            raise exhaustion
        raise UpstreamError("No configured catalog model is currently available.")

    # ------------------------------------------------------------ görünüm
    def snapshot(self) -> list[dict[str, object]]:
        """Panel/telegram için gizli değer içermeyen yuva durumu."""
        self.refresh_gauges()
        now = time.monotonic()
        result: list[dict[str, object]] = []
        for provider in self.providers:
            state = self._states[provider.name]
            day = utc_day()
            if state.day != day:
                # Gece yarısından sonra ilk istek gelene kadar panel dünü göstermesin.
                state.day = day
                state.daily_attempts = 0
            remaining = max(0.0, state.cooldown_until - now)
            quota = self.quota.snapshot(self._fingerprints[provider.name])
            exhausted = bool(quota["daily_exhausted"])
            # Karantinadaki yuva "hazır" görünmemeli: HTTP 200 döner ama boş
            # akış üretir, yani isteği karşılayamaz (panelde yalan olurdu).
            quarantined = self._empty_quarantined(provider)
            result.append(
                {
                    "name": provider.name,
                    "model": getattr(provider, "model", None),
                    "output_cap": getattr(provider, "output_cap", None),
                    "configured": True,
                    "available": remaining <= 0 and not exhausted and not quarantined,
                    "empty_today": state.empty_today,
                    "quarantined": quarantined,
                    "cooldown_remaining_seconds": round(remaining, 1),
                    "attempts": state.attempts,
                    "minute_attempts": len([t for t in state.minute_attempts
                                            if now - t < 60.0]),
                    "rpm_limit": self._rpm_limits[provider.name],
                    "concurrency_limit": self._concurrency_for(provider.name) or None,
                    "successes": state.successes,
                    "failures": state.failures,
                    "last_status": state.last_status,
                    "last_error": state.last_error or None,
                    "last_used_at": state.last_used_at or None,
                    **quota,
                }
            )
        return result

    @staticmethod
    def _api_error(error: ProviderError) -> APIWrapperError:
        headers = {"retry-after": error.retry_after} if error.retry_after else None
        status = 429 if error.status_code == 429 else 502
        detail = " ".join(str(error).split())[:240]
        message = (
            f"Provider {error.provider} could not complete the request"
            + (f" ({detail})." if detail else ".")
        )
        return APIWrapperError(
            message,
            status_code=status,
            err_type="rate_limit_error" if status == 429 else "upstream_error",
            code="upstream_rate_limited" if status == 429 else "upstream_failure",
            headers=headers,
        )

    async def shutdown(self) -> None:
        """Sayaçları yazar, yuvaları ve (varsa) paylaşılan havuzu kapatır.

        Birden çok kez çağrılabilir: havuz yalnız ilk çağrıda kapatılır.
        """
        self.flush_state()
        for provider in self.providers:
            await provider.shutdown()
        client, self._shared_client = self._shared_client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()
