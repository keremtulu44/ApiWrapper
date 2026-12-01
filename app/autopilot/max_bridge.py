"""Durumsuz (stateless) `max` konuşma köprüsü.

Orkestratörün `max` sohbet moduna her turda **tek bir bağımsız istek** atmasını
sağlar; `max` tarafında kesinlikle konuşma geçmişi (`conversation_id`) tutulmaz.

İki çalışma kipini destekler:
1. ``ExternalHttpMaxBridge``: Canlı veya yerel ApiWrapper'ın ücretsiz filosuna
   HTTP üzerinden (``/v1/chat/completions`` veya ``/v1/ask``) bağlanır.
2. ``InProcessMaxBridge``: Aynı süreçteki ücretsiz filoyu doğrudan çağırır.

Eski ``MAX_CURL``/hedef-site köprüsü kaldırılmıştır; otopilot Max tarafı daima
Groq/NVIDIA/Cloudflare/Gemini filosunu kullanır.
"""

from __future__ import annotations

import abc
import json
from typing import Literal

import httpx

from app.core.logging import get_logger
from app.schemas.openai import ChatCompletionRequest, ChatMessage
from app.services.completion_service import Admission, CompletionService
from app.upstream.client import error_excerpt

logger = get_logger(__name__)

#: Onarım denemelerinde istemin ne kadara kısaltılacağı (karakter).
_SHRUNK_PROMPT_CHARS = 6000


class MaxBridgeError(RuntimeError):
    """`max` katmanından yanıt alınamadığında fırlatılır."""


def _looks_like_model_error(exc: MaxBridgeError) -> bool:
    """Hata "model adını tanımıyorum" diyor mu? (`404`/`400` + `model`)."""
    lowered = str(exc).lower()
    if "model" not in lowered:
        return False
    return any(token in lowered for token in ("400", "404", "422", "not found", "unknown"))


def _looks_like_endpoint_error(exc: MaxBridgeError) -> bool:
    """Uç yolu yok/yanlış mı? (yalnız `/v1/ask` ya da yalnız `/v1/chat` açık)."""
    lowered = str(exc).lower()
    return any(token in lowered for token in ("404", "405", "501", "method not allowed"))


def _looks_like_payload_error(exc: MaxBridgeError) -> bool:
    """İstem/gövde kaynaklı ret mi? (çok uzun, geçersiz alan)."""
    lowered = str(exc).lower()
    if not any(token in lowered for token in ("400", "413", "422")):
        return False
    return any(
        token in lowered
        for token in (
            "too long",
            "length",
            "context",
            "invalid",
            "payload",
            "max_tokens",
            "messages",
            "prompt",
        )
    )


def _shrink_prompts(system_prompt: str, user_prompt: str) -> tuple[str, str]:
    """İstemi kısaltır: başı ve sonu korunur, ortası işaretlenir.

    Uzun istem (ör. 20k karakterlik fikir + hafıza) dış örnekte `413`/`400`
    alırsa tur tamamen kaybolmasın: karar için gereken talimat sonda, bağlam
    başındadır. Kırpma **yalnız** "istek geçersiz/çok uzun" hatasında yapılır.
    """
    def _cut(text: str, budget: int) -> str:
        body = (text or "").strip()
        if len(body) <= budget:
            return body
        head = int(budget * 0.25)
        tail = budget - head - len("\n[...ortası kısaltıldı...]\n")
        return f"{body[:head]}\n[...ortası kısaltıldı...]\n{body[-max(0, tail):]}"

    # Toplam (sistem + kullanıcı + ayırıcı) `_SHRUNK_PROMPT_CHARS`'ın altında
    # kalsın: sunucunun "çok uzun" sınırı tek bir toplam uzunluğa bakar.
    return _cut(system_prompt, _SHRUNK_PROMPT_CHARS // 4), _cut(
        user_prompt, _SHRUNK_PROMPT_CHARS // 2
    )


def compose_single_turn_max_prompt(system_prompt: str, user_prompt: str) -> str:
    """`system` ve `user` bölümlerini tek bir saf kullanıcı isteminde birleştirir.

    Otopilot karar motorunun her turu bağımsızdır. Sistem ve kullanıcı metnini tek
    kullanıcı mesajında birleştirmek sağlayıcılar arası davranışı sabit tutar ve
    filodaki modellerin farklı system-message yorumlarından doğan sapmayı azaltır.
    """
    sys_part = (system_prompt or "").strip()
    usr_part = (user_prompt or "").strip()
    if sys_part and usr_part:
        return f"{sys_part}\n\n---\n\n{usr_part}"
    return usr_part or sys_part


class MaxBridge(abc.ABC):
    """Durumsuz `max` çağrı arayüzü."""

    async def startup(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    def account_identity(self) -> str:
        """Biliniyorsa `max` oturumunun JWT `sub` kimliği (hesap çakışma kontrolü için)."""
        return ""

    def account_identities(self) -> frozenset[str]:
        """Yapılandırılmış tüm `max` hesap yuvalarının JWT `sub` kimlikleri."""
        single = self.account_identity()
        return frozenset({single}) if single else frozenset()

    @abc.abstractmethod
    async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        """Durumsuz tek turluk tamamlama isteği gönderir ve düz metin cevabı döndürür."""


class ExternalHttpMaxBridge(MaxBridge):
    """Dış ApiWrapper sunucusuna (`/v1/chat/completions` veya `/v1/ask`) bağlanır."""

    #: Bir tur için en fazla kaç HTTP denemesi (ilk istek + onarımlar).
    _REPAIR_ATTEMPTS = 4

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        model: str = "max",
        endpoint_mode: Literal["chat", "ask"] = "chat",
        timeout_seconds: float = 240.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cleaned = base_url.strip().rstrip("/")
        if cleaned.endswith("/v1"):
            cleaned = cleaned[:-3]
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError("MAX_BASE_URL 'http://' veya 'https://' ile başlamalıdır.")
        if not api_key or not api_key.strip():
            raise ValueError("MAX_API_KEY boş olamaz.")

        self.base_url = cleaned
        self.api_key = api_key.strip()
        self.model = (model or "max").strip()
        #: Onarım sırasında keşfedilen model (kalıcı: sonraki turlar da kullanır).
        self._effective_model = self.model
        self.endpoint_mode = endpoint_mode
        self.timeout_seconds = timeout_seconds
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    async def startup(self) -> None:
        if self._client is not None:
            return
        kwargs: dict[str, object] = {
            "base_url": self.base_url,
            "headers": {
                "Authorization": f"Bearer {self.api_key}",
                "x-apiwrapper-source": "autopilot",
            },
            "timeout": httpx.Timeout(self.timeout_seconds, connect=15.0),
            "trust_env": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        self._client = httpx.AsyncClient(**kwargs)  # type: ignore[arg-type]

    async def shutdown(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("ExternalHttpMaxBridge başlatılmadı; startup() çağırın.")
        return self._client

    async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        """Tek tur isteği gönderir; **hatalı istekte de cevap almaya çalışır**.

        Kullanıcı sözleşmesi: "base URL ve şifre doğru olmasına rağmen istek
        dışarıdan hatalı gelse bile cevap verilmeli". Yani dış ApiWrapper
        örneği isteği şu yüzlerden reddettiğinde tur boşa gitmemeli:

        * **Model adı** tanınmıyorsa (`max` yerleşik değil): `GET /v1/models`
          ile sunucunun gerçekten sunduğu bir model bulunur ve bir kez daha
          denenir.
        * **Uç yolu** yoksa (`404`/`405`, ör. yalnız `/v1/ask` açık): diğer
          uç (`chat` ↔ `ask`) bir kez denenir.
        * **İstem çok uzun / gövde geçersiz** (`400`/`413`/`422`): istem
          kısaltılıp bir kez daha denenir.

        Kimlik hataları (`401`, `403` + captcha) onarılamaz: doğrudan fırlar.
        Toplam ağ denemesi en fazla ``_REPAIR_ATTEMPTS`` tanedir, yani boşa
        istek yağmuru yoktur.
        """
        mode = self.endpoint_mode
        model = self.resolved_model
        sys_prompt, usr_prompt = system_prompt, user_prompt
        repaired_model = False
        repaired_mode = False
        repaired_prompt = False
        last_exc: MaxBridgeError | None = None

        for _ in range(self._REPAIR_ATTEMPTS):
            try:
                return await self._attempt(
                    mode=mode,
                    model=model,
                    system_prompt=sys_prompt,
                    user_prompt=usr_prompt,
                )
            except MaxBridgeError as exc:
                last_exc = exc
                if self._is_unrepairable(exc):
                    raise
                if not repaired_model and _looks_like_model_error(exc):
                    repaired_model = True
                    discovered = await self._discover_model()
                    # Model bulunamazsa model alanını boşalt: sunucu kendi
                    # varsayılanını (`ASK_DEFAULT_MODEL`) kullanır.
                    model = discovered or ""
                    logger.info(
                        "max_bridge_model_repaired",
                        base_url=self.base_url,
                        model=model or "<sunucu varsayılanı>",
                    )
                    continue
                if not repaired_mode and _looks_like_endpoint_error(exc):
                    repaired_mode = True
                    mode = "ask" if mode == "chat" else "chat"
                    logger.info(
                        "max_bridge_endpoint_repaired",
                        base_url=self.base_url,
                        endpoint_mode=mode,
                    )
                    continue
                if not repaired_prompt and _looks_like_payload_error(exc):
                    repaired_prompt = True
                    sys_prompt, usr_prompt = _shrink_prompts(system_prompt, user_prompt)
                    logger.info(
                        "max_bridge_prompt_shortened",
                        base_url=self.base_url,
                        chars=len(usr_prompt),
                    )
                    continue
                raise

        if last_exc is not None:
            raise last_exc
        raise MaxBridgeError("Dış max servisinden cevap alınamadı.")

    # --------------------------------------------------------------- onarım
    async def _attempt(
        self,
        *,
        mode: Literal["chat", "ask"],
        model: str,
        system_prompt: str,
        user_prompt: str,
    ) -> str:
        if mode == "ask":
            return await self._complete_via_ask(
                system_prompt=system_prompt, user_prompt=user_prompt, model=model
            )
        return await self._complete_via_chat(
            system_prompt=system_prompt, user_prompt=user_prompt, model=model
        )

    @property
    def resolved_model(self) -> str:
        """Etkin model adı (keşfedilen model varsa o, yoksa yapılandırılan)."""
        return self._effective_model

    async def _discover_model(self) -> str:
        """Sunucunun `/v1/models` listesinden kullanılabilir bir model seçer.

        Ne yaptığı: `max` modeli dış örnekte tanımlı değilse (ör. yalnız
        `ask_default_model` açık) isteği sonsuza dek 404 ile dönmekten
        kurtarır. Hata durumunda boş dize döner ve çağıran taraf model alanını
        boşaltıp sunucunun varsayılanına bırakır.
        """
        try:
            response = await self.client.get("/v1/models")
        except httpx.HTTPError as exc:
            logger.warning(
                "max_bridge_models_unreachable", error_type=type(exc).__name__
            )
            return ""
        if response.status_code != 200:
            return ""
        try:
            payload = response.json()
        except ValueError:
            return ""
        entries = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            return ""
        ids = [
            str(item.get("id") or "").strip()
            for item in entries
            if isinstance(item, dict)
        ]
        ids = [item for item in ids if item]
        if not ids:
            return ""
        for wanted in (self.model, "max", "default"):
            if wanted and wanted in ids:
                return wanted
        preferred = [item for item in ids if "max" in item.lower()]
        return (preferred or ids)[0]

    def _remember_model(self, model: str | None) -> None:
        """Onarılan model adını sonraki turlar için kalıcılaştır."""
        if model and model != self._effective_model:
            self._effective_model = model

    @staticmethod
    def _is_unrepairable(exc: MaxBridgeError) -> bool:
        """Kimlik/captcha: onarım denemesi hesabı kilitlemekten başka işe yaramaz."""
        lowered = str(exc).lower()
        if "captcha" in lowered or "recaptcha" in lowered:
            return True
        return any(
            token in lowered
            for token in ("401", "403", "unauthorized", "invalid_api_key", "authentication")
        )

    async def _complete_via_chat(
        self, *, system_prompt: str, user_prompt: str, model: str | None = None
    ) -> str:
        combined_prompt = compose_single_turn_max_prompt(system_prompt, user_prompt)
        payload = {
            "model": model if model is not None else self._effective_model,
            "messages": [
                {"role": "user", "content": combined_prompt},
            ],
            "stream": False,
        }
        try:
            response = await self.client.post("/v1/chat/completions", json=payload)
        except httpx.HTTPError as exc:
            raise MaxBridgeError(f"Dış max servisine ulaşılamadı: {type(exc).__name__}") from exc

        if response.status_code != 200:
            raise MaxBridgeError(
                f"Dış max servisi HTTP {response.status_code} döndürdü: "
                f"{error_excerpt(response.text)}"
            )

        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise MaxBridgeError("Dış max servisi okunamayan OpenAI JSON yanıtı döndürdü.") from exc

        if not isinstance(content, str) or not content.strip():
            raise MaxBridgeError("Dış max servisi boş yanıt döndürdü.")
        self._remember_model(model)
        return content.strip()

    async def _complete_via_ask(
        self, *, system_prompt: str, user_prompt: str, model: str | None = None
    ) -> str:
        """`/v1/ask` SSE uç noktasını kullanarak (30 sn `wait` nabızlı) cevap alır."""
        combined_prompt = compose_single_turn_max_prompt(system_prompt, user_prompt)
        effective_model = model if model is not None else self._effective_model
        payload: dict[str, str] = {"prompt": combined_prompt}
        # Model boşsa alanı hiç gönderme: sunucu `ASK_DEFAULT_MODEL`'ini uygular
        # (model adı tanınmadığında 404 ile dönmek yerine cevap gelir).
        if effective_model:
            payload["model"] = effective_model
        request = self.client.build_request("POST", "/v1/ask", json=payload)
        try:
            response = await self.client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise MaxBridgeError(
                f"Dış max /v1/ask ucuna ulaşılamadı: {type(exc).__name__}"
            ) from exc

        try:
            if response.status_code != 200:
                raw = (await response.aread())[:2048].decode("utf-8", errors="replace")
                raise MaxBridgeError(
                    f"Dış max /v1/ask HTTP {response.status_code} döndürdü: {error_excerpt(raw)}"
                )
            async for line in response.aiter_lines():
                stripped = line.strip()
                if not stripped.startswith("data:"):
                    continue
                body = stripped[5:].strip()
                if not body:
                    continue
                try:
                    event = json.loads(body)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                status = event.get("status")
                if status == "wait":
                    continue
                if status == "done":
                    # `/v1/ask` sözleşmesi yanıtı `"text"` alanında döner (`ask_line`);
                    # geriye dönük uyumluluk için `"answer"` da yedek olarak kontrol edilir.
                    answer = str(event.get("text") or event.get("answer") or "").strip()
                    if not answer:
                        raise MaxBridgeError("Dış max /v1/ask boş yanıt ('text') döndürdü.")
                    self._remember_model(model)
                    return answer
                if status == "problem":
                    reason = event.get("reason") or "unknown"
                    raise MaxBridgeError(f"Dış max /v1/ask 'problem' bildirdi (reason={reason}).")
        finally:
            await response.aclose()

        raise MaxBridgeError("Dış max /v1/ask akışı nihai yanıt vermeden kapandı.")


class InProcessMaxBridge(MaxBridge):
    """Aynı süreçteki `CompletionService` üzerinden durumsuz tamamlama yapar."""

    def __init__(self, service: CompletionService, *, model: str = "max") -> None:
        self.service = service
        self.model = (model or "max").strip()

    def account_identity(self) -> str:
        # Ücretsiz API filosu Google/Agent hesabı kullanmaz.
        return ""

    def account_identities(self) -> frozenset[str]:
        return frozenset()

    async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        # `conversation_id=None` ve `client_identity=None` ile her tur yeni `chat_id` alır;
        # tek `user` mesajı ile `System:/User:/Assistant:` sarmalaması olmadan saf metin gider.
        combined_prompt = compose_single_turn_max_prompt(system_prompt, user_prompt)
        req = ChatCompletionRequest(
            model=self.model,
            messages=[
                ChatMessage(role="user", content=combined_prompt),
            ],
            stream=False,
            conversation_id=None,
        )
        try:
            resp = await self.service.create_completion(
                req,
                client_identity=None,
                admission=Admission(label="autopilot"),
            )
        except Exception as exc:
            raise MaxBridgeError(f"İç max servisi hatası ({type(exc).__name__}): {exc}") from exc

        content = resp.choices[0].message.content if resp.choices else None
        if not isinstance(content, str) or not content.strip():
            raise MaxBridgeError("İç max servisi boş yanıt döndürdü.")
        return content.strip()
