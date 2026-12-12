"""`POST /v1/ask` — otomatik sistemler için "bekle / bitti / problem" ucu.

`/v1/chat/completions` bir insanın ya da OpenAI SDK'sının kullanımına göredir:
cevap gelene dek sessizdir ve arızayı ayrıntılı bir hata koduyla bildirir. Bir
alarm sistemi için ikisi de yanlıştır: sessizlik "çalışıyor mu, asıldı mı"
sorusunu cevapsız bırakır, ayrıntılı hata kodu ise karşı tarafa yorumlayamayacağı
bir yük bindirir. Bu uç sözleşmeyi üç duruma indirir:

``{"status":"wait"}``
    İstek alındı, cevap henüz hazır değil. İlki kabulden
    `ASK_FIRST_WAIT_SECONDS` (30 sn) sonra, sonrakiler
    `ASK_WAIT_INTERVAL_SECONDS` (15 sn) arayla gönderilir.
``{"status":"done","text":"..."}``
    Cevabın **tamamı**, tek parça. Son satırdır.
``{"status":"problem"}``
    Cevap alınamadı; karşı sistem yedeğine geçmelidir. Son satırdır. **Neden
    söylenmez** — ayrıntı Telegram'dan operatöre gider.

Satırlar `text/event-stream` biçiminde (`data: {...}`) aynı bağlantı üzerinden
akar; her satır yalnız ASCII karakter içerir (bkz. `ask_line`). Sözleşmenin
dördüncü kuralı istemcidedir: 45 sn boyunca hiçbir şey gelmezse ya da bağlantı
son satır olmadan kapanırsa bu da "problem" sayılır (wrapper çökse bile yedeğe
geçilir).

Süreler:

* İstek **istek başına** `ASK_REQUEST_TIMEOUT_SECONDS` (180 sn) işlem süresi
  içinde cevaplanır; dolarsa "problem".
* Filo birden çok sağlayıcıyı dener; sağlayıcılar arası devir karşı sisteme
  yansımaz. "problem" yalnız filonun tamamı cevap veremediğinde söylenir.

Çağıranın kendi hatası (yanlış anahtar, boş `prompt`, bilinmeyen model) akış
başlamadan düz HTTP 4xx olarak döner; istemci için bu da "problem"dir. Arıza
sayılmaz ama operatöre seyreltilerek bildirilir (`report_rejected`): düzeltilmeyen
bir kurulum hatası her soruyu sessizce yedeğe gönderirdi.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict

from app.api.deps import get_completion_service
from app.api.disconnect import wait_for_disconnect
from app.api.streaming import GuardedStreamingResponse
from app.core.config import Settings
from app.core.errors import APIWrapperError, InvalidRequestError
from app.core.logging import get_logger
from app.core.metrics import metrics
from app.core.security import verify_api_key
from app.schemas.openai import ChatCompletionRequest, ChatMessage
from app.services.alerting import (
    AskResult,
    TelegramAlerter,
    error_excerpt,
    format_event,
    format_rejected,
    human_duration,
)
from app.services.completion_service import Admission, CompletionService
from app.utils.ids import new_request_id
from app.utils.sse import SSE_HEADERS, sse_comment
from app.utils.tasks import TaskRegistry

logger = get_logger(__name__)


def ask_line(payload: dict[str, Any]) -> str:
    """Sözleşmenin tek bir satırı: ``data: {...}`` + boş satır, yalnız ASCII.

    ASCII dışı her karakter JSON kaçışıyla (``\\uXXXX``) yazılır; istemcinin JSON
    çözücüsü metni birebir geri verir. İki nedeni var:

    * Cevapta U+2028 / U+2029 / U+0085 geçerse `str.splitlines()` ile satır okuyan
      istemciler (httpx `iter_lines`, requests `decode_unicode=True`) ``data:``
      satırını ortasından böler ve JSON çözülemez. Ölçüldü; ASCII çıktıda bu
      karakterler yoktur, satır hiçbir okuyucuda bölünmez.
    * Karakter kodlaması yanlış tahmin edilse bile (ör. `text/*` için Latin-1
      varsayan istemciler) içerik bozulmaz.
    """
    return "data: " + json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n\n"

def report_rejected(request: Request, exc: APIWrapperError) -> None:
    """Çağıranın kendi hatasıyla reddedilen isteği operatöre bildirir (seyreltilmiş).

    Arıza kaydı açmaz, bekletme başlatmaz: upstream'de sorun yoktur. Aynı tür
    saatte en çok bir kez yazılır; aradakiler bir sonraki mesajda sayılır.
    """
    code = exc.code or f"http_{exc.status_code}"
    request_id = getattr(request.state, "request_id", None) or "-"
    logger.warning("ask_rejected", ask_id=request_id, code=code, status=exc.status_code)
    metrics.inc("apiwrapper_ask_total", labels={"status": "rejected", "code": code})
    alerter: TelegramAlerter | None = getattr(request.app.state, "alerter", None)
    tasks: TaskRegistry | None = getattr(request.app.state, "tasks", None)
    if alerter is None or tasks is None:
        return
    text = format_rejected(
        code, exc.status_code, error_excerpt(exc.message), (f"İstek {request_id}",)
    )
    tasks.spawn(alerter.notify_event(f"ask_rejected:{code}", text), name="ask-alert")


async def ask_api_key(request: Request) -> str:
    """API anahtarını doğrular; yanlış/eksik anahtarı operatöre de bildirir.

    `API_KEYS`'e ek olarak yalnız bu uçta geçerli `ASK_API_KEYS` kabul edilir:
    karşı sisteme verilen anahtar sohbet ve yönetim uçlarını çağıramaz.
    """
    settings: Settings = request.app.state.settings
    try:
        return verify_api_key(request, settings, extra_keys=settings.ask_api_keys)
    except APIWrapperError as exc:
        report_rejected(request, exc)
        raise


router = APIRouter(tags=["ask"], dependencies=[Depends(ask_api_key)])

#: Arıza kaydı açmayan, wrapper'ın kendi yük sınırından doğan hata kodları.
_OVERLOAD_CODES = frozenset({"client_closed_request"})


class AskRequest(BaseModel):
    """`POST /v1/ask` gövdesi: ya `prompt` (+ isteğe bağlı `system`) ya `messages`."""

    model_config = ConfigDict(extra="ignore")

    #: Sorulacak metin.
    prompt: str | None = None
    #: İsteğe bağlı sistem talimatı (yalnız `prompt` ile birlikte).
    system: str | None = None
    #: İsteğe bağlı model adı; verilmezse `ASK_DEFAULT_MODEL`, o da boşsa varsayılan.
    model: str | None = None
    #: İsteğe bağlı çıktı token sınırı (verilmezse `ASK_MAX_OUTPUT_TOKENS` veya filo zarfı).
    max_tokens: int | None = None
    #: `prompt` yerine OpenAI biçiminde mesaj listesi.
    messages: list[ChatMessage] | None = None


@dataclass(slots=True)
class AskOutcome:
    """İşin sonucu. Yalnız `status` ve (bitince) `text` istemciye gider."""

    status: str  # "done" | "problem"
    text: str = ""
    model: str = ""
    #: Problemin nedeni — yalnız log ve Telegram içindir, istemciye gönderilmez.
    code: str = ""


def build_chat_request(body: AskRequest, settings: Settings) -> ChatCompletionRequest:
    """`/v1/ask` gövdesini iç tamamlama isteğine çevirir (akışsız, tek parça cevap)."""
    prompt = (body.prompt or "").strip()
    if body.messages and prompt:
        raise InvalidRequestError(
            "Provide either 'prompt' or 'messages', not both.", param="prompt"
        )
    if body.messages:
        messages = list(body.messages)
    elif prompt:
        messages = [ChatMessage(role="user", content=prompt)]
    else:
        raise InvalidRequestError("'prompt' must be a non-empty string.", param="prompt")
    system = (body.system or "").strip()
    if system:
        messages.insert(0, ChatMessage(role="system", content=system))
    model = (body.model or settings.ask_default_model or "").strip()
    max_tokens = body.max_tokens
    if max_tokens is None and settings.ask_max_output_tokens > 0:
        max_tokens = settings.ask_max_output_tokens
    return ChatCompletionRequest(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        stream=False,
    )


class AskRunner:
    """Tek bir `/v1/ask` isteğinin yaşam döngüsü: iş, işaretler, bildirim."""

    def __init__(
        self,
        *,
        request: Request,
        request_id: str,
        chat_request: ChatCompletionRequest,
        service: CompletionService,
        settings: Settings,
        alerter: TelegramAlerter | None,
        tasks: TaskRegistry,
    ) -> None:
        self._request = request
        self.request_id = request_id
        self._chat_request = chat_request
        self._service = service
        self._settings = settings
        self._alerter = alerter
        self._tasks = tasks
        self._accepted = time.monotonic()
        # Sıfır/negatif ayar sonsuz döngü üretmesin diye alt sınır.
        self._first_wait = max(0.01, float(settings.ask_first_wait_seconds))
        self._interval = max(0.01, float(settings.ask_wait_interval_seconds))

    # ------------------------------------------------------------ akış
    async def events(self) -> AsyncIterator[str]:
        """SSE gövdesi: (varsa) `wait` satırları, ardından tek bir son satır."""
        # Açılış yorumu aradaki vekil sunucuların tamponunu boşaltır. Sözleşmenin
        # parçası değildir: istemci `data:` ile başlamayan satırları yok sayar.
        yield sse_comment("ok")

        work = self._tasks.spawn(self._work(), name=f"ask:{self.request_id}")
        watch = asyncio.ensure_future(wait_for_disconnect(self._request))
        next_wait = self._first_wait
        outcome: AskOutcome | None = None
        try:
            while True:
                if work.done():
                    outcome = work.result()
                    break
                if watch.done():
                    break  # istemci beklemekten vazgeçti
                remaining = self._accepted + next_wait - time.monotonic()
                if remaining <= 0:
                    yield ask_line({"status": "wait", "elapsed": self._elapsed(0)})
                    next_wait += self._interval
                    continue
                await asyncio.wait(
                    {work, watch}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
        finally:
            # Buraya iptalle de gelinir (istemci koptu). İptal edilmiş bir kapsamda
            # `await` güvenilir değildir; yalnız eşzamanlı işler yapılır.
            watch.cancel()
            if not work.done():
                work.cancel()
                logger.info(
                    "ask_abandoned",
                    ask_id=self.request_id,
                    elapsed_ms=round((time.monotonic() - self._accepted) * 1000, 2),
                )
                metrics.inc("apiwrapper_ask_total", labels={"status": "abandoned"})

        if outcome is None:
            return
        if outcome.status == "done":
            yield ask_line(
                {
                    "status": "done",
                    "text": outcome.text,
                    "model": outcome.model,
                    "elapsed": self._elapsed(1),
                    "id": self.request_id,
                }
            )
        else:
            yield ask_line({"status": "problem", "id": self.request_id})

    def _elapsed(self, digits: int) -> float | int:
        value = time.monotonic() - self._accepted
        return round(value, digits) if digits else round(value)

    # --------------------------------------------------------------- iş
    async def _work(self) -> AskOutcome:
        """İsteği işler. İptal dışında istisna fırlatmaz: her sonuç bir `AskOutcome`."""
        settings = self._settings
        service = self._service
        admission = Admission(label="ask")
        try:
            completion = await asyncio.wait_for(
                service.create_completion(self._chat_request, admission=admission),
                timeout=max(0.01, float(settings.ask_request_timeout_seconds)),
            )
        except TimeoutError:
            return self._incident(
                "upstream_timeout",
                504,
                admission,
                reason="timeout",
                upstream_line=(
                    "İstek "
                    f"{human_duration(settings.ask_request_timeout_seconds)} içinde "
                    "cevaplanamadı (istek başına süre sınırı)."
                ),
            )
        except APIWrapperError as exc:
            return self._failed(exc, admission)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("ask_internal_error", ask_id=self.request_id, error=str(exc))
            return self._local_problem("internal_error", 500, admission, reason="internal")

        choice = completion.choices[0] if completion.choices else None
        text = (choice.message.content or "") if choice is not None else ""
        if not text.strip():
            return self._incident(
                "empty_response", 200, admission, reason="empty", upstream_line=None
            )

        logger.info(
            "ask_done",
            ask_id=self.request_id,
            model=completion.model,
            content_chars=len(text),
            duration_ms=round(admission.duration * 1000, 2),
        )
        metrics.inc("apiwrapper_ask_total", labels={"status": "done"})
        self._notify_recovery()
        return AskOutcome("done", text=text, model=completion.model)

    # ---------------------------------------------------------- sonuçlar
    def _failed(self, exc: APIWrapperError, admission: Admission) -> AskOutcome:
        code = exc.code or f"http_{exc.status_code}"
        if exc.err_type == "invalid_request_error" or code in _OVERLOAD_CODES:
            # İsteğe özgü ya da wrapper'ın kendi yük sınırı: upstream arızası değil.
            reason = "overload" if code in _OVERLOAD_CODES else "rejected"
            return self._local_problem(code, exc.status_code, admission, reason=reason)
        return self._incident(
            code,
            exc.status_code,
            admission,
            reason="failed",
            upstream_line=self._upstream_line(exc),
        )

    @staticmethod
    def _upstream_line(exc: APIWrapperError) -> str | None:
        """Filonun bu istek sırasında verdiği son cevabın özeti (varsa)."""
        cause = exc.__cause__
        status = getattr(cause, "status_code", None)
        if status is not None:
            provider_name = getattr(cause, "provider", "")
            raw_detail = str(getattr(cause, "message", "") or str(cause) or "")
            excerpt = error_excerpt(raw_detail) if raw_detail else ""
            prefix = (
                f"Sağlayıcı cevabı ({provider_name}): HTTP {status}"
                if provider_name
                else f"Sağlayıcı cevabı: HTTP {status}"
            )
            return prefix + (f" · {excerpt}" if excerpt else "")
        if exc.message:
            return f"Filo özeti: {error_excerpt(exc.message)}"
        return None

    def _request_line(self, admission: Admission | None) -> str:
        if admission is None or admission.duration <= 0:
            return f"İstek {self.request_id}"
        return (
            f"İstek {self.request_id} · işlem {human_duration(admission.duration)}"
        )

    def _incident(
        self,
        code: str,
        status_code: int | None,
        admission: Admission,
        *,
        reason: str,
        upstream_line: str | None,
    ) -> AskOutcome:
        """Filo kaynaklı arıza: arıza kaydına işlenir (ilkinde mesaj, sonra sayım)."""
        details = [
            line
            for line in (upstream_line, self._request_line(admission))
            if line
        ]
        self._log_problem(code, status_code, reason, admission, upstream_line)
        self._notify(
            AskResult(
                ok=False,
                status_code=status_code,
                code=code,
                duration_ms=admission.duration * 1000,
                details=tuple(details),
            )
        )
        return AskOutcome("problem", code=code)

    def _local_problem(
        self, code: str, status_code: int | None, admission: Admission, *, reason: str
    ) -> AskOutcome:
        """Filo arızası olmayan sorun: arıza kaydı açılmaz, seyreltilmiş bildirim."""
        self._log_problem(code, status_code, reason, admission, None)
        if self._alerter is not None:
            text = format_event(code, status_code, (self._request_line(admission),))
            self._tasks.spawn(self._alerter.notify_event(code, text), name="ask-alert")
        return AskOutcome("problem", code=code)

    # --------------------------------------------------------- bildirim
    def _notify(self, result: AskResult) -> None:
        """Telegram bildirimini arka planda gönderir; cevabı geciktirmez."""
        if self._alerter is None:
            return
        self._tasks.spawn(self._alerter.notify(result), name="ask-alert")

    def _notify_recovery(self) -> None:
        alerter = self._alerter
        if alerter is None or alerter.policy.state.active_key is None:
            return  # açık arıza yok: ağ çağrısı da görev de gerekmez
        self._notify(AskResult(ok=True, status_code=200))

    def _log_problem(
        self,
        code: str,
        status_code: int | None,
        reason: str,
        admission: Admission | None,
        upstream_line: str | None,
    ) -> None:
        fields: dict[str, Any] = {
            "ask_id": self.request_id,
            "code": code,
            "status": status_code,
            "reason": reason,
            "elapsed_ms": round((time.monotonic() - self._accepted) * 1000, 2),
        }
        if admission is not None:
            fields["duration_ms"] = round(admission.duration * 1000, 2)
        if upstream_line:
            fields["upstream"] = upstream_line
        logger.warning("ask_problem", **fields)
        metrics.inc("apiwrapper_ask_total", labels={"status": "problem", "code": code})


@router.post(
    "/ask",
    response_model=None,
    summary="Ask and wait: 'wait' / 'done' / 'problem' status lines (for automated callers)",
)
async def ask(
    body: AskRequest,
    request: Request,
    service: CompletionService = Depends(get_completion_service),
) -> StreamingResponse:
    """Soruyu filoya iletir ve durumu satır satır bildirir (bkz. modül açıklaması)."""
    settings: Settings = request.app.state.settings
    # Çağıranın hatası akış başlamadan, düz HTTP hatası olarak döner. Upstream
    # arızası değildir (bekletme başlatmaz) ama operatöre bildirilir: karşı sistem
    # bunu da "problem" sayar ve düzeltilmezse her soru sessizce yedeğe gider.
    try:
        chat_request = build_chat_request(body, settings)
        service.validate_client_request(chat_request)
        ask_budget = getattr(request.app.state, "ask_budget", None)
        if ask_budget is not None:
            reached_80 = ask_budget.check_and_record(chat_request)
            if reached_80:
                alerter: TelegramAlerter | None = getattr(
                    request.app.state, "alerter", None
                )
                tasks: TaskRegistry | None = getattr(request.app.state, "tasks", None)
                if alerter is not None and tasks is not None:
                    tasks.spawn(
                        alerter.notify_event(
                            "ask_budget_80pct",
                            (
                                f"⚠️ Dış /v1/ask günlük kotası %80'e ulaştı: "
                                f"{ask_budget.used_today}/{ask_budget.daily_limit} mesaj "
                                f"({ask_budget.chars_today} karakter)."
                            ),
                        ),
                        name="ask-budget-alert",
                    )
    except APIWrapperError as exc:
        report_rejected(request, exc)
        raise

    runner = AskRunner(
        request=request,
        request_id=getattr(request.state, "request_id", None) or new_request_id(),
        chat_request=chat_request,
        service=service,
        settings=settings,
        alerter=getattr(request.app.state, "alerter", None),
        tasks=request.app.state.tasks,
    )
    # Korumalı yanıt: bağlantı yarıda biterse üretici kapatılır, iş iptal edilir.
    return GuardedStreamingResponse(
        runner.events(),
        media_type="text/event-stream",
        headers={k: v for k, v in SSE_HEADERS.items() if k != "Content-Type"},
    )
