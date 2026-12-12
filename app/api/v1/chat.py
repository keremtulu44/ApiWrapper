"""`/v1/chat/completions` ve `/v1/completions` uç noktaları."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from app.api.deps import get_completion_service
from app.api.disconnect import cancel_on_disconnect
from app.api.streaming import GuardedStreamingResponse
from app.core.errors import InvalidRequestError
from app.core.security import api_key_dependency
from app.schemas.openai import ChatCompletionRequest, ChatCompletionResponse, ChatMessage
from app.services.completion_service import Admission, CompletionService
from app.utils.sse import SSE_HEADERS

router = APIRouter(tags=["chat"], dependencies=[Depends(api_key_dependency)])


def _admission(request: Request) -> Admission:
    """İsteğin kaynağı: dış API istemcisi ya da botun kendi çağrısı."""
    source = (request.headers.get("x-apiwrapper-source") or "").strip().lower()
    return Admission(label=source if source in {"telegram", "ask"} else "api")


@router.post(
    "/chat/completions",
    response_model=None,
    summary="Create a chat completion (OpenAI-compatible)",
)
async def create_chat_completion(
    body: ChatCompletionRequest,
    request: Request,
    service: CompletionService = Depends(get_completion_service),
) -> ChatCompletionResponse | StreamingResponse:
    """OpenAI Chat Completions ile uyumlu tamamlama üretir."""
    service.validate_client_request(body)
    if body.stream:
        async def is_disconnected() -> bool:
            try:
                return await request.is_disconnected()
            except Exception:  # pragma: no cover - transport'a bağlı
                return False

        # Korumalı yanıt: akış yarıda biterse üretici kapatılır, sıra bırakılır.
        return GuardedStreamingResponse(
            service.stream_completion(
                body,
                is_disconnected=is_disconnected,
                admission=_admission(request),
            ),
            media_type="text/event-stream",
            headers={k: v for k, v in SSE_HEADERS.items() if k != "Content-Type"},
        )

    # İstekler sıradan geçer: cevabı beklemekten vazgeçmiş bir istemcinin isteği
    # sırada kalmasın. Upstream'e gönderilmiş istek ise yarıda kesilmez; canlı
    # sürümdeki gibi sonuna kadar sürer (bkz. `app/api/disconnect.py`).
    admission = _admission(request)
    return await cancel_on_disconnect(
        request,
        service.create_completion(body, admission=admission),
        committed=lambda: admission.sent,
    )


@router.post(
    "/completions",
    response_model=None,
    summary="Legacy text completion (mapped onto chat)",
)
async def create_text_completion(
    payload: dict[str, Any],
    request: Request,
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

    service.validate_client_request(chat_body)
    if chat_body.stream:
        async def is_disconnected() -> bool:
            try:
                return await request.is_disconnected()
            except Exception:  # pragma: no cover
                return False

        # Korumalı yanıt: akış yarıda biterse üretici kapatılır, sıra bırakılır.
        return GuardedStreamingResponse(
            service.stream_completion(
                chat_body, is_disconnected=is_disconnected, admission=_admission(request)
            ),
            media_type="text/event-stream",
            headers={k: v for k, v in SSE_HEADERS.items() if k != "Content-Type"},
        )

    admission = _admission(request)
    completion = await cancel_on_disconnect(
        request,
        service.create_completion(chat_body, admission=admission),
        committed=lambda: admission.sent,
    )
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
