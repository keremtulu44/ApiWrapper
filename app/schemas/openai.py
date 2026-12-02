"""OpenAI Chat Completions API şemaları (Pydantic v2)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.logging import get_logger

Role = Literal["system", "developer", "user", "assistant", "tool", "function"]


class ContentPartText(BaseModel):
    model_config = ConfigDict(extra="allow")
    type: Literal["text"] = "text"
    text: str = ""


class ImageURL(BaseModel):
    model_config = ConfigDict(extra="allow")
    url: str = ""
    detail: str | None = None


class ContentPartImage(BaseModel):
    model_config = ConfigDict(extra="allow")
    type: Literal["image_url"] = "image_url"
    image_url: ImageURL = Field(default_factory=ImageURL)


class FunctionCall(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str = ""
    arguments: str = ""


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str = ""
    type: str = "function"
    function: FunctionCall = Field(default_factory=FunctionCall)


class ChatMessage(BaseModel):
    """Gelen sohbet mesajı; içerik string veya parça listesi olabilir."""

    model_config = ConfigDict(extra="allow")

    role: Role
    content: str | list[dict[str, Any]] | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[ToolCall] | None = None

    def text_content(self) -> str:
        """İçeriği düz metne indirger (görseller yer tutucu ile temsil edilir)."""
        if self.content is None:
            return ""
        if isinstance(self.content, str):
            return self.content
        chunks: list[str] = []
        for part in self.content:
            if not isinstance(part, dict):
                chunks.append(str(part))
                continue
            ptype = part.get("type")
            if ptype == "text":
                chunks.append(str(part.get("text", "")))
            elif ptype == "image_url":
                url = part.get("image_url") or {}
                href = str(url.get("url", "")) if isinstance(url, dict) else str(url)
                label = "inline image" if href.startswith("data:") else href
                chunks.append(f"[image: {label}]")
            elif ptype == "input_audio":
                chunks.append("[audio attachment]")
            elif "text" in part:
                chunks.append(str(part["text"]))
        return "\n".join(c for c in chunks if c)

    def attachments(self) -> list[dict[str, Any]]:
        """OpenAI içerik parçalarından upstream ek listesi üretir."""
        out: list[dict[str, Any]] = []
        if not isinstance(self.content, list):
            return out
        for part in self.content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            url_field = part.get("image_url") or {}
            href = url_field.get("url", "") if isinstance(url_field, dict) else str(url_field)
            if not href:
                continue
            content_type = "image/png"
            if href.startswith("data:"):
                content_type = href[5:].split(";", 1)[0] or content_type
            out.append(
                {
                    "name": f"attachment-{len(out) + 1}",
                    "contentType": content_type,
                    "url": href,
                }
            )
        return out


class StreamOptions(BaseModel):
    model_config = ConfigDict(extra="allow")
    include_usage: bool = False


#: İstemci girdisi hoşgörülü kırpılırken yazılacak log. Şema modülü yapılandırma
#: okumaz; loglayıcı burada güvenle üretilir (bkz. `app/core/logging.py`).
_schema_logger = get_logger(__name__)

#: Parametre → (alt sınır, üst sınır, hedef tür). Sınırlar OpenAI'nin kendi
#: aralıklarıdır; amaç isteği reddetmek değil, çalışabilir bir değere indirmektir.
_PARAM_BOUNDS: dict[str, tuple[float, float, Any]] = {
    "temperature": (0.0, 2.0, float),
    "top_p": (0.0, 1.0, float),
    "presence_penalty": (-2.0, 2.0, float),
    "frequency_penalty": (-2.0, 2.0, float),
    "n": (1, 1, int),  # bu kapı tek seçim üretir; n>1 sessizce 1'e iner
    "max_tokens": (1, 10_000_000, int),
    "max_completion_tokens": (1, 10_000_000, int),
}

#: OpenAI ile aynı üst sınır; fazlası kırpılır (reddedilmez).
_MAX_STOP_SEQUENCES = 8


def _log_coerced(field: str, original: Any, coerced: Any) -> None:
    """İstemcinin bozuk parametresinin nasıl düzeltildiğini görünür kılar.

    Sessiz kırpma operatör için tanı koyulmaz olurdu: istemci `temperature=9`
    gönderip `0.9`- benzeri bir davranış gördüğünde nedenini bu log söyler.
    Değerler kırpılarak yazılır (uzun/düşmanca girdi logu şişirmesin).
    """
    _schema_logger.info(
        "request_params_coerced",
        param=field,
        original=str(original)[:80],
        coerced=str(coerced)[:80],
    )


class ChatCompletionRequest(BaseModel):
    """`POST /v1/chat/completions` gövdesi.

    **Hoşgörü ilkesi:** bu kapının işi dışarıdan gelen isteği *cevaplamaktır*.
    İstemcinin örnekleme parametrelerinde yaptığı küçük hatalar (sınır dışı
    `temperature`, dize olarak gönderilmiş `response_format`, 9 `stop` dizisi,
    `n=3`) isteği 422/400 ile düşürmez; değer kabul edilebilir aralığa
    **kırpılır** ve `request_params_coerced` olarak loglanır. Böyle bir istemci
    kendi kodunu düzeltene kadar çalışmaya devam eder. Şema ihlalleri (eksik
    `messages`, `model` alanının hiç olmaması) reddedilmeye devam eder: onlar
    gövdenin OpenAI biçiminde olmadığını gösterir.

    Kırpma sınırları OpenAI'nin kendi aralıklarıdır; ücretsiz filo
    sağlayıcılarının çoğu bu aralığı zaten kabul eder.
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    model: str
    messages: list[ChatMessage]
    stream: bool = False
    stream_options: StreamOptions | None = None
    temperature: float | None = None
    top_p: float | None = None
    n: int | None = None
    max_tokens: int | None = None
    max_completion_tokens: int | None = None
    stop: str | list[str] | None = None
    presence_penalty: float | None = None
    frequency_penalty: float | None = None
    seed: int | None = None
    user: str | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None
    #: Uzantı: aynı upstream sohbetini yeniden kullanmak için.
    conversation_id: str | None = None

    # ---------------------------------------------------- hoşgörülü kırpma
    @field_validator("temperature", "top_p", "presence_penalty", "frequency_penalty", "n",
                     "max_tokens", "max_completion_tokens", "seed", mode="before")
    @classmethod
    def _coerce_numbers(cls, v: Any, info: Any) -> Any:
        """Sayısal parametreleri çözümler; çözülemeyeni **düşürür** (422 üretmez).

        `"0.7"` gibi dize gelmişse sayıya çevrilir; `"high"` gibi hiç sayı
        olmayan bir değer 422 ile isteği düşürmek yerine yok sayılır — istemci
        cevabını alır, yalnız o parametresi uygulanmaz.
        """
        if v is None or isinstance(v, bool):
            return None if isinstance(v, bool) else v
        if isinstance(v, (int, float)):
            return v
        if isinstance(v, str):
            text = v.strip()
            if not text:
                return None
            try:
                return float(text) if ("." in text or "e" in text.lower()) else int(text)
            except ValueError:
                _log_coerced(info.field_name, v, None)
                return None
        _log_coerced(info.field_name, v, None)
        return None

    @field_validator("temperature", "top_p", "presence_penalty", "frequency_penalty", "n",
                     "max_tokens", "max_completion_tokens", mode="after")
    @classmethod
    def _clamp_ranges(cls, v: Any, info: Any) -> Any:
        """Sınır dışı değerleri kabul edilebilir aralığa kırpır."""
        if v is None:
            return None
        bounds = _PARAM_BOUNDS.get(info.field_name)
        if bounds is None:
            return v
        low, high, cast = bounds
        clamped = cast(min(max(v, low), high))
        if clamped != v:
            _log_coerced(info.field_name, v, clamped)
        return clamped

    @field_validator("stop", mode="before")
    @classmethod
    def _coerce_stop(cls, v: Any, info: Any) -> Any:
        """`stop` listesini 8 dizeye indirir; boş/bozuk girdiyi düşürür.

        Eski davranış 9. dizide `422` üretiyordu: istemcinin tek bir fazla
        `stop` değeri bütün isteği düşürüyordu. Fazlası kırpılır ve loglanır.
        """
        if v is None:
            return None
        if isinstance(v, str):
            return v or None
        if isinstance(v, (list, tuple)):
            items = [str(item) for item in v if str(item)]
            if len(items) > _MAX_STOP_SEQUENCES:
                _log_coerced(info.field_name, f"{len(items)} dizi", items[:_MAX_STOP_SEQUENCES])
                items = items[:_MAX_STOP_SEQUENCES]
            return items or None
        return str(v)

    @field_validator("response_format", mode="before")
    @classmethod
    def _coerce_response_format(cls, v: Any, info: Any) -> Any:
        """Dize olarak gelen `response_format`'ı OpenAI nesnesine çevirir.

        Çok yaygın bir istemci hatası: `response_format: "json"` (dize). OpenAI
        şeması `{"type": "json_object"}` bekler ve eski davranış bunu 422 ile
        reddediyordu. Biçim tanınabiliyorsa nesneye çevrilir, tanınmıyorsa
        **düşürülür** — istek her iki durumda da cevaplanır.
        """
        if v is None or isinstance(v, dict):
            return v
        if isinstance(v, str):
            text = v.strip().lower()
            if not text:
                return None
            mapping = {
                "json": "json_object",
                "json_object": "json_object",
                "jsonobject": "json_object",
                "json_schema": "json_schema",
                "text": "text",
                "none": "text",
                "null": "text",
            }
            if text in mapping:
                coerced = {"type": mapping[text]}
                _log_coerced(info.field_name, v, coerced)
                return coerced
            _log_coerced(info.field_name, v, None)
            return None
        _log_coerced(info.field_name, v, None)
        return None

    @field_validator("stream", mode="before")
    @classmethod
    def _coerce_stream(cls, v: Any) -> Any:
        """`stream: "yes"` / `1` gibi değerleri bool'a çevirir."""
        if isinstance(v, bool) or v is None:
            return v
        if isinstance(v, (int, float)):
            return bool(v)
        if isinstance(v, str):
            return v.strip().lower() in {"1", "true", "yes", "y", "on", "stream"}
        return bool(v)

    def stop_sequences(self) -> list[str]:
        if self.stop is None:
            return []
        if isinstance(self.stop, str):
            return [self.stop] if self.stop else []
        return [s for s in self.stop if s]

    def wants_usage(self) -> bool:
        return bool(self.stream_options and self.stream_options.include_usage)


class Usage(BaseModel):
    model_config = ConfigDict(extra="allow")
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ResponseMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: Literal["assistant"] = "assistant"
    content: str | None = None
    tool_calls: list[ToolCall] | None = None
    refusal: str | None = None


class Choice(BaseModel):
    model_config = ConfigDict(extra="allow")
    index: int = 0
    message: ResponseMessage
    finish_reason: str | None = "stop"
    logprobs: None = None


class ChatCompletionResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[Choice]
    usage: Usage = Field(default_factory=Usage)
    system_fingerprint: str | None = None


class DeltaMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: Literal["assistant"] | None = None
    content: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class ChunkChoice(BaseModel):
    model_config = ConfigDict(extra="allow")
    index: int = 0
    delta: DeltaMessage = Field(default_factory=DeltaMessage)
    finish_reason: str | None = None
    logprobs: None = None


class ChatCompletionChunk(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    object: Literal["chat.completion.chunk"] = "chat.completion.chunk"
    created: int
    model: str
    choices: list[ChunkChoice] = Field(default_factory=list)
    usage: Usage | None = None
    system_fingerprint: str | None = None


class ModelCard(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    object: Literal["model"] = "model"
    created: int
    owned_by: str = "apiwrapper"


class ModelList(BaseModel):
    object: Literal["list"] = "list"
    data: list[ModelCard] = Field(default_factory=list)
