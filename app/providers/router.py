"""Sağlayıcılar arasında sıralı, ilk içerikten önce güvenli failover."""

from __future__ import annotations

from collections.abc import AsyncIterator

from app.core.errors import APIWrapperError, UpstreamError
from app.core.logging import get_logger
from app.providers.base import BaseProvider, ProviderError
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType, StreamEvent

logger = get_logger(__name__)


class FleetRouter:
    """Yapılandırılmış ücretsiz sağlayıcıları sırayla dener.

    Hedef web sitesi bilinçli olarak bu yönlendiricinin parçası değildir. Normal
    sohbet filosu tükenirse istek başarısız olur; Agent hesabına trafik sızmaz.
    """

    def __init__(self, providers: list[BaseProvider], order: list[str]) -> None:
        by_name = {provider.name: provider for provider in providers}
        self.providers = [by_name[name] for name in order if name in by_name]

    @property
    def enabled(self) -> bool:
        return bool(self.providers)

    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
        last_error: ProviderError | None = None
        for provider in self.providers:
            visible = False
            try:
                async for event in provider.stream(request):
                    if event.type is EventType.TEXT and event.text:
                        visible = True
                    yield event
                return
            except ProviderError as exc:
                last_error = exc
                logger.warning(
                    "fleet_provider_failed",
                    provider=provider.name,
                    status=exc.status_code,
                    retryable=exc.retryable,
                    visible=visible,
                )
                # İstemciye metin gittikten sonra başka yanıtla karıştırma. Kalıcı
                # 4xx de başka sağlayıcıda tekrar edilmemeli.
                if visible or not exc.retryable:
                    raise self._api_error(exc) from exc

        if last_error is not None:
            raise self._api_error(last_error) from last_error
        raise UpstreamError(
            "No free fleet provider is configured or available; target-site fallback "
            "is disabled."
        )

    @staticmethod
    def _api_error(error: ProviderError) -> APIWrapperError:
        headers = {"retry-after": error.retry_after} if error.retry_after else None
        status = 429 if error.status_code == 429 else 502
        return APIWrapperError(
            f"Provider {error.provider} could not complete the request.",
            status_code=status,
            err_type="rate_limit_error" if status == 429 else "upstream_error",
            code="upstream_rate_limited" if status == 429 else "upstream_failure",
            headers=headers,
        )

    async def shutdown(self) -> None:
        for provider in self.providers:
            await provider.shutdown()
