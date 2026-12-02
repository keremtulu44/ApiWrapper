"""`/v1/chat/completions` ve `/v1/completions` uç noktaları."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse

from app.api.deps import get_completion_service
from app.api.disconnect import cancel_on_disconnect
from app.api.streaming import GuardedStreamingResponse
from app.core.errors import InvalidRequestError
from app.core.logging import get_logger
from app.core.security import api_key_dependency
from app.schemas.openai import ChatCompletionRequest, ChatCompletionResponse, ChatMessage
from app.services.alerting import source_is_quiet
from app.services.completion_service import Admission, CompletionService
from app.services.lanes import ACCOUNT_HEADER
from app.services.request_queue import SOURCE_HEADER, max_queue_wait, source_label
from app.utils.sse import SSE_HEADERS

logger = get_logger(__name__)

router = APIRouter(tags=["chat"], dependencies=[Depends(api_key_dependency)])


def _pinned_slot(request: Request) -> int | None:
    """`x-apiwrapper-account: N` başlığı isteği N. hesaba sabitler (yoksa ``None``).

    Keepalive her hesabı kendi probe'uyla dener; operatör de tek bir hesabı elle
    sınayabilir. Sabitlenen istek hesabın sağlığına bakılmadan gönderilir ve
    başka hesaba taşınmaz.
    """
    raw = (request.headers.get(ACCOUNT_HEADER) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise InvalidRequestError(
            f"'{ACCOUNT_HEADER}' must be an account slot number (1, 2, ...).",
            param=ACCOUNT_HEADER,
        ) from exc


def _report_reroutes(
    request: Request, service: CompletionService, admission: Admission, *, answered: bool
) -> None:
    """İstek başka hesaba taşındıysa arızalanan hesabı operatöre bildirir.

    İstemci (ör. Telegram sohbeti) normal bir cevap görür; bildirim olmazsa bir
    hesabın devreden çıktığı o hesabın bir sonraki probe'una dek fark edilmezdi.
    """
    if not admission.reroutes:
        return
    alerter = getattr(request.app.state, "alerter", None)
    tasks = getattr(request.app.state, "tasks", None)
    if alerter is None or tasks is None:
        return
    request_id = getattr(request.state, "request_id", None) or "-"
    if source_is_quiet(request.headers.get(SOURCE_HEADER)):
        # Otopilotun kendi çağrısı: aynı hesap arızasını koşunun kendi özeti
        # bildirir; burada ikinci bir Telegram mesajı üretmeyiz.
        logger.info(
            "chat_alert_suppressed",
            request_id=request_id,
            reroutes=len(admission.reroutes),
        )
        return
    for report in service.reroute_reports(
        admission, request_id=request_id, answered=answered, source="chat"
    ):
        tasks.spawn(alerter.notify(report), name="chat-alert")


def _ascii_header(value: str, limit: int = 120) -> str:
    """Başlık değerini HTTP'nin sınırlarına indirir (yankılanan istemci girdisi).

    İki temizlik yapılır:

    1. **Kontrol karakterleri silinir.** `model` alanı istemcinin serbest
       metnidir; içine yazdığı satır sonu yanıt başlığına kopyalanırsa bu bir
       başlık enjeksiyonudur (HTTP yanıt bölme). Ölçüldü: `model` değerine
       `"fleet\\nX-Injected: 1"` yazan istemci bu satırı olduğu gibi geri
       alıyordu (bkz. `docs/SORUN_TESPIT_2026_12_02.md` S-03).
    2. **ASCII dışı karakterler `?`'ye iner.** HTTP başlıkları Latin-1'dir;
       Türkçe/Çince model adları yanıtı kodlama hatasıyla patlatırdı.
    """
    printable = "".join(ch for ch in value if ch >= " " and ch != "\x7f")
    return printable.encode("ascii", "replace").decode("ascii").strip()[:limit]


def _model_headers(admission: Admission) -> dict[str, str]:
    """Model adı hoşgörülü çözüldüyse istemciye **ne olduğunu** söyleyen başlıklar.

    Dış istemci `model` alanına bu kapının tanımadığı bir ad yazdığında istek
    düşmez, ücretsiz filodan cevaplanır. Cevabın `model` alanı sanal kaydı
    (`fleet`, `fast` …) gösterdiği için seçim ayrıca başlıkla bildirilir:
    istemci hangi profilin cevapladığını ve kendi adının tanınmadığını görür.
    """
    if not admission.model_resolved or admission.model_strategy == "exact":
        return {}
    return {
        "x-apiwrapper-model": _ascii_header(admission.model_resolved),
        "x-apiwrapper-model-requested": _ascii_header(admission.model_requested),
        "x-apiwrapper-model-strategy": _ascii_header(admission.model_strategy, 32),
    }


def _admission(
    request: Request, service: CompletionService, model: str | None = None
) -> Admission:
    """İsteğin sıra etiketi: servisin kendi probe'u/botu ya da dış API istemcisi.

    `model` verildiğinde çözümleme burada da yapılır: akışlı yanıtın başlıkları
    SSE gövdesi başlamadan **önce** gönderildiği için, hangi kaydın seçildiği
    ancak bu noktada başlığa yazılabilir. Çağrı saftır ve önbelleklidir; servisin
    kendi çözümlemesiyle birebir aynı sonucu verir.
    """
    label = source_label(request.headers.get(SOURCE_HEADER))
    admission = Admission(
        label=label, max_wait=max_queue_wait(label), account_slot=_pinned_slot(request)
    )
    if model is not None:
        service.resolve_model(model, admission)
    return admission


@router.post(
    "/chat/completions",
    response_model=None,
    summary="Create a chat completion (OpenAI-compatible)",
)
async def create_chat_completion(
    body: ChatCompletionRequest,
    request: Request,
    response: Response,
    service: CompletionService = Depends(get_completion_service),
) -> ChatCompletionResponse | StreamingResponse:
    """OpenAI Chat Completions ile uyumlu tamamlama üretir."""
    # İstemcinin `conversation_id` gönderemediği durumlarda (Continue, OpenAI SDK)
    # sohbet yeniden kullanımı API anahtarı parmak izine bağlanır.
    client_identity: str | None = getattr(request.state, "client_fingerprint", None)

    if body.stream:
        async def is_disconnected() -> bool:
            try:
                return await request.is_disconnected()
            except Exception:  # pragma: no cover - transport'a bağlı
                return False

        admission = _admission(request, service, body.model)
        headers = {k: v for k, v in SSE_HEADERS.items() if k != "Content-Type"}
        # SSE başlıkları gövdeden önce gittiği için model şeffaflığı buradadır.
        headers.update(_model_headers(admission))
        # Korumalı yanıt: akış yarıda biterse üretici kapatılır, sıra bırakılır.
        return GuardedStreamingResponse(
            service.stream_completion(
                body,
                is_disconnected=is_disconnected,
                client_identity=client_identity,
                admission=admission,
            ),
            media_type="text/event-stream",
            headers=headers,
        )

    # İstekler sıradan geçer: cevabı beklemekten vazgeçmiş bir istemcinin isteği
    # sırada kalmasın. Upstream'e gönderilmiş istek ise yarıda kesilmez; canlı
    # sürümdeki gibi sonuna kadar sürer (bkz. `app/api/disconnect.py`).
    admission = _admission(request, service, body.model)
    answered = False
    try:
        completion = await cancel_on_disconnect(
            request,
            service.create_completion(
                body, client_identity=client_identity, admission=admission
            ),
            committed=lambda: admission.sent,
        )
        answered = True
        for key, value in _model_headers(admission).items():
            response.headers[key] = value
        return completion
    finally:
        _report_reroutes(request, service, admission, answered=answered)


@router.post(
    "/completions",
    response_model=None,
    summary="Legacy text completion (mapped onto chat)",
)
async def create_text_completion(
    payload: dict[str, Any],
    request: Request,
    response: Response,
    service: CompletionService = Depends(get_completion_service),
) -> Any:
    """Eski `/v1/completions` biçimini sohbet formatına eşler."""
    prompt = payload.get("prompt")
    if isinstance(prompt, list):
        prompt = "\n".join(str(p) for p in prompt)
    if not isinstance(prompt, str) or not prompt.strip():
        raise InvalidRequestError("'prompt' must be a non-empty string.", param="prompt")

    chat_body = ChatCompletionRequest(
        model=str(payload.get("model", "")),
        messages=[ChatMessage(role="user", content=prompt)],
        stream=bool(payload.get("stream", False)),
        max_tokens=payload.get("max_tokens"),
        temperature=payload.get("temperature"),
        top_p=payload.get("top_p"),
        stop=payload.get("stop"),
        user=payload.get("user"),
    )

    if chat_body.stream:
        async def is_disconnected() -> bool:
            try:
                return await request.is_disconnected()
            except Exception:  # pragma: no cover
                return False

        admission = _admission(request, service, chat_body.model)
        headers = {k: v for k, v in SSE_HEADERS.items() if k != "Content-Type"}
        headers.update(_model_headers(admission))
        # Korumalı yanıt: akış yarıda biterse üretici kapatılır, sıra bırakılır.
        return GuardedStreamingResponse(
            service.stream_completion(
                chat_body, is_disconnected=is_disconnected, admission=admission
            ),
            media_type="text/event-stream",
            headers=headers,
        )

    admission = _admission(request, service, chat_body.model)
    completion = await cancel_on_disconnect(
        request,
        service.create_completion(chat_body, admission=admission),
        committed=lambda: admission.sent,
    )
    for key, value in _model_headers(admission).items():
        response.headers[key] = value
    return {
        "id": completion.id.replace("chatcmpl-", "cmpl-"),
        "object": "text_completion",
        "created": completion.created,
        "model": completion.model,
        "choices": [
            {
                "index": 0,
                "text": completion.choices[0].message.content or "",
                "finish_reason": completion.choices[0].finish_reason,
                "logprobs": None,
            }
        ],
        "usage": completion.usage.model_dump(),
    }
