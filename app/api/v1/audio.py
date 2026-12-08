"""OpenAI-uyumlu `POST /v1/audio/transcriptions` (Groq Whisper ücretsiz filo desteği)."""

from __future__ import annotations

from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile

from app.core.errors import InvalidRequestError, UpstreamError, UpstreamUnavailableError
from app.core.logging import get_logger
from app.core.security import api_key_dependency

logger = get_logger(__name__)

router = APIRouter(tags=["audio"])

DEFAULT_WHISPER_MODEL = "whisper-large-v3-turbo"
MAX_AUDIO_BYTES = 20 * 1024 * 1024


def _groq_keys(request: Request) -> list[tuple[str, str, str]]:
    settings = request.app.state.settings
    base_url = settings.groq_base_url.rstrip("/")
    keys: list[tuple[str, str]] = []
    if settings.groq_api_key.strip():
        keys.append(("groq-1", settings.groq_api_key.strip()))
    if settings.groq_api_key_2.strip():
        keys.append(("groq-2", settings.groq_api_key_2.strip()))
    return [(slot, f"{base_url}/audio/transcriptions", key) for slot, key in keys]


@router.post("/audio/transcriptions", summary="Transcribe audio via Groq Whisper")
async def create_transcription(
    request: Request,
    file: UploadFile = File(...),
    model: str = Form(DEFAULT_WHISPER_MODEL),
    language: str | None = Form(None),
    prompt: str | None = Form(None),
    _api_key: str = Depends(api_key_dependency),
) -> dict[str, Any]:
    """Ses dosyasını Groq Whisper (`whisper-large-v3-turbo`) ile metne çevirir."""
    candidates = _groq_keys(request)
    if not candidates:
        raise UpstreamUnavailableError(
            "Audio transcription requires GROQ_API_KEY or GROQ_API_KEY_2."
        )

    payload = await file.read()
    if not payload:
        raise InvalidRequestError("Uploaded audio file is empty.", param="file")
    # Genel gövde sınırı multipart başlıklarını da içerir. Form alanlarına pay
    # bırak; çok büyük multipart zaten BodyLimitMiddleware'de 413 alır.
    body_limit = max(0, int(request.app.state.settings.max_body_bytes))
    file_limit = min(MAX_AUDIO_BYTES, max(0, body_limit - 64 * 1024))
    if len(payload) > file_limit:
        from app.core.errors import PayloadTooLargeError

        raise PayloadTooLargeError(
            f"Audio file exceeds {file_limit} bytes (multipart body limit {body_limit}).",
            param="file",
        )

    filename = file.filename or "voice.ogg"
    content_type = file.content_type or "audio/ogg"
    whisper_model = (model or DEFAULT_WHISPER_MODEL).strip() or DEFAULT_WHISPER_MODEL
    if whisper_model in {"fleet", "max", "max-auto", "free"}:
        whisper_model = DEFAULT_WHISPER_MODEL

    data: dict[str, str] = {"model": whisper_model}
    if language and language.strip():
        data["language"] = language.strip()
    if prompt and prompt.strip():
        data["prompt"] = prompt.strip()

    shared_client: httpx.AsyncClient | None = getattr(
        request.app.state, "audio_http_client", None
    )
    own_client = shared_client is None
    client = shared_client or httpx.AsyncClient(timeout=httpx.Timeout(60.0))

    last_error: str = "Groq Whisper request failed"
    last_status: int = 502
    try:
        for slot, endpoint, api_key in candidates:
            try:
                response = await client.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {api_key}"},
                    data=data,
                    files={"file": (filename, payload, content_type)},
                )
            except httpx.HTTPError as exc:
                last_error = f"{slot}: {type(exc).__name__}"
                last_status = 502
                logger.warning("audio_transcription_network_error", slot=slot, error=last_error)
                continue

            if response.status_code == 200:
                try:
                    parsed = response.json()
                except ValueError as exc:
                    raise UpstreamError(
                        "Invalid JSON from Groq audio transcription endpoint.",
                        status_code=502,
                        code="invalid_upstream_response",
                    ) from exc
                return {
                    "text": str(parsed.get("text") or "").strip(),
                    "model": whisper_model,
                    "provider": slot,
                }

            last_status = response.status_code
            last_error = f"{slot} HTTP {response.status_code}"
            logger.warning(
                "audio_transcription_upstream_error",
                slot=slot,
                status_code=response.status_code,
            )
            if response.status_code in {400, 413, 415, 422}:
                raise InvalidRequestError(
                    f"Audio transcription rejected (HTTP {response.status_code}).",
                    param="file",
                )
    finally:
        if own_client:
            await client.aclose()

    if last_status == 429:
        raise UpstreamError(
            f"All Groq Whisper slots rate limited ({last_error}).",
            status_code=429,
            err_type="rate_limit_error",
            code="upstream_rate_limited",
        )
    raise UpstreamError(
        f"Audio transcription failed across Groq slots ({last_error}).",
        status_code=502,
        code="upstream_bad_gateway",
    )
