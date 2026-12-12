"""OpenAI isteğinin girdi doğrulaması (filo yolunun tek kapısı)."""

from __future__ import annotations

from app.adapters.prompt_builder import build_prompt
from app.core.config import Settings
from app.core.errors import InvalidRequestError, PayloadTooLargeError
from app.schemas.openai import ChatCompletionRequest

#: Upstream'in desteklemediği ve politikaya tabi parametreler.
UNSUPPORTED_FIELDS = (
    "temperature",
    "top_p",
    "presence_penalty",
    "frequency_penalty",
    "seed",
    "max_tokens",
    "max_completion_tokens",
    "response_format",
    "tools",
    "tool_choice",
)


def _requested_unsupported(request: ChatCompletionRequest) -> list[str]:
    present: list[str] = []
    for field in UNSUPPORTED_FIELDS:
        value = getattr(request, field, None)
        if value is not None:
            present.append(field)
    return present


def validate_request(request: ChatCompletionRequest, settings: Settings) -> None:
    """Girdi sertleştirme ve desteklenmeyen parametre politikası."""
    if not request.messages:
        raise InvalidRequestError(
            "'messages' must contain at least one message.", param="messages"
        )
    if len(request.messages) > settings.max_messages:
        raise PayloadTooLargeError(
            f"Too many messages: {len(request.messages)} > {settings.max_messages}.",
            param="messages",
        )
    if request.n is not None and request.n > 1:
        raise InvalidRequestError(
            "Only n=1 is supported by the provider fleet.", param="n"
        )
    # Yalnız system mesajı / tamamen boş içerik: upstream'e boş prompt gitmesin.
    has_turn = any(m.role in ("user", "tool", "function") for m in request.messages)
    has_text = any(m.text_content().strip() for m in request.messages)
    if not has_turn and not has_text:
        raise InvalidRequestError(
            "At least one message must contain non-empty content.", param="messages"
        )

    # Görsel data URL'leri text_content içinde yer tutucu olarak sayılır;
    # ham baytların sınırı BodyLimitMiddleware tarafından uygulanır.
    prompt = build_prompt(request.messages)
    if len(prompt) > settings.max_prompt_chars:
        raise PayloadTooLargeError(
            f"Prompt too long: {len(prompt)} characters (limit {settings.max_prompt_chars}).",
            param="messages",
        )

    if settings.unsupported_params == "error":
        offenders = _requested_unsupported(request)
        if offenders:
            raise InvalidRequestError(
                "Unsupported parameters for the provider fleet: "
                + ", ".join(sorted(offenders)),
                param=sorted(offenders)[0],
            )
