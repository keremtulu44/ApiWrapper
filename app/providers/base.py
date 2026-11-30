"""Bedava sağlayıcı filosunun ortak sözleşmesi ve hata türleri."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import StreamEvent


class ProviderError(Exception):
    """Bir filo sağlayıcısının güvenli, sınıflandırılmış hatası."""

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = True,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after = retry_after


class BaseProvider(ABC):
    """Bir sohbet isteğini iç StreamEvent akışına çeviren sağlayıcı."""

    name: str

    @abstractmethod
    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
        """İsteği gönder ve sağlayıcıdan gelen olayları üret."""
        if False:  # pragma: no cover - async generator sözleşmesi
            yield StreamEvent  # type: ignore[misc]

    @abstractmethod
    async def shutdown(self) -> None:
        """Sağlayıcının sahip olduğu kaynakları kapat."""
