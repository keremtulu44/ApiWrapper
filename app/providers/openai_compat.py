"""OpenAI-uyumlu konuşan tüm filo sağlayıcıları için ortak adaptör."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.core.metrics import metrics
from app.providers.base import BaseProvider, ProviderError
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType, StreamEvent

#: Groq'ta Qwen'e özgü istek ayarları (kaynak: `docs/MODELS.md` §2). Düşünme de
#: çıktı tavanından yer; bu yüzden çaba düşük tutulur ve `<think>` metni yanıta
#: hiç yazdırılmaz.
GROQ_QWEN_MODEL = "qwen/qwen3.8-27b"
GROQ_QWEN_EXTRA: dict[str, Any] = {"reasoning_effort": "low", "reasoning_format": "hidden"}

#: Z.ai/BigModel raporlarında **istemci kimliği olmayan** istekler de 1305
#: ("temporarily overloaded") alıyor; `python-httpx/…` varsayılanı yerine düz ve
#: dürüst bir UA gönderiyoruz.  Kaynak: https://docs.bigmodel.cn/cn/faq/api-code
USER_AGENT = "ApiWrapperFleet/1.0 (+https://github.com/keremtulu44/ApiWrapper)"


class OpenAICompatProvider(BaseProvider):
    """OpenAI Chat Completions SSE protokolünü konuşan sağlayıcı."""

    _OPTIONAL_FIELDS = ("temperature", "top_p", "stop", "response_format", "tools", "tool_choice")

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 300.0,
        max_output_tokens: int = 8192,
        client: httpx.AsyncClient | None = None,
        allow_anonymous: bool = False,
    ) -> None:
        self.name = name.strip().lower()
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.model = model.strip()
        #: Kartsız çalışan uçlar (Kilo, Pollinations Classic) için: anahtar
        #: olmadan da "yapılandırılmış" sayılır ve `Authorization` gönderilmez.
        self.allow_anonymous = bool(allow_anonymous)
        #: Ortak havuz verilirse kapanış onun sorumluluğundadır (`FleetRouter`).
        self._owns_client = client is None
        self._timeout = httpx.Timeout(timeout)
        self._max_output_tokens = max(1, int(max_output_tokens))
        self._client = client

    def _scrub(self, text: str) -> str:
        """Sağlayıcı metninden kendi API anahtarımızı çıkarır.

        Bazı sağlayıcılar 401/403 gövdesinde isteğin `Authorization` başlığını
        yankılar. Bu metin `ProviderError` içinden geçip **API yanıtına ve
        loglara** gider; bu yüzden hata metni oluşturulmadan önce temizlenir.
        Ağ katmanı hataları (httpx) anahtarı içermez — başlık loglanmaz.
        """
        if self.api_key and self.api_key in text:
            return text.replace(self.api_key, "[redacted]")
        return text

    def attach_client(self, client: httpx.AsyncClient) -> None:
        """Ortak bağlantı havuzunu bağlar; sahiplik router'a geçer.

        `build_fleet_router` havuzu ancak en az bir yuva yapılandırıldığında
        kurar, bu yüzden havuz sağlayıcıdan sonra bağlanır.
        """
        if self._client is client:
            return
        self._client = client
        self._owns_client = False

    @property
    def output_cap(self) -> int:
        """Bu yuvaya yazılabilecek en yüksek `max_tokens` (sağlayıcı tavanı dahil)."""
        return self._max_output_tokens

    @property
    def configured(self) -> bool:
        if not (self.base_url and self.model):
            return False
        return bool(self.api_key) or self.allow_anonymous

    def _has_optional_params(self, request: ChatCompletionRequest) -> bool:
        return any(getattr(request, field, None) is not None for field in self._OPTIONAL_FIELDS)

    def _payload(
        self, request: ChatCompletionRequest, *, minimal: bool = False, model: str | None = None
    ) -> dict[str, Any]:
        dumped = request.model_dump(exclude_none=True)
        messages = dumped.get("messages") or []
        system_parts: list[str] = []
        chat_messages: list[dict[str, Any]] = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            item = dict(msg)
            content = item.get("content")
            if isinstance(content, list):
                has_non_text = any(
                    isinstance(p, dict) and p.get("type") != "text" for p in content
                )
                if not has_non_text:
                    text_bits = [
                        str(p.get("text", ""))
                        for p in content
                        if isinstance(p, dict) and p.get("type") == "text"
                    ]
                    content = "\n".join(bit for bit in text_bits if bit)
                    item["content"] = content
            role = item.get("role")
            if role in {"system", "developer"}:
                if isinstance(content, str) and content.strip():
                    system_parts.append(content.strip())
                continue
            chat_messages.append(item)

        clean_messages: list[dict[str, Any]] = []
        if system_parts:
            clean_messages.append(
                {"role": "system", "content": "\n\n".join(system_parts)}
            )
        clean_messages.extend(chat_messages)

        requested_tokens = dumped.get("max_completion_tokens") or dumped.get("max_tokens")
        target_model = model or self.model
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": clean_messages,
            "max_tokens": min(
                int(requested_tokens or self._max_output_tokens),
                self._max_output_tokens,
            ),
            "stream": True,
        }
        if self.name.startswith("groq") and target_model == GROQ_QWEN_MODEL:
            payload.update(GROQ_QWEN_EXTRA)
        for field in self._OPTIONAL_FIELDS:
            # Yapılandırılmış çıktı veya tool niyeti sessizce kaldırılamaz.
            if (not minimal or field in {"response_format", "tools", "tool_choice"}) and (
                field in dumped and dumped[field] is not None
            ):
                payload[field] = dumped[field]
        return payload

    @staticmethod
    def _events_from_json_object(chunk: dict[str, Any]) -> list[StreamEvent]:
        events: list[StreamEvent] = []
        usage = chunk.get("usage")
        choices = chunk.get("choices") or []
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                message = choice.get("message") or {}
                content = None
                if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                    content = delta.get("content")
                elif isinstance(message, dict) and isinstance(message.get("content"), str):
                    content = message.get("content")
                if isinstance(content, str) and content:
                    events.append(StreamEvent(EventType.TEXT, text=content))
                finish = choice.get("finish_reason")
                if finish:
                    events.append(
                        StreamEvent(
                            EventType.FINISH,
                            finish_reason=str(finish),
                            usage=usage if isinstance(usage, dict) else {},
                        )
                    )
        if isinstance(usage, dict) and not choices:
            events.append(StreamEvent(EventType.FINISH, usage=usage))
        return events

    @staticmethod
    def _error_code(payload: object) -> str | None:
        """Hata gövdesindeki **iş kodunu** yakala (Z.ai `1305`, Anthropic `overloaded_error`).

        Sağlayıcıların çoğu HTTP durumunu tek başına gönderiyor; "kota bitti" ile
        "uç şu an meşgul" ayrımı yalnız gövdedeki kodda duruyor. Bu olmadan router
        geçici bir yoğunluğu kalıcı kota gibi cezalandırıyor.
        """
        if not isinstance(payload, dict):
            return None
        error = payload.get("error")
        holder = error if isinstance(error, dict) else payload
        for key in ("code", "type", "err_code"):
            value = holder.get(key)
            if value is None or isinstance(value, (dict, list)):
                continue
            text = str(value).strip()
            if text:
                return text[:40]
        return None

    @classmethod
    def _error_code_from_body(cls, body: str) -> str | None:
        try:
            parsed = json.loads(body)
        except (json.JSONDecodeError, TypeError):
            return None
        return cls._error_code(parsed)

    async def _stream_once(
        self, request: ChatCompletionRequest, *, minimal: bool = False, model: str | None = None
    ) -> AsyncIterator[StreamEvent]:
        url = f"{self.base_url}/chat/completions"
        headers = {"accept": "text/event-stream", "user-agent": USER_AGENT}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        metrics.inc("apiwrapper_upstream_requests_total", labels={"provider": self.name})
        if self._client is None:
            # Havuz verilmediyse (testler, tek seferlik araçlar) kendi istemcisini
            # kur: zaman aşımı havuzda değil **istekte** verilir, böylece yuvalar
            # farklı `timeout` ile aynı havuzu paylaşabilir.
            self._client = httpx.AsyncClient(timeout=self._timeout)
        try:
            async with self._client.stream(
                "POST", url, headers=headers, timeout=self._timeout,
                json=self._payload(request, minimal=minimal, model=model),
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", errors="replace")[:500]
                    body = self._scrub(body)
                    # Çok sağlayıcılı filoda tek bir yuvanın 400/404/422/429/5xx
                    # dönmesi diğer sağlıklı yuvalara failover'ı durdurmamalıdır;
                    # istek gövdesi zaten `validate_request` ile doğrulanmıştır.
                    metrics.inc(
                        "apiwrapper_upstream_errors_total",
                        labels={"provider": self.name, "status": str(response.status_code)},
                    )
                    raise ProviderError(
                        self.name,
                        f"Provider returned HTTP {response.status_code}: {body}",
                        status_code=response.status_code,
                        retryable=True,
                        retry_after=response.headers.get("retry-after"),
                        upstream_code=self._error_code_from_body(body),
                    )

                content_type = (response.headers.get("content-type") or "").lower()
                if "application/json" in content_type:
                    raw_body = (await response.aread()).decode("utf-8", errors="replace").strip()
                    if raw_body:
                        try:
                            parsed = json.loads(raw_body)
                        except json.JSONDecodeError as exc:
                            raise ProviderError(
                                self.name, "Provider returned malformed JSON body."
                            ) from exc
                        if isinstance(parsed, dict):
                            err_obj = parsed.get("error")
                            if isinstance(err_obj, dict):
                                err_msg = self._scrub(str(err_obj.get("message") or err_obj))[:300]
                                raise ProviderError(
                                    self.name,
                                    f"Provider JSON error: {err_msg}",
                                    status_code=502,
                                    retryable=True,
                                    upstream_code=self._error_code(err_obj),
                                )
                            for event in self._events_from_json_object(parsed):
                                yield event
                    return

                json_lines: list[str] = []
                saw_sse_prefix = False
                async for line in response.aiter_lines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith(":"):
                        continue
                    if not stripped.startswith("data:"):
                        if not saw_sse_prefix:
                            json_lines.append(stripped)
                        continue
                    saw_sse_prefix = True
                    raw = stripped[5:].strip()
                    if raw == "[DONE]":
                        return
                    try:
                        chunk = json.loads(raw)
                    except json.JSONDecodeError as exc:
                        raise ProviderError(
                            self.name, "Provider returned malformed SSE JSON."
                        ) from exc
                    if not isinstance(chunk, dict):
                        continue
                    err_obj = chunk.get("error")
                    if isinstance(err_obj, dict):
                        err_msg = str(err_obj.get("message") or err_obj)[:300]
                        raise ProviderError(
                            self.name,
                            f"Provider stream error: {err_msg}",
                            status_code=502,
                            retryable=True,
                            upstream_code=self._error_code(err_obj),
                        )
                    for event in self._events_from_json_object(chunk):
                        yield event

                if not saw_sse_prefix and json_lines:
                    try:
                        parsed = json.loads("".join(json_lines))
                    except json.JSONDecodeError:
                        return
                    if isinstance(parsed, dict):
                        for event in self._events_from_json_object(parsed):
                            yield event
        except ProviderError:
            raise
        except httpx.TransportError as exc:
            metrics.inc(
                "apiwrapper_upstream_errors_total",
                labels={"provider": self.name, "status": "network"},
            )
            raise ProviderError(
                self.name, f"Provider network failure: {type(exc).__name__}"
            ) from exc

    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
        async for event in self.stream_model(request, self.model):
            yield event

    async def stream_model(
        self, request: ChatCompletionRequest, model: str
    ) -> AsyncIterator[StreamEvent]:
        if not self.configured:
            raise ProviderError(self.name, "Provider is not configured.")

        try:
            async for event in self._stream_once(request, minimal=False, model=model):
                yield event
            return
        except ProviderError as exc:
            # Sağlayıcı opsiyonel parametreleri (temperature, response_format, tools vb.)
            # 400/422 ile reddederse, aynı yuvada yalın gövdeyle bir kez daha dene.
            if exc.status_code in {400, 422} and self._has_optional_params(request):
                async for event in self._stream_once(request, minimal=True, model=model):
                    yield event
                return
            raise

    async def shutdown(self) -> None:
        """Yalnız **kendi** istemcisini kapatır; ortak havuzun sahibi router'dır.

        `shutdown()` birden çok kez çağrılsa da güvenlidir (idempotent).
        """
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
            self._owns_client = False
