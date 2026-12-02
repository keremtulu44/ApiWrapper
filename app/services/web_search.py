"""Ücretsiz web arama yönlendiricisi (`model="web"` için gerçek zamanlı arama).

Desteklenen ücretsiz arama API'leri:
- Exa (`EXA_API_KEY`, `EXA_API_KEY_2`): aylık yenilenen ücretsiz kredi, kartsız.
- Tavily (`TAVILY_API_KEY`, `TAVILY_API_KEY_2`): ayda 1.000 ücretsiz arama, kartsız.
- Serper (`SERPER_API_KEY`): kayıt bonusu Google SERP sonuçları, kartsız.

Arama sonuçları kompakt özetler halinde ücretsiz LLM filosuna bağlam olarak
eklenir; böylece "şu an durum nasıl / haber var mı" soruları sıfır model ek
ücretiyle ve kaynak URL'leriyle yanıtlanır.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from app.core.config import Settings
from app.core.errors import APIWrapperError, UpstreamUnavailableError
from app.core.logging import get_logger
from app.core.metrics import metrics
from app.schemas.openai import ChatCompletionRequest, ChatMessage

logger = get_logger(__name__)

_MAX_QUERY_CHARS = 400
_MAX_SNIPPET_CHARS = 380


@dataclass(frozen=True, slots=True)
class WebSearchResult:
    """Tek bir web arama sonucu."""

    title: str
    url: str
    snippet: str
    published_date: str = ""


class WebSearchProviderError(Exception):
    """Bir arama sağlayıcısının güvenli, sınıflandırılmış hatası."""

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code
        self.retry_after = retry_after


@dataclass(slots=True)
class SearchSlotState:
    """Arama yuvasının süreç ömürlü sağlık/kullanım durumu."""

    attempts: int = 0
    successes: int = 0
    failures: int = 0
    daily_attempts: int = 0
    day: str = ""
    cooldown_until: float = 0.0
    last_status: int | None = None
    last_error: str = ""


class BaseWebSearchProvider:
    """Web arama sağlayıcı sözleşmesi."""

    name: str
    kind: str

    def __init__(
        self,
        *,
        name: str,
        kind: str,
        api_key: str,
        max_results: int = 5,
        timeout: float = 12.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.name = name.strip().lower()
        self.kind = kind.strip().lower()
        self.api_key = api_key.strip()
        self.max_results = max(1, min(10, int(max_results)))
        self._timeout = max(2.0, float(timeout))
        self._owns_client = client is None
        self._client = client

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def search(self, query: str) -> list[WebSearchResult]:
        raise NotImplementedError

    async def shutdown(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()


class ExaSearchProvider(BaseWebSearchProvider):
    """Exa Search API (`POST https://api.exa.ai/search`)."""

    def __init__(
        self,
        *,
        name: str,
        api_key: str,
        max_results: int = 5,
        timeout: float = 12.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            name=name,
            kind="exa",
            api_key=api_key,
            max_results=max_results,
            timeout=timeout,
            client=client,
        )

    async def search(self, query: str) -> list[WebSearchResult]:
        payload: dict[str, Any] = {
            "query": query,
            "type": "auto",
            "numResults": self.max_results,
            "contents": {
                "highlights": {"maxCharacters": _MAX_SNIPPET_CHARS},
            },
        }
        try:
            response = await self._http().post(
                "https://api.exa.ai/search",
                headers={
                    "x-api-key": self.api_key,
                    "content-type": "application/json",
                },
                json=payload,
            )
        except httpx.TransportError as exc:
            raise WebSearchProviderError(
                self.name, f"Network error: {type(exc).__name__}"
            ) from exc

        if response.status_code >= 400:
            raise WebSearchProviderError(
                self.name,
                f"Exa returned HTTP {response.status_code}",
                status_code=response.status_code,
                retry_after=response.headers.get("retry-after"),
            )
        data = response.json()
        raw_results = data.get("results") or []
        results: list[WebSearchResult] = []
        for item in raw_results[: self.max_results]:
            if not isinstance(item, dict):
                continue
            highlights = item.get("highlights") or []
            snippet_raw = (
                " ".join(str(h) for h in highlights if h)
                or str(item.get("text") or "")
            )
            snippet = " ".join(snippet_raw.split())[:_MAX_SNIPPET_CHARS]
            results.append(
                WebSearchResult(
                    title=str(item.get("title") or "").strip()[:160],
                    url=str(item.get("url") or "").strip(),
                    snippet=snippet,
                    published_date=str(item.get("publishedDate") or "")[:32],
                )
            )
        return [r for r in results if r.url or r.snippet]


class TavilySearchProvider(BaseWebSearchProvider):
    """Tavily Search API (`POST https://api.tavily.com/search`)."""

    def __init__(
        self,
        *,
        name: str,
        api_key: str,
        max_results: int = 5,
        timeout: float = 12.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            name=name,
            kind="tavily",
            api_key=api_key,
            max_results=max_results,
            timeout=timeout,
            client=client,
        )

    async def search(self, query: str) -> list[WebSearchResult]:
        payload: dict[str, Any] = {
            "query": query,
            "search_depth": "basic",
            "max_results": self.max_results,
            "include_answer": False,
        }
        try:
            response = await self._http().post(
                "https://api.tavily.com/search",
                headers={
                    "authorization": f"Bearer {self.api_key}",
                    "content-type": "application/json",
                },
                json=payload,
            )
        except httpx.TransportError as exc:
            raise WebSearchProviderError(
                self.name, f"Network error: {type(exc).__name__}"
            ) from exc

        if response.status_code >= 400:
            raise WebSearchProviderError(
                self.name,
                f"Tavily returned HTTP {response.status_code}",
                status_code=response.status_code,
                retry_after=response.headers.get("retry-after"),
            )
        data = response.json()
        raw_results = data.get("results") or []
        results: list[WebSearchResult] = []
        for item in raw_results[: self.max_results]:
            if not isinstance(item, dict):
                continue
            snippet = " ".join(str(item.get("content") or "").split())[
                :_MAX_SNIPPET_CHARS
            ]
            results.append(
                WebSearchResult(
                    title=str(item.get("title") or "").strip()[:160],
                    url=str(item.get("url") or "").strip(),
                    snippet=snippet,
                    published_date=str(item.get("published_date") or "")[:32],
                )
            )
        return [r for r in results if r.url or r.snippet]


class SerperSearchProvider(BaseWebSearchProvider):
    """Serper Google SERP API (`POST https://google.serper.dev/search`)."""

    def __init__(
        self,
        *,
        name: str,
        api_key: str,
        max_results: int = 5,
        timeout: float = 12.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            name=name,
            kind="serper",
            api_key=api_key,
            max_results=max_results,
            timeout=timeout,
            client=client,
        )

    async def search(self, query: str) -> list[WebSearchResult]:
        payload: dict[str, Any] = {"q": query, "num": self.max_results}
        try:
            response = await self._http().post(
                "https://google.serper.dev/search",
                headers={
                    "x-api-key": self.api_key,
                    "content-type": "application/json",
                },
                json=payload,
            )
        except httpx.TransportError as exc:
            raise WebSearchProviderError(
                self.name, f"Network error: {type(exc).__name__}"
            ) from exc

        if response.status_code >= 400:
            raise WebSearchProviderError(
                self.name,
                f"Serper returned HTTP {response.status_code}",
                status_code=response.status_code,
                retry_after=response.headers.get("retry-after"),
            )
        data = response.json()
        results: list[WebSearchResult] = []
        for bucket in (data.get("news") or [], data.get("organic") or []):
            for item in bucket:
                if len(results) >= self.max_results:
                    break
                if not isinstance(item, dict):
                    continue
                snippet = " ".join(str(item.get("snippet") or "").split())[
                    :_MAX_SNIPPET_CHARS
                ]
                results.append(
                    WebSearchResult(
                        title=str(item.get("title") or "").strip()[:160],
                        url=str(item.get("link") or "").strip(),
                        snippet=snippet,
                        published_date=str(item.get("date") or "")[:32],
                    )
                )
        return [r for r in results if r.url or r.snippet]


class WebSearchRouter:
    """Yapılandırılmış ücretsiz web arama yuvaları arasında failover yönlendiricisi."""

    def __init__(
        self,
        providers: list[BaseWebSearchProvider],
        order: list[str],
    ) -> None:
        by_name = {p.name: p for p in providers if p.configured}
        self.providers = [by_name[name] for name in order if name in by_name]
        for provider in by_name.values():
            if provider not in self.providers:
                self.providers.append(provider)
        self._states = {p.name: SearchSlotState() for p in self.providers}
        self._cursor = 0

    @property
    def enabled(self) -> bool:
        return bool(self.providers)

    @staticmethod
    def _cooldown_seconds(error: WebSearchProviderError) -> float:
        if error.status_code == 429:
            try:
                return max(5.0, float(error.retry_after or 60.0))
            except ValueError:
                return 60.0
        if error.status_code in {401, 402, 403}:
            return 300.0
        return 30.0

    def _ordered_available(self) -> tuple[list[BaseWebSearchProvider], float | None]:
        if not self.providers:
            return [], None
        now = time.monotonic()
        start = self._cursor % len(self.providers)
        self._cursor = (self._cursor + 1) % len(self.providers)
        rotated = self.providers[start:] + self.providers[:start]
        ready: list[BaseWebSearchProvider] = []
        waits: list[float] = []
        for provider in rotated:
            state = self._states[provider.name]
            wait = max(0.0, state.cooldown_until - now)
            if wait <= 0:
                ready.append(provider)
            else:
                waits.append(wait)
        return ready, min(waits) if waits else None

    async def search(self, query: str) -> tuple[str, list[WebSearchResult]]:
        """İlk sağlıklı sağlayıcıdan arama yap; başarısızsa sonrakine geç."""
        clean_query = " ".join(query.split())[:_MAX_QUERY_CHARS].strip()
        if not clean_query:
            return "", []
        ready, earliest_retry = self._ordered_available()
        if not ready:
            if earliest_retry is not None:
                retry = max(1, int(earliest_retry + 0.999))
                raise APIWrapperError(
                    "All configured web search providers are cooling down.",
                    status_code=503,
                    err_type="upstream_error",
                    code="web_search_cooldown",
                    headers={"retry-after": str(retry)},
                )
            raise UpstreamUnavailableError(
                "Web search model requires EXA_API_KEY, TAVILY_API_KEY, or SERPER_API_KEY."
            )

        last_error: WebSearchProviderError | None = None
        for provider in ready:
            state = self._states[provider.name]
            day = datetime.now(timezone.utc).date().isoformat()
            if state.day != day:
                state.day = day
                state.daily_attempts = 0
            state.attempts += 1
            state.daily_attempts += 1
            metrics.inc(
                "apiwrapper_web_search_attempts_total",
                labels={"provider": provider.name},
            )
            try:
                results = await provider.search(clean_query)
                state.successes += 1
                state.last_status = 200
                state.last_error = ""
                state.cooldown_until = 0.0
                return provider.name, results
            except WebSearchProviderError as exc:
                last_error = exc
                state.failures += 1
                state.last_status = exc.status_code
                state.last_error = (
                    "network" if exc.status_code is None else f"http_{exc.status_code}"
                )
                cooldown = self._cooldown_seconds(exc)
                state.cooldown_until = max(
                    state.cooldown_until, time.monotonic() + cooldown
                )
                logger.warning(
                    "web_search_provider_failed",
                    provider=provider.name,
                    status=exc.status_code,
                    cooldown_seconds=round(cooldown, 1),
                )

        assert last_error is not None
        raise APIWrapperError(
            f"Web search failed across configured providers ({last_error.provider}).",
            status_code=502,
            err_type="upstream_error",
            code="web_search_failed",
        )

    def snapshot(self) -> list[dict[str, object]]:
        now = time.monotonic()
        out: list[dict[str, object]] = []
        for provider in self.providers:
            state = self._states[provider.name]
            remaining = max(0.0, state.cooldown_until - now)
            out.append(
                {
                    "name": provider.name,
                    "kind": provider.kind,
                    "configured": True,
                    "available": remaining <= 0,
                    "cooldown_remaining_seconds": round(remaining, 1),
                    "attempts": state.attempts,
                    "daily_attempts": state.daily_attempts,
                    "successes": state.successes,
                    "failures": state.failures,
                    "last_status": state.last_status,
                    "last_error": state.last_error or None,
                }
            )
        return out

    async def shutdown(self) -> None:
        for provider in self.providers:
            await provider.shutdown()


def build_web_search_router(settings: Settings) -> WebSearchRouter:
    """Ortam ayarlarından ücretsiz web arama yönlendiricisini kur."""
    max_results = max(1, min(10, int(settings.web_search_max_results)))
    timeout = max(2.0, float(settings.web_search_timeout_seconds))
    candidates: list[BaseWebSearchProvider] = [
        ExaSearchProvider(
            name="exa-1",
            api_key=settings.exa_api_key,
            max_results=max_results,
            timeout=timeout,
        ),
        ExaSearchProvider(
            name="exa-2",
            api_key=settings.exa_api_key_2,
            max_results=max_results,
            timeout=timeout,
        ),
        TavilySearchProvider(
            name="tavily-1",
            api_key=settings.tavily_api_key,
            max_results=max_results,
            timeout=timeout,
        ),
        TavilySearchProvider(
            name="tavily-2",
            api_key=settings.tavily_api_key_2,
            max_results=max_results,
            timeout=timeout,
        ),
        SerperSearchProvider(
            name="serper-1",
            api_key=settings.serper_api_key,
            max_results=max_results,
            timeout=timeout,
        ),
    ]
    configured = [p for p in candidates if p.configured]
    return WebSearchRouter(configured, settings.web_search_order)


def extract_search_query(request: ChatCompletionRequest) -> str:
    """Son kullanıcı mesajından kompakt arama sorgusu çıkar."""
    for message in reversed(request.messages):
        if message.role == "user":
            text = " ".join(message.text_content().split()).strip()
            if text:
                return text[:_MAX_QUERY_CHARS]
    for message in reversed(request.messages):
        text = " ".join(message.text_content().split()).strip()
        if text:
            return text[:_MAX_QUERY_CHARS]
    return ""


def format_web_context(
    query: str, results: list[WebSearchResult], *, provider_name: str = ""
) -> str:
    """Token israfı yapmadan LLM'e verilecek kompakt web arama bağlamı."""
    today = datetime.now(timezone.utc).date().isoformat()
    if not results:
        return (
            f"[Canlı Web Arama ({today}) — Sorgu: {query}]\n"
            "Arama sonucunda güncel kayıt bulunamadı. Bunu açıkça belirt ve uydurma."
        )
    lines = [
        f"[Canlı Web Arama ({today}, kaynak: {provider_name or 'web'}) — Sorgu: {query}]",
        "Aşağıdaki güncel web sonuçlarına dayanarak doğrudan, net ve gereksiz uzatma "
        "yapmadan yanıt ver; mümkünse kaynak URL'lerini ekle:",
    ]
    for idx, item in enumerate(results, 1):
        date_tag = f" ({item.published_date})" if item.published_date else ""
        title = item.title or item.url or f"Sonuç {idx}"
        lines.append(f"{idx}. {title}{date_tag}")
        if item.url:
            lines.append(f"   URL: {item.url}")
        if item.snippet:
            lines.append(f"   Özet: {item.snippet}")
    return "\n".join(lines)


def inject_web_context(
    request: ChatCompletionRequest,
    query: str,
    results: list[WebSearchResult],
    *,
    provider_name: str = "",
) -> ChatCompletionRequest:
    """Orijinal isteği bozmadan web bağlamını başa sistem mesajı olarak ekle."""
    context_msg = ChatMessage(
        role="system",
        content=format_web_context(query, results, provider_name=provider_name),
    )
    return request.model_copy(update={"messages": [context_msg, *request.messages]})
