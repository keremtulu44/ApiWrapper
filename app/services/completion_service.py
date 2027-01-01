"""Sohbet tamamlama orkestrasyonu: filo yönlendirmesi üzerinden stream ve non-stream."""

from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

from app.adapters.openai_to_upstream import validate_request as validate_chat_request
from app.adapters.prompt_builder import build_prompt
from app.adapters.upstream_to_openai import (
    build_usage,
    make_completion,
    make_content_chunk,
    make_finish_chunk,
    make_role_chunk,
    make_usage_chunk,
)
from app.core.config import Settings
from app.core.errors import (
    APIWrapperError,
    InvalidRequestError,
    UpstreamError,
    UpstreamUnavailableError,
)
from app.core.logging import get_logger
from app.core.metrics import metrics
from app.providers.catalog import BY_ID, VISION_SLOTS
from app.providers.router import FleetRouter
from app.schemas.openai import ChatCompletionRequest, ChatCompletionResponse
from app.schemas.upstream import EventType, StreamEvent
from app.services.model_registry import ModelRegistry
from app.services.web_search import (
    WebSearchRouter,
    extract_search_query,
    inject_web_context,
)
from app.utils.ids import new_completion_id, now_ts
from app.utils.sse import sse_done, sse_event
from app.utils.text import SurrogateJoiner, repair_surrogates
from app.utils.tokens import count_tokens, tiktoken_available

logger = get_logger(__name__)


@dataclass(slots=True)
class Admission:
    """Bir isteğin filo yolculuğunda ölçülen süreleri ve sonucu."""

    #: Loglarda ve yönetim ucunda görünen kaynak ("api", "ask", "telegram").
    label: str = "api"
    #: True: istek en az bir kez filoya gönderildi. Akışsız sohbet ucu buna
    #: bakar: gönderilmiş istek, istemcisi kopsa da yarıda kesilmez (bkz.
    #: `app/api/disconnect.py`).
    sent: bool = False
    #: Servis doldurur: işlemde geçen süre (saniye).
    duration: float = 0.0


#: İstemciye içerik taşıyan olay türleri. Akış yolunda istemciye giden tek şey
#: `EventType.TEXT` delta'sıdır (`make_content_chunk`); `REASONING`, `DATA`,
#: `TOOL_*`, `MESSAGE_ANNOTATION` ve `FINISH` olayları parse edilir ama tek
#: bayt bile iletilmez. Bunları "gönderildi" saymak, düşünme (thinking)
#: modellerinde devri haksız yere kapatırdı: bu modeller metinden önce düşünme
#: delta'ları gönderir, dolayısıyla istemciye hiçbir şey ulaşmamışken
#: `emitted > 0` olur ve sağlayıcı devri yapılamazdı.
_CLIENT_VISIBLE_EVENTS = frozenset({EventType.TEXT})


def _dump(chunk) -> dict:
    """Chunk'ı OpenAI'ye yakın biçimde serialize eder (boş alanlar atlanır).

    `delta.content` bir istisnadır: içerik parçası her zaman görünmelidir.
    """
    data = chunk.model_dump(exclude_none=True)
    for choice in data.get("choices", []):
        delta = choice.get("delta")
        if isinstance(delta, dict) and "content" not in delta and choice.get(
            "finish_reason"
        ) is None:
            delta["content"] = ""
    return data


class StopSequenceTracker:
    """Yerel stop-sequence kesme mantığı (sağlayıcıya stop gönderilmez)."""

    def __init__(self, stops: list[str]) -> None:
        self.stops = [s for s in stops if s]
        self.max_len = max((len(s) for s in self.stops), default=0)
        self._pending = ""
        self.triggered = False

    def process(self, chunk: str) -> str:
        """Yayınlanabilir metni döndürür; stop bulunursa `triggered` işaretlenir."""
        if not self.stops or self.triggered:
            return "" if self.triggered else chunk

        buffer = self._pending + chunk
        earliest = -1
        for stop in self.stops:
            idx = buffer.find(stop)
            if idx != -1 and (earliest == -1 or idx < earliest):
                earliest = idx
        if earliest != -1:
            self.triggered = True
            self._pending = ""
            return buffer[:earliest]

        # Kısmi eşleşme olabilecek kuyruğu beklet.
        hold = max(0, self.max_len - 1)
        if hold and len(buffer) > hold:
            emit, self._pending = buffer[:-hold], buffer[-hold:]
            return emit
        if hold:
            self._pending = buffer
            return ""
        self._pending = ""
        return buffer

    def flush(self) -> str:
        if self.triggered:
            return ""
        pending, self._pending = self._pending, ""
        return pending


#: Görev profilinin yuva sırası. **Kural:** listede olmayan yuva bu profilde hiç
#: denenmez; yapılandırılmamış yuva `FleetRouter`da zaten elenir. Sıra, ölçülen
#: gecikme + ücretsiz kota büyüklüğüne göre verilir: hızlı profilde Groq/Cloudflare
#: (0,1-1,4 sn) önde, derin/kod profilde NIM ve Qwen ailesi önde.
_TASK_PREFERRED_ORDER: dict[str, tuple[str, ...]] = {
    "fast": (
        "groq-1",
        "groq-2",
        "cloudflare-1",
        "cloudflare-2",
        "requesty-2",
        "kilo-1",
        "gemini-2",
        "zai-1",
        "nvidia-2",
        "nvidia-1",
        "cohere-1",
        "zai-2",
        "gemini-1",
        "pollinations-1",
        "openrouter-2",
        "openrouter-1",
    ),
    "deep": (
        "groq-1",
        "nvidia-1",
        "gemini-1",
        "cloudflare-1",
        "requesty-1",
        "cohere-1",
        "zai-1",
        "openrouter-1",
        "groq-2",
        "nvidia-2",
        "gemini-2",
        "zai-2",
        "cloudflare-2",
        "kilo-1",
        "requesty-2",
        "openrouter-2",
    ),
    "code": (
        "groq-1",
        "nvidia-1",
        "cloudflare-1",
        "requesty-2",
        "zai-1",
        "openrouter-1",
        "groq-2",
        "nvidia-2",
        "cloudflare-2",
        "cohere-1",
        "gemini-1",
        "zai-2",
        "gemini-2",
        "kilo-1",
        "pollinations-1",
        "requesty-1",
        "openrouter-2",
    ),
    "vision": (
        "gemini-1",
        "gemini-2",
        "openrouter-2",
        "openrouter-1",
    ),
}
_MULTIMODAL_SLOTS: frozenset[str] = VISION_SLOTS


def _has_image_attachment(request: ChatCompletionRequest) -> bool:
    for msg in request.messages:
        if isinstance(msg.content, list):
            for part in msg.content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return True
    return False


class CompletionService:
    """OpenAI isteğini ücretsiz sağlayıcı filosuna taşıyan ana servis."""

    def __init__(
        self,
        settings: Settings,
        registry: ModelRegistry,
        fleet: FleetRouter | None = None,
        web_search: WebSearchRouter | None = None,
    ) -> None:
        self.settings = settings
        self.registry = registry
        self.fleet = fleet
        self.web_search = web_search

    # ------------------------------------------------------------ helpers
    @property
    def system_fingerprint(self) -> str:
        suffix = "tiktoken" if tiktoken_available() else "estimate"
        return f"fp_{self.settings.app_version.replace('.', '')}_{suffix}"

    @staticmethod
    def _translate(exc: Exception) -> APIWrapperError:
        """Sağlayıcı istisnalarını API hatalarına çevirir."""
        if isinstance(exc, APIWrapperError):
            return exc
        return UpstreamError(f"Unexpected fleet failure: {exc}")

    async def _events(
        self,
        request: ChatCompletionRequest,
        admission: Admission,
    ) -> AsyncIterator[StreamEvent]:
        """İsteği filoya yönlendirir (tek yol; hedef-site fallback yoktur)."""
        if self.fleet is None or not self.fleet.enabled:
            raise UpstreamUnavailableError(
                "The free provider fleet is not configured or enabled. "
                "Set at least one provider API key (GROQ_API_KEY, NVIDIA_API_KEY, "
                "CLOUDFLARE_API_KEY, GEMINI_API_KEY or OPENROUTER_API_KEY)."
            )

        admission.sent = True
        entry = self.registry.resolve(request.model)
        if entry.id == "web" and (self.web_search is None or not self.web_search.enabled):
            raise UpstreamUnavailableError(
                "Web search model is not configured (set EXA_API_KEY, "
                "TAVILY_API_KEY, or SERPER_API_KEY)."
            )

        effective_request = request
        if entry.id == "web" and self.web_search is not None:
            query = extract_search_query(request)
            if query:
                try:
                    search_provider, results = await self.web_search.search(query)
                    effective_request = inject_web_context(
                        request, query, results, provider_name=search_provider
                    )
                except Exception as exc:
                    logger.warning(
                        "web_search_fallback_to_fleet",
                        error_type=type(exc).__name__,
                    )
                    effective_request = inject_web_context(
                        request,
                        query,
                        [],
                        provider_name="arama-gecici-kapali",
                    )

        preferred_order = _TASK_PREFERRED_ORDER.get(entry.id)
        allowed_names: frozenset[str] | None = None
        if _has_image_attachment(effective_request):
            allowed_names = _MULTIMODAL_SLOTS
            if preferred_order is None:
                preferred_order = _TASK_PREFERRED_ORDER["vision"]
        elif entry.id == "vision":
            preferred_order = _TASK_PREFERRED_ORDER["vision"]

        assert self.fleet is not None  # `_events` bunu daraltır.
        selected_model = BY_ID.get(entry.id)
        # Görsel yeteneği metin testleriyle doğrulanmadı; mevcut vision
        # yönlendirmesini koru, rastgele metin modellerine görsel gönderme.
        if _has_image_attachment(effective_request):
            selected_model = None
        stream = self.fleet.stream(
            effective_request,
            preferred_order=preferred_order,
            allowed_names=allowed_names,
            **(
                {"selected_model": selected_model}
                if selected_model
                else {
                    "catalog_fallback": True,
                    "fallback_tier": "fast" if entry.id == "fast" else "strong",
                }
                if entry.id in {"fleet", "fast", "deep", "code", "web"}
                and not _has_image_attachment(effective_request)
                else {}
            ),
        )
        async for event in stream:
            yield event

    def validate_client_request(self, request: ChatCompletionRequest) -> None:
        """Akış başlıkları gönderilmeden ortak doğrulama."""
        self.registry.resolve(request.model)
        validate_chat_request(request, self.settings)
        if self.settings.fleet_enabled and (request.tools or request.tool_choice is not None):
            raise InvalidRequestError(
                "Tool calling is not supported by the provider fleet.", param="tools"
            )
        if self.settings.fleet_enabled and any(
            message.tool_calls or message.role in {"tool", "function"}
            for message in request.messages
        ):
            raise InvalidRequestError(
                "Tool call messages are not supported by the provider fleet.",
                param="messages",
            )

    # ------------------------------------------------------------ streaming
    async def stream_completion(
        self,
        request: ChatCompletionRequest,
        *,
        admission: Admission | None = None,
        is_disconnected=None,
    ) -> AsyncIterator[str]:
        """SSE gövdesini parça parça üretir. `[DONE]` her koşulda gönderilir."""
        admission = admission if admission is not None else Admission()
        events: AsyncIterator[StreamEvent] | None = None
        started = time.monotonic()
        completion_id = new_completion_id()
        entry = self.registry.resolve(request.model)
        created = now_ts()
        stopper = StopSequenceTracker(request.stop_sequences())
        # İki parçaya bölünmüş emoji yarımlarını birleştirir (bkz. `app/utils/text.py`).
        joiner = SurrogateJoiner()

        finish_reason = "stop"
        reported_usage: dict[str, int] = {}
        completion_text: list[str] = []
        actual_model = entry.id
        first_token_at: float | None = None
        usage_total_tokens: int | None = None
        stream_failed = False

        metrics.inc(
            "apiwrapper_requests_total",
            labels={"endpoint": "completions", "stream": "true"},
        )
        metrics.inc("apiwrapper_active_streams", 1.0)

        try:
            yield sse_event(_dump(make_role_chunk(completion_id, entry.id, created)))

            try:
                # Geçersiz istek hiçbir sağlayıcıya gitmesin.
                self.validate_client_request(request)
                events = self._events(request, admission)
                async for event in events:
                    if is_disconnected is not None and await is_disconnected():
                        logger.info(
                            "client_disconnected",
                            completion_id=completion_id,
                            model=entry.id,
                            content_chars=sum(len(part) for part in completion_text),
                            duration_ms=round((time.monotonic() - started) * 1000, 2),
                        )
                        return

                    if event.type is EventType.START and isinstance(event.data, dict):
                        actual_model = str(event.data.get("model") or actual_model)
                    if event.type is EventType.ERROR:
                        raise UpstreamError(f"Upstream error: {event.text}")

                    if event.type is EventType.TEXT and event.text:
                        if first_token_at is None:
                            first_token_at = time.monotonic()
                            metrics.observe(
                                "apiwrapper_time_to_first_token_seconds",
                                first_token_at - started,
                            )
                        emitted = joiner.feed(stopper.process(event.text))
                        if emitted:
                            completion_text.append(emitted)
                            yield sse_event(
                                _dump(
                                    make_content_chunk(
                                        completion_id, actual_model, created, emitted
                                    )
                                )
                            )
                        if stopper.triggered:
                            finish_reason = "stop"
                            break
                    elif event.type in (EventType.FINISH, EventType.STEP_FINISH):
                        if event.finish_reason:
                            finish_reason = event.finish_reason
                        if event.usage:
                            reported_usage.update(event.usage)

                tail = joiner.feed(stopper.flush()) + joiner.flush()
                if tail:
                    completion_text.append(tail)
                    yield sse_event(
                        _dump(make_content_chunk(completion_id, actual_model, created, tail))
                    )

            except Exception as exc:
                api_error = self._translate(exc)
                logger.warning(
                    "stream_failed",
                    completion_id=completion_id,
                    model=entry.id,
                    error=api_error.message,
                    error_code=api_error.code,
                    error_type=api_error.err_type,
                    status=api_error.status_code,
                    content_chars=sum(len(part) for part in completion_text),
                    content_chunks=len(completion_text),
                    first_token_ms=(
                        round((first_token_at - started) * 1000, 2)
                        if first_token_at is not None
                        else None
                    ),
                    duration_ms=round((time.monotonic() - started) * 1000, 2),
                )
                yield sse_event(api_error.to_payload())
                stream_failed = True

            if not stream_failed:
                yield sse_event(
                    _dump(
                        make_finish_chunk(completion_id, actual_model, created, finish_reason)
                    )
                )

            if not stream_failed and request.wants_usage():
                content = "".join(completion_text)
                usage = build_usage(
                    count_tokens(self._prompt_preview(request)),
                    count_tokens(content),
                    reported_usage or None,
                )
                metrics.inc("apiwrapper_tokens_total", usage.total_tokens, {"model": entry.id})
                usage_total_tokens = usage.total_tokens
                yield sse_event(
                    _dump(make_usage_chunk(completion_id, actual_model, created, usage))
                )

            if not stream_failed:
                logger.info(
                    "stream_completed",
                    completion_id=completion_id,
                    model=entry.id,
                    stream=True,
                    finish_reason=finish_reason,
                    content_chars=sum(len(part) for part in completion_text),
                    content_chunks=len(completion_text),
                    first_token_ms=(
                        round((first_token_at - started) * 1000, 2)
                        if first_token_at is not None
                        else None
                    ),
                    usage_total_tokens=usage_total_tokens,
                    usage_included=request.wants_usage(),
                    duration_ms=round((time.monotonic() - started) * 1000, 2),
                )

        except GeneratorExit:
            # İstemci koptu ya da sunucu iptal etti. `finally` içinde yield
            # etmek jeneratörü bozar: kapanış sırasında Python
            # "async generator ignored GeneratorExit" fırlatır ve bağlantı
            # askıda kalır. Bu yüzden burada yalnızca yukarı fırlatıyoruz;
            # `[DONE]` iptal edilmiş bir bağlantıya zaten yazılamaz.
            raise
        finally:
            if events is not None:
                with contextlib.suppress(Exception):
                    await events.aclose()  # type: ignore[attr-defined]
            metrics.inc("apiwrapper_active_streams", -1.0)
            metrics.observe(
                "apiwrapper_request_duration_seconds",
                time.monotonic() - started,
                {"endpoint": "completions"},
            )

        # `[DONE]` başarı ve hata yollarında, `finally` dışında gönderilir;
        # istemciler bunun varlığına güvenir.
        yield sse_done()

    # --------------------------------------------------------- non-stream
    async def create_completion(
        self,
        request: ChatCompletionRequest,
        admission: Admission | None = None,
    ) -> ChatCompletionResponse:
        """Tam yanıtı biriktirip tek seferde döndürür."""
        admission = admission if admission is not None else Admission()
        self.validate_client_request(request)
        started = time.monotonic()
        completion_id = new_completion_id()
        entry = self.registry.resolve(request.model)
        stopper = StopSequenceTracker(request.stop_sequences())

        parts: list[str] = []
        actual_model = entry.id
        finish_reason = "stop"
        reported_usage: dict[str, int] = {}
        first_token_at: float | None = None

        metrics.inc(
            "apiwrapper_requests_total",
            labels={"endpoint": "completions", "stream": "false"},
        )
        try:
            async for event in self._events(request, admission):
                if event.type is EventType.START and isinstance(event.data, dict):
                    actual_model = str(event.data.get("model") or actual_model)
                if event.type is EventType.ERROR:
                    raise UpstreamError(f"Upstream error: {event.text}")
                if event.type is EventType.TEXT and event.text:
                    if first_token_at is None:
                        first_token_at = time.monotonic()
                        metrics.observe(
                            "apiwrapper_time_to_first_token_seconds",
                            first_token_at - started,
                        )
                    emitted = stopper.process(event.text)
                    if emitted:
                        parts.append(emitted)
                    if stopper.triggered:
                        finish_reason = "stop"
                        break
                elif event.type in (EventType.FINISH, EventType.STEP_FINISH):
                    if event.finish_reason:
                        finish_reason = event.finish_reason
                    if event.usage:
                        reported_usage.update(event.usage)
        finally:
            admission.duration = max(0.0, time.monotonic() - started)

        tail = stopper.flush()
        if tail:
            parts.append(tail)
        # İki parçaya bölünmüş emoji (tek başına vekil) UTF-8'e çevrilemez ve
        # yanıtı HTTP 500'e düşürürdü; yarımlar burada birleştirilir.
        content = repair_surrogates("".join(parts))

        prompt_tokens = count_tokens(self._prompt_preview(request))
        completion_tokens = count_tokens(content)
        usage = build_usage(prompt_tokens, completion_tokens, reported_usage or None)

        metrics.observe(
            "apiwrapper_request_duration_seconds",
            time.monotonic() - started,
            {"endpoint": "completions"},
        )
        metrics.inc("apiwrapper_tokens_total", usage.total_tokens, {"model": entry.id})

        response = make_completion(
            completion_id=completion_id,
            model=actual_model,
            content=content,
            usage=usage,
            finish_reason=finish_reason,
            created=now_ts(),
            system_fingerprint=self.system_fingerprint,
        )
        logger.info(
            "completion_completed",
            completion_id=completion_id,
            model=entry.id,
            stream=False,
            finish_reason=finish_reason,
            content_chars=len(content),
            usage_total_tokens=usage.total_tokens,
            duration_ms=round((time.monotonic() - started) * 1000, 2),
        )
        return response

    # ------------------------------------------------------------ private
    def _prompt_preview(self, request: ChatCompletionRequest) -> str:
        """Token sayımı için **gerçek** prompt metnini üretir.

        Ham `messages` metnini toplamak prompt token'ını sistematik olarak düşük
        gösteriyordu: rol etiketleri, `System:` bloğu, araç tanımları, ipuçları
        ve `Assistant:` işareti sayılmıyordu. Burada aynı `build_prompt` çağrısı
        kullanılır; saf string işlemi olduğu için maliyeti yoktur.
        """
        try:
            return build_prompt(
                request.messages,
                tools=request.tools,
                include_hints=self.settings.unsupported_params == "hint",
                temperature=request.temperature,
                top_p=request.top_p,
                max_tokens=request.max_tokens or request.max_completion_tokens,
                response_format=request.response_format,
            )
        except Exception:  # pragma: no cover - sayım asla isteği bozmamalı
            return "\n".join(m.text_content() for m in request.messages)
