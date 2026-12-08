"""Ücretsiz sağlayıcılar arasında dengeli ve durum-farkındalıklı yönlendirme."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import AsyncIterator, Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from app.core.errors import APIWrapperError, UpstreamError
from app.core.logging import get_logger
from app.core.metrics import metrics
from app.providers.base import BaseProvider, ProviderError
from app.providers.catalog import MODELS, CatalogModel
from app.providers.openai_compat import OpenAICompatProvider
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType, StreamEvent

logger = get_logger(__name__)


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
    ) -> None:
        by_name = {provider.name: provider for provider in providers}
        self.providers = [by_name[name] for name in order if name in by_name]
        self._states = {provider.name: ProviderState() for provider in self.providers}
        fallback_rpm = max(1, int(rpm_per_slot))
        limits = rpm_limits or {}
        self._rpm_limits = {
            provider.name: max(1, int(limits.get(provider.name, fallback_rpm)))
            for provider in self.providers
        }
        self._cursor = 0
        self._model_cooldowns: dict[tuple[str, str], float] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.providers)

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

    @classmethod
    def _cooldown_seconds(cls, error: ProviderError) -> float:
        if error.status_code == 429:
            return cls._retry_after_seconds(error.retry_after, 60.0)
        if error.status_code in {401, 403, 404}:
            return 300.0
        if error.status_code in {400, 422}:
            return 120.0
        return 30.0

    def _ordered_available(
        self,
        *,
        preferred_order: Sequence[str] | None = None,
        allowed_names: Collection[str] | None = None,
    ) -> tuple[list[BaseProvider], float | None]:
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
            while state.minute_attempts and now - state.minute_attempts[0] >= 60.0:
                state.minute_attempts.popleft()
            cooldown_wait = max(0.0, state.cooldown_until - now)
            rpm_limit = self._rpm_limits[provider.name]
            rpm_wait = (
                max(0.0, 60.0 - (now - state.minute_attempts[0]))
                if len(state.minute_attempts) >= rpm_limit
                else 0.0
            )
            wait = max(cooldown_wait, rpm_wait)
            if wait <= 0:
                available.append(provider)
            else:
                waits.append(wait)
        return available, min(waits) if waits else None

    def _record_attempt(self, provider: BaseProvider) -> ProviderState:
        state = self._states[provider.name]
        day = datetime.now(timezone.utc).date().isoformat()
        if state.day != day:
            state.day = day
            state.daily_attempts = 0
        state.attempts += 1
        state.daily_attempts += 1
        state.minute_attempts.append(time.monotonic())
        state.last_used_at = time.time()
        metrics.inc("apiwrapper_fleet_attempts_total", labels={"provider": provider.name})
        return state

    def _record_success(self, provider: BaseProvider, state: ProviderState) -> None:
        state.successes += 1
        state.last_status = 200
        state.last_error = ""
        state.cooldown_until = 0.0
        metrics.inc("apiwrapper_fleet_successes_total", labels={"provider": provider.name})

    def _record_failure(
        self, provider: BaseProvider, state: ProviderState, error: ProviderError
    ) -> None:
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

    def _last_resort_candidates(
        self,
        *,
        preferred_order: Sequence[str] | None = None,
        allowed_names: Collection[str] | None = None,
    ) -> list[BaseProvider]:
        """Sağlıklı yuva kalmadığında en erken açılacak yuvaları sırayla hazırlar."""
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
                1 if self._states[p.name].last_status in {401, 403, 404} else 0,
                self._states[p.name].cooldown_until,
                order_index.get(p.name, 999),
            ),
        )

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
        if not providers and earliest_retry is not None and earliest_retry <= 10.0:
            await asyncio.sleep(max(0.05, earliest_retry))
            providers, earliest_retry = self._ordered_available(
                preferred_order=preferred_order,
                allowed_names=allowed_names,
            )
        if not providers and not catalog_fallback:
            # Ne olursa olsun yapılandırılmış dış yuva varken isteği içeride öldürme:
            # son çare olarak en erken açılacak/en az hasarlı yuvaları dışarı dene.
            providers = self._last_resort_candidates(
                preferred_order=preferred_order,
                allowed_names=allowed_names,
            )
        if not providers:
            raise UpstreamError("No free fleet provider is configured or available.")

        last_error: ProviderError | None = None
        for provider in providers:
            if catalog_fallback:
                state = self._states[provider.name]
                now = time.monotonic()
                while state.minute_attempts and now - state.minute_attempts[0] >= 60:
                    state.minute_attempts.popleft()
                model_id = f"{provider.name.rsplit('-', 1)[0]}/{getattr(provider, 'model', '')}"
                if (state.cooldown_until > now
                        or len(state.minute_attempts) >= self._rpm_limits[provider.name]
                        or self._model_cooldowns.get((provider.name, model_id), 0) > now):
                    continue
            visible = False
            pending_ws: list[str] = []
            state = self._record_attempt(provider)
            try:
                async for event in provider.stream(request):
                    if event.type is EventType.TEXT and event.text:
                        if not visible:
                            if not event.text.strip():
                                pending_ws.append(event.text)
                                continue
                            visible = True
                            if catalog_fallback and isinstance(provider, OpenAICompatProvider):
                                model_id = f"{provider.name.rsplit('-', 1)[0]}/{provider.model}"
                                yield StreamEvent(EventType.START, data={"model": model_id,
                                                                         "provider": provider.name})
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
        if last_error is not None:
            raise self._api_error(last_error) from last_error
        raise UpstreamError("No free fleet provider is available.")

    def _record_catalog_failure(
        self, provider: BaseProvider, state: ProviderState, model_id: str, exc: ProviderError
    ) -> None:
        # Auth, rate and transport errors affect the slot. Model errors (including
        # 403, 404, 410 and empty output) must not suppress its other models.
        if exc.status_code in {401, 429} or (
            exc.status_code is None and "network" in str(exc).lower()
        ):
            self._record_failure(provider, state, exc)
            return
        state.failures += 1
        state.last_status = exc.status_code
        state.last_error = f"http_{exc.status_code}" if exc.status_code else "empty"
        self._model_cooldowns[(provider.name, model_id)] = (
            time.monotonic() + self._cooldown_seconds(exc)
        )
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
        for provider, model in attempts:
            state = self._states[provider.name]
            now = time.monotonic()
            while state.minute_attempts and now - state.minute_attempts[0] >= 60:
                state.minute_attempts.popleft()
            if (state.cooldown_until > now
                    or len(state.minute_attempts) >= self._rpm_limits[provider.name]
                    or self._model_cooldowns.get((provider.name, model.id), 0) > now):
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
        if last_error:
            raise self._api_error(last_error) from last_error
        raise UpstreamError("No configured catalog model is currently available.")

    def snapshot(self) -> list[dict[str, object]]:
        now = time.monotonic()
        result: list[dict[str, object]] = []
        for provider in self.providers:
            state = self._states[provider.name]
            remaining = max(0.0, state.cooldown_until - now)
            if remaining <= 0:
                metrics.set_gauge(
                    "apiwrapper_fleet_cooldown", 0.0, {"provider": provider.name}
                )
            result.append(
                {
                    "name": provider.name,
                    "model": getattr(provider, "model", None),
                    "output_cap": getattr(provider, "output_cap", None),
                    "configured": True,
                    "available": remaining <= 0,
                    "cooldown_remaining_seconds": round(remaining, 1),
                    "attempts": state.attempts,
                    "daily_attempts": state.daily_attempts,
                    "minute_attempts": len(state.minute_attempts),
                    "rpm_limit": self._rpm_limits[provider.name],
                    "successes": state.successes,
                    "failures": state.failures,
                    "last_status": state.last_status,
                    "last_error": state.last_error or None,
                    "last_used_at": state.last_used_at or None,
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
        for provider in self.providers:
            await provider.shutdown()
