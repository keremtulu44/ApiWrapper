"""Bedava sağlayıcı filosunun ortak sözleşmesi ve hata türleri."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import StreamEvent

#: Sağlayıcının **kendi** kapasite yanıtı: bizim kotamız bitmedi, uç geçici olarak
#: meşgul. Z.ai/Zhipu `1305` ("service may be temporarily overloaded") ve Anthropic
#: tarzı `overloaded_error` bu sınıfta. Kardeş kodlar **hesap** sınırlarıdır ve buraya
#: dahil değildir: Z.ai `1302` (hesap eşzamanlılık) ve `1308` (kullanım tavanı).
#: Kaynak: https://docs.z.ai/api-reference/api-code (ölçüm: 2027-01-01 `/testapi`).
BUSY_UPSTREAM_CODES: frozenset[str] = frozenset({"1305", "overloaded", "overloaded_error"})


#: Geçici-yük sinyali yalnız bu durumlarda aranır. 401/403/404 bizim hatamızdır ve
#: hangi kodla gelirse gelsin tekrar denemek boşa kota harcar.
BUSY_STATUSES: frozenset[int] = frozenset({429, 503, 529})
#: Sağlayıcı iş kodu **elle** geldiğinde güvenilen ek durumlar: SSE akışının ortasında
#: dönen hataları biz 502 olarak işaretliyoruz, oysa 1305 orada da 1305'tir.
BUSY_CODE_STATUSES: frozenset[int] = frozenset({*BUSY_STATUSES, 502})


def is_busy_error(error: object) -> bool:
    """Hata "sen kota yedin" değil "uç şu an meşgul" mü? (geçici, model bazlı)

    Ölçüt önce sağlayıcının **iş kodu**, sonra HTTP durumu; mesaj metni yalnız kod
    verilmemişse kullanılır. Yorum en koyu durumda kalır: tanımadığımız bir kod ya
    da 4xx kimlik hatası her zaman "kalıcı" sayılır.
    """
    status = getattr(error, "status_code", None)
    code = str(getattr(error, "upstream_code", "") or "").strip().lower()
    if code:
        return status in BUSY_CODE_STATUSES and code in BUSY_UPSTREAM_CODES
    if status not in BUSY_STATUSES:
        return False
    text = str(error or "").lower()
    return "overloaded" in text or "temporarily" in text


class ProviderError(Exception):
    """Bir filo sağlayıcısının güvenli, sınıflandırılmış hatası.

    `upstream_code`: sağlayıcının gövdesindeki **iş kodu** (`"1305"` gibi). Kota mı,
    uç meşguli mi ayrımı buna dayanır; boşsa sağlayıcı kod vermedi ve en koyu
    yorum (hesap kotası) uygulanır.
    """

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = True,
        retry_after: str | None = None,
        upstream_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after = retry_after
        self.upstream_code = upstream_code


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
