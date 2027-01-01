"""Telegram ↔ OpenAI-compatible wrapper köprüsü (webhook gerektirmez).

Çalıştırma:
    TELEGRAM_BOT_TOKEN=... WRAPPER_BASE_URL=https://... \
    WRAPPER_API_KEY=... TELEGRAM_ALLOWED_CHAT_IDS=123456 \
    python -m app.telegram.bot

Bot yalnızca metin mesajını tek turluk bir chat/completions isteğine çevirir;
konuşma geçmişi veya veritabanı tutmaz. Token ve wrapper cevabının ham gövdesi
loglanmaz. İlk kurulumda allowlist boş bırakılıp /start ile chat ID öğrenilebilir;
bu modda wrapper'a hiçbir istek gönderilmez.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.diagnostics import format_failure
from app.core.logging import configure_logging, get_logger
from app.services.url_reader import UrlReadError, fetch_url_text
from app.telegram.briefing import BriefingStore
from app.telegram.notes import NoteStore

logger = get_logger(__name__)

_MAX_CHAT_HISTORY_MESSAGES = 12
_MAX_CHAT_HISTORY_CHARS = 10_000

_PROMPT_MODES: dict[str, str] = {
    "/kisalt": (
        "Verilen metni ana fikri ve kritik sayıları kaybetmeden "
        "en fazla 5 kısa, net Türkçe madde halinde özetle."
    ),
    "/cevir": (
        "Verilen metni doğal, akıcı Türkçeye çevir "
        "(metin zaten Türkçeyse İngilizceye çevir); yalnız çeviriyi yaz."
    ),
    "/hizli": (
        "Doğrudan, kısa ve öz Türkçe yanıt ver; gereksiz giriş, "
        "tekrar veya dolgu cümlesi yazma."
    ),
    "/derin": (
        "Konuyu teknik, yapılandırılmış ve kapsamlı biçimde analiz et; "
        "riskleri, alternatifleri ve somut adımları net başlıklarla yaz."
    ),
    "/kod": (
        "Temiz, üretime hazır, hatasız kod yaz veya incele; "
        "edge case'leri ve varsa kısa kullanım örneğini ekle."
    ),
}

_PROMPT_MODE_MODELS: dict[str, str] = {
    "/kisalt": "fast",
    "/cevir": "fast",
    "/hizli": "fast",
    "/derin": "deep",
    "/kod": "code",
}

_HELP = (
    "ApiWrapper botu aktif.\n"
    "Normal metin, fotoğraf, sesli not veya .txt/.log/.md dosyası gönderin; "
    "ücretsiz filo üzerinden yanıt üretilir (son 6 tur bağlamı hatırlanır).\n\n"
    "🌐 API Deposu & Ücretsiz Filo:\n"
    "• /depo — Canlı API Deposu komuta kartı (tek dokunuş butonlar)\n"
    "• /saglayicilar — Tüm sağlayıcı yuvalarının aktif modeli, sağlığı ve cooldown durumu\n"
    "• /testapi [all|llm|web|groq-1|exa-2] — API yuvalarını tek tek canlı test et (kota harcar)\n"
    "• /web <soru> — Canlı web aramalı (Exa/Tavily/Serper) güncel durum/haber yanıtı\n"
    "• /oku <url> [soru] — Web sayfası/makale/GitHub metnini çekip özetle veya sor\n"
    "• /takip — Otomatik sabah/akşam /web brifingi (ekle/liste/sil/saat/simdi)\n"
    "• /not — Kişisel not kasası (ekle/liste/ara/sor/sil)\n"
    "• /kisalt <metin> · /cevir <metin> — Hızlı özet ve çeviri şablonları\n"
    "• /hizli <soru> · /derin <soru> · /kod <soru> — Görev bazlı model profili\n"
    "• /yeni — Telegram sohbet hafızasını sıfırla (yeni konu başlat)\n"
    "• /kullanim — Günlük filo tüketimi ve /v1/ask dış istek kotası özeti\n"
    "• Fotoğraf -> multimodal (vision) analizi · Sesli not -> Groq Whisper çözümü.\n"
    "• Normal mesajlar ve /v1/ask yalnız ücretsiz filoya gider.\n\n"
    "Diğer komutlar: /ping (wrapper health), /help."
)

#: Metin belgesi olarak kabul edilen en büyük dosya boyutu (bayt).
_MAX_DOCUMENT_BYTES = 250_000

_KNOWN_BOT_COMMANDS: frozenset[str] = frozenset(
    {
        "/start",
        "/help",
        "/depo",
        "/hub",
        "/ping",
        "/web",
        "/oku",
        "/takip",
        "/not",
        "/kisalt",
        "/cevir",
        "/hizli",
        "/derin",
        "/kod",
        "/yeni",
        "/sifirla_sohbet",
        "/kullanim",
        "/kota",
        "/iptal",
        "/cancel",
        "/saglayicilar",
        "/testapi",
    }
)
_LONG_ARG_COMMANDS: frozenset[str] = frozenset(
    {
        "/web",
        "/oku",
        "/takip",
        "/not",
        "/kisalt",
        "/cevir",
        "/hizli",
        "/derin",
        "/kod",
    }
)
#: Telegram'ın sol altındaki **komut menüsü** (☰ / "/" düğmesi).
#: `configure_polling()` ve `sync_command_menu()` aynı kaynaktan beslenir;
#: biri diğerini ezmez. Bot API komut adlarında yalnız `a-z0-9_` kabul eder.
_MENU_COMMANDS: tuple[tuple[str, str], ...] = (
    ("start", "Yardım ve komut kartını göster"),
    ("depo", "API Deposu canlı durum & tek dokunuş kartı"),
    ("saglayicilar", "Ücretsiz filo sağlık, model ve cooldown durumu"),
    ("testapi", "Yapılandırılmış API yuvalarını tek tek canlı test et (kota harcar)"),
    ("web", "Canlı web aramalı güncel durum/haber sorgusu"),
    ("oku", "Web sayfası veya GitHub bağlantısını oku/özetle"),
    ("takip", "Otomatik sabah/akşam web brifingi yönet"),
    ("not", "Kişisel not kasası (ekle/liste/ara/sor/sil)"),
    ("kullanim", "Günlük filo ve /v1/ask kullanım özeti"),
    ("hizli", "Kısa ve doğrudan yanıt modu (fast)"),
    ("derin", "Kapsamlı teknik analiz modu (deep)"),
    ("kod", "Kod yazma ve inceleme modu (code)"),
    ("kisalt", "Metni kısa maddeler halinde özetle"),
    ("cevir", "Metni Türkçe/İngilizce doğal çevir"),
    ("yeni", "Sohbet hafızasını temizle ve yeni konu aç"),
    ("ping", "Wrapper sağlığını kontrol et"),
    ("help", "Tüm komut listesini göster"),
)

#: Bot API sınırı: açıklama en fazla 256 karakter, tek seferde 100 komut.
_MENU_DESCRIPTION_MAX = 256


def _menu_command_payload() -> list[dict[str, str]]:
    """`setMyCommands` gövdesi (bot API'nin istediği `command`/`description`)."""
    payload: list[dict[str, str]] = []
    seen: set[str] = set()
    for name, description in _MENU_COMMANDS:
        if name in seen:
            continue
        seen.add(name)
        payload.append(
            {
                "command": name,
                "description": description[:_MENU_DESCRIPTION_MAX],
            }
        )
    return payload


_TELEGRAM_COMMAND_MENU: tuple[dict[str, str], ...] = tuple(_menu_command_payload())


def parse_allowed_chat_ids(raw: str) -> frozenset[int]:
    """Virgülle ayrılmış Telegram chat ID'lerini doğrular."""
    ids: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        value = part.strip()
        if not value:
            continue
        try:
            ids.add(int(value))
        except ValueError as exc:
            raise ValueError(
                "TELEGRAM_ALLOWED_CHAT_IDS yalnızca virgülle ayrılmış sayılar içermeli."
            ) from exc
    return frozenset(ids)


class TelegramSettings(BaseSettings):
    """Bot ayarları; bütün secret'lar yalnızca ortamdan okunur."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    telegram_bot_token: str = ""
    wrapper_base_url: str = "http://127.0.0.1:8000"
    wrapper_api_key: str = ""
    telegram_allowed_chat_ids: str = ""
    #: Arıza bildirimlerinin gideceği sohbet. Boşsa ilk allowlist kaydı kullanılır.
    telegram_alert_chat_id: str = ""
    telegram_model: str = "fleet"
    telegram_poll_timeout: int = Field(default=30, ge=1, le=50)
    telegram_request_timeout: float = Field(default=180.0, gt=0)
    telegram_max_reply_chars: int = Field(default=12000, ge=1000, le=50000)
    #: Kalıcılık gerektiren küçük durum dosyalarının yazılacağı klasör.
    state_dir: str = ""

    @field_validator("wrapper_base_url")
    @classmethod
    def normalize_wrapper_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            raise ValueError("WRAPPER_BASE_URL http:// veya https:// ile başlamalı.")
        return value

    @field_validator("telegram_allowed_chat_ids")
    @classmethod
    def validate_chat_ids(cls, value: str) -> str:
        parse_allowed_chat_ids(value)
        return value

    @property
    def allowed_chat_ids(self) -> frozenset[int]:
        return parse_allowed_chat_ids(self.telegram_allowed_chat_ids)

    @property
    def alert_chat_id(self) -> int | None:
        """Arıza bildirimlerinin hedefi; yoksa ``None`` (bildirim kapalı).

        Ayrı bir değişken zorunlu değildir: botu zaten kullandığınız sohbet
        (allowlist'in ilk kaydı) varsayılan hedeftir. Böylece ek ayar
        yapılmadan da anlamlı uyarı alınır.
        """
        raw = self.telegram_alert_chat_id.replace(";", ",").split(",")[0].strip()
        if raw:
            try:
                return int(raw)
            except ValueError:
                logger.warning("telegram_alert_chat_id_invalid")
                return None
        allowed = sorted(self.allowed_chat_ids)
        return allowed[0] if allowed else None

    def missing_secrets(self) -> list[str]:
        missing = []
        if not self.telegram_bot_token.strip():
            missing.append("TELEGRAM_BOT_TOKEN")
        if not self.wrapper_api_key.strip():
            missing.append("WRAPPER_API_KEY")
        return missing


def split_telegram_text(text: str, limit: int = 3500, max_chars: int = 12000) -> list[str]:
    """Telegram'ın 4096 karakter sınırının altında, gerektiğinde kısaltılmış parçalar."""
    text = text.strip() or "(wrapper boş yanıt döndürdü)"
    if len(text) > max_chars:
        text = text[: max_chars - 24].rstrip() + "\n\n… yanıt kısaltıldı."
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks or ["(wrapper boş yanıt döndürdü)"]


def wrapper_error_code(response: httpx.Response) -> str:
    """Yalnız yapısal OpenAI hata kodunu al; ham cevabı kullanıcıya taşıma."""
    try:
        payload = response.json()
    except (ValueError, json.JSONDecodeError):
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return ""
    code = error.get("code") or error.get("type")
    return str(code)[:100] if code else ""


class TelegramBot:
    """Küçük, sıralı long-polling istemcisi; aynı anda tek wrapper isteği yeterli."""

    def __init__(
        self,
        settings: TelegramSettings,
        telegram: httpx.AsyncClient,
        wrapper: httpx.AsyncClient,
        *,
        briefings: BriefingStore | None = None,
        notes: NoteStore | None = None,
    ) -> None:
        self.settings = settings
        self.telegram = telegram
        self.wrapper = wrapper
        self._history: dict[int, list[dict[str, str]]] = {}
        state_dir = (
            self.settings.state_dir.strip()
            or os.environ.get("STATE_DIR", "").strip()
        )
        if briefings is not None:
            self.briefings = briefings
        else:
            brief_file = (Path(state_dir) / "briefings.json") if state_dir else None
            self.briefings = BriefingStore(state_file=brief_file)
        if notes is not None:
            self.notes = notes
        else:
            notes_file = (Path(state_dir) / "notes.json") if state_dir else None
            self.notes = NoteStore(state_file=notes_file)

    @property
    def telegram_api_url(self) -> str:
        # Token Telegram Bot API'nin zorunlu path parçasıdır; hiçbir log/event'e
        # bu URL veya token yazılmaz.
        return f"https://api.telegram.org/bot{self.settings.telegram_bot_token.strip()}"

    async def sync_command_menu(self) -> bool:
        """Komut menüsünü Telegram'a kaydeder (yan menüdeki `/` listesi).

        Başarısız olursa bot çalışmayı **sürdürür**: menü yalnız kolaylıktır,
        komutlar elle yazıldığında da çalışır. Token hiçbir log'a yazılmaz.
        """
        try:
            response = await self.telegram.post(
                f"{self.telegram_api_url}/setMyCommands",
                json={"commands": _menu_command_payload()},
            )
        except Exception as exc:  # ağ hatası menüyü engeller ama botu durdurmaz
            logger.warning(
                "telegram_menu_sync_failed", error_type=type(exc).__name__
            )
            return False
        if response.status_code >= 400:
            logger.warning(
                "telegram_menu_sync_failed", status_code=response.status_code
            )
            return False
        logger.info("telegram_menu_synced", command_count=len(_MENU_COMMANDS))
        return True

    async def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        disable_preview: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        """Metni (gerekirse parçalayarak) gönderir; son parça buton taşıyabilir."""
        chunks = split_telegram_text(
            text, max_chars=self.settings.telegram_max_reply_chars
        )
        for index, chunk in enumerate(chunks):
            body: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
            if disable_preview:
                body["disable_web_page_preview"] = True
            # Butonlar yalnız son parçaya eklenir: aksi halde aynı buton seti
            # uzun metnin her parçasında tekrarlanırdı.
            if reply_markup is not None and index == len(chunks) - 1:
                body["reply_markup"] = reply_markup
            response = await self.telegram.post(
                f"{self.telegram_api_url}/sendMessage",
                json=body,
            )
            if response.status_code >= 400:
                logger.warning(
                    "telegram_send_failed",
                    status_code=response.status_code,
                )

    async def _download_text_document(self, document: dict[str, Any]) -> str | None:
        """Telegram'ın uzun yapıştırmaları `.txt` dosyasına çevirdiği durumları okur."""
        file_id = document.get("file_id")
        file_size = int(document.get("file_size") or 0)
        file_name = str(document.get("file_name") or "").lower()
        mime_type = str(document.get("mime_type") or "").lower()
        if not isinstance(file_id, str) or not file_id.strip():
            return None
        if file_size > _MAX_DOCUMENT_BYTES:
            return None
        if (
            file_name
            and not file_name.endswith(
                (".txt", ".md", ".log", ".csv", ".json", ".curl", ".sh", ".cmd", ".bat")
            )
            and not mime_type.startswith("text/")
        ):
            return None
        try:
            meta_resp = await self.telegram.get(
                f"{self.telegram_api_url}/getFile",
                params={"file_id": file_id.strip()},
            )
            if meta_resp.status_code != 200:
                return None
            result = meta_resp.json().get("result") or {}
            file_path = str(result.get("file_path") or "").strip()
            if not file_path:
                return None
            token = self.settings.telegram_bot_token.strip()
            file_resp = await self.telegram.get(
                f"https://api.telegram.org/file/bot{token}/{file_path}"
            )
            if file_resp.status_code != 200:
                return None
            return file_resp.content[:_MAX_DOCUMENT_BYTES].decode(
                "utf-8-sig", errors="replace"
            )
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "telegram_document_fetch_failed", error_type=type(exc).__name__
            )
            return None

    async def _download_audio_file(
        self, audio: dict[str, Any]
    ) -> tuple[bytes, str, str] | None:
        """Telegram sesli notunu (`voice`/`audio`) indirir."""
        file_id = audio.get("file_id")
        file_size = int(audio.get("file_size") or 0)
        if not isinstance(file_id, str) or not file_id.strip():
            return None
        if file_size > 20 * 1024 * 1024:
            return None
        file_name = str(audio.get("file_name") or "").strip() or "voice.ogg"
        mime_type = str(audio.get("mime_type") or "").strip() or "audio/ogg"
        try:
            meta_resp = await self.telegram.get(
                f"{self.telegram_api_url}/getFile",
                params={"file_id": file_id.strip()},
            )
            if meta_resp.status_code != 200:
                return None
            result = meta_resp.json().get("result") or {}
            file_path = str(result.get("file_path") or "").strip()
            if not file_path:
                return None
            token = self.settings.telegram_bot_token.strip()
            file_resp = await self.telegram.get(
                f"https://api.telegram.org/file/bot{token}/{file_path}"
            )
            if file_resp.status_code != 200:
                return None
            return file_resp.content, file_name, mime_type
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("telegram_audio_fetch_failed", error_type=type(exc).__name__)
            return None

    async def _handle_voice_message(
        self, chat_id: int, audio: dict[str, Any], caption: str
    ) -> None:
        """Sesli notu Groq Whisper ile metne döker ve isteğe/özete çevirir."""
        downloaded = await self._download_audio_file(audio)
        if downloaded is None:
            await self.send_text(
                chat_id,
                "Ses dosyası indirilemedi veya 20 MB sınırını aşıyor.",
            )
            return
        audio_bytes, filename, mime_type = downloaded
        try:
            resp = await self.wrapper.post(
                "/v1/audio/transcriptions",
                data={"model": "whisper-large-v3-turbo"},
                files={"file": (filename, audio_bytes, mime_type)},
            )
        except httpx.HTTPError as exc:
            logger.warning("telegram_audio_wrapper_failed", error_type=type(exc).__name__)
            await self.send_text(
                chat_id, "Ses çözümleme servisine ulaşılamadı."
            )
            return
        if resp.status_code != 200:
            code = wrapper_error_code(resp)
            await self.send_text(chat_id, format_failure(resp.status_code, code or None))
            return
        try:
            transcript = str(resp.json().get("text") or "").strip()
        except (ValueError, AttributeError):
            await self.send_text(chat_id, "Ses çözümleme yanıtı okunamadı.")
            return
        if not transcript:
            await self.send_text(chat_id, "Ses kaydında çözümlenecek konuşma bulunamadı.")
            return

        if caption:
            prompt = f"{caption}\n\n[Sesli Not Metni]\n{transcript}"
            await self.ask_wrapper(chat_id, prompt)
            return

        summary_prompt = (
            "Aşağıdaki sesli not metnini kısaca özetle ve varsa somut "
            "yapılacak maddeleri çıkar:\n\n"
            f"{transcript}"
        )
        await self.send_text(chat_id, f"🎙️ Çözümlenen metin:\n{transcript}")
        await self.ask_wrapper(
            chat_id,
            summary_prompt,
            model="fast",
            system=_PROMPT_MODES["/hizli"],
        )

    async def _download_photo_as_data_url(
        self, photos: list[Any]
    ) -> str | None:
        """Telegram fotoğraf listesindeki en net görseli `data:` URL olarak indirir."""
        candidates = [
            p
            for p in photos
            if isinstance(p, dict) and isinstance(p.get("file_id"), str)
        ]
        if not candidates:
            return None
        best = max(candidates, key=lambda p: int(p.get("file_size") or 0))
        file_id = str(best.get("file_id") or "").strip()
        file_size = int(best.get("file_size") or 0)
        if not file_id or file_size > 10 * 1024 * 1024:
            return None
        try:
            meta_resp = await self.telegram.get(
                f"{self.telegram_api_url}/getFile",
                params={"file_id": file_id},
            )
            if meta_resp.status_code != 200:
                return None
            result = meta_resp.json().get("result") or {}
            file_path = str(result.get("file_path") or "").strip()
            if not file_path:
                return None
            token = self.settings.telegram_bot_token.strip()
            file_resp = await self.telegram.get(
                f"https://api.telegram.org/file/bot{token}/{file_path}"
            )
            if file_resp.status_code != 200 or not file_resp.content:
                return None
            lower = file_path.lower()
            mime = "image/png" if lower.endswith(".png") else "image/jpeg"
            if lower.endswith(".webp"):
                mime = "image/webp"
            b64 = base64.b64encode(file_resp.content[: 10 * 1024 * 1024]).decode("ascii")
            return f"data:{mime};base64,{b64}"
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("telegram_photo_fetch_failed", error_type=type(exc).__name__)
            return None

    async def _handle_photo_message(
        self, chat_id: int, photos: list[Any], caption: str
    ) -> None:
        """Fotoğraf/ekran görüntüsünü multimodal (`model="vision"`) yuvalara gönderir."""
        data_url = await self._download_photo_as_data_url(photos)
        if data_url is None:
            await self.send_text(
                chat_id,
                "Fotoğraf indirilemedi veya 10 MB sınırını aşıyor.",
            )
            return
        question = caption or (
            "Bu görseli incele: varsa metin, hata mesajı, sayısal veri veya grafiği "
            "net Türkçe maddeler halinde açıkla ve özetle."
        )
        content_parts: list[dict[str, Any]] = [
            {"type": "text", "text": question},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
        await self.ask_wrapper(
            chat_id,
            question,
            model="vision",
            user_content=content_parts,
        )

    # --------------------------------------------------- buton (callback) akışı
    async def _answer_callback(
        self, callback_query_id: str, text: str = "", *, alert: bool = False
    ) -> None:
        """Telegram butonuna "işlendi" yanıtı verir (buton dönmesi takılmasın)."""
        body: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            body["text"] = text[:180]
        if alert:
            body["show_alert"] = True
        with contextlib.suppress(httpx.HTTPError):
            await self.telegram.post(
                f"{self.telegram_api_url}/answerCallbackQuery", json=body
            )

    def _chat_allowed(self, chat_id: int) -> bool:
        allowed = self.settings.allowed_chat_ids
        return bool(allowed) and chat_id in allowed

    async def handle_callback_query(self, callback_query: dict[str, Any]) -> None:
        """Inline butonlar: tek dokunuşla kart açma (``r:<eylem>:-``)."""
        callback_id = str(callback_query.get("id") or "")
        message = callback_query.get("message")
        chat = message.get("chat") if isinstance(message, dict) else None
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if not isinstance(chat_id, int):
            await self._answer_callback(callback_id)
            return
        if not self._chat_allowed(chat_id):
            logger.warning("telegram_callback_ignored", reason="chat_not_allowed")
            await self._answer_callback(callback_id, "Bu sohbet yetkili değil.", alert=True)
            return

        raw = str(callback_query.get("data") or "").strip()
        parts = raw.split(":", 2)
        if len(parts) != 3 or parts[0] != "r":
            await self._answer_callback(callback_id)
            return
        action = parts[1].strip().lower()
        answered = False

        async def _ack(text: str = "") -> None:
            nonlocal answered
            if not answered:
                answered = True
                await self._answer_callback(callback_id, text)

        try:
            if action == "depo":
                await _ack("Komuta kartı güncelleniyor…")
                await self._show_hub_card(chat_id)
            elif action == "saglayicilar":
                await _ack("Filo durumu çekiliyor…")
                await self._show_provider_status(chat_id)
            elif action == "kullanim":
                await _ack("Kullanım özeti hazırlanıyor…")
                await self._show_usage_summary(chat_id)
            elif action == "takip":
                await _ack()
                await self._handle_briefing_command(chat_id, "liste")
            elif action == "takip_simdi":
                await _ack("Web brifingi hazırlanıyor…")
                await self._handle_briefing_command(chat_id, "simdi")
            elif action == "not":
                await _ack()
                await self._handle_notes_command(chat_id, "liste")
            elif action == "yeni":
                self._history.pop(chat_id, None)
                await _ack("Sohbet hafızası temizlendi.")
                await self.send_text(
                    chat_id,
                    "🧹 Sohbet hafızası sıfırlandı. Yeni bir konuyla devam edebilirsiniz.",
                    reply_markup=self._hub_quick_keyboard(),
                )
            else:
                await _ack("Bilinmeyen buton.")
        finally:
            await _ack()

    async def handle_message(self, message: dict[str, Any]) -> None:
        chat = message.get("chat")
        if not isinstance(chat, dict):
            return
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            return

        raw_text = message.get("text")
        document = message.get("document")
        voice = message.get("voice") or message.get("audio")
        photo = message.get("photo")
        if (
            not isinstance(raw_text, str)
            and not isinstance(document, dict)
            and not isinstance(voice, dict)
            and not isinstance(photo, list)
        ):
            return

        allowed = self.settings.allowed_chat_ids
        if not allowed:
            # İlk açılışta kim olduğunu öğrenmek güvenli; wrapper kotası kapalı.
            if isinstance(raw_text, str) and raw_text.strip():
                await self.send_text(
                    chat_id,
                    "Kurulum gerekli: bu sohbetin chat ID'si "
                    f"{chat_id}. Bunu TELEGRAM_ALLOWED_CHAT_IDS değişkenine ekleyip "
                    "botu yeniden başlatın. Allowlist boşken wrapper'a istek gönderilmez.",
                )
            return
        if chat_id not in allowed:
            logger.warning("telegram_message_ignored", reason="chat_not_allowed")
            return

        if not isinstance(raw_text, str) and isinstance(voice, dict):
            caption = str(message.get("caption") or "").strip()
            await self._handle_voice_message(chat_id, voice, caption)
            return

        if not isinstance(raw_text, str) and isinstance(photo, list):
            caption = str(message.get("caption") or "").strip()
            await self._handle_photo_message(chat_id, photo, caption)
            return

        if not isinstance(raw_text, str) and isinstance(document, dict):
            doc_text = await self._download_text_document(document)
            if not doc_text or not doc_text.strip():
                return
            caption = str(message.get("caption") or "").strip()
            raw_text = f"{caption}\n{doc_text}" if caption else doc_text

        assert isinstance(raw_text, str)
        text = raw_text.strip()
        if not text:
            return

        parts = text.split(maxsplit=1)
        command = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        is_real_command = (command in _KNOWN_BOT_COMMANDS) and (
            command in _LONG_ARG_COMMANDS or len(text) <= 160
        )

        if is_real_command:
            if command in {"/start", "/help"}:
                # Menü kaydı düşmüşse (bot yeniden deploy edildi vb.) burada tazelenir;
                # başarısızlık yardım yanıtını engellemez.
                await self.sync_command_menu()
                await self.send_text(
                    chat_id,
                    _HELP,
                    reply_markup=self._hub_quick_keyboard(),
                )
                return
            if command in {"/depo", "/hub"}:
                await self._show_hub_card(chat_id)
                return
            if command == "/ping":
                await self.ping(chat_id)
                return
            if command in {"/iptal", "/cancel"}:
                await self.send_text(
                    chat_id,
                    "🧹 Komut girişi iptal edildi. Normal sohbet modundasınız.",
                )
                return
            if command == "/saglayicilar":
                await self._show_provider_status(chat_id)
                return
            if command == "/testapi":
                await self._test_provider_slots(chat_id, arg)
                return
            if command in {"/kullanim", "/kota"}:
                await self._show_usage_summary(chat_id)
                return
            if command == "/web":
                if not arg:
                    await self.send_text(
                        chat_id,
                        "Kullanım: /web <güncel durum veya haber sorusu>\n"
                        "Örnek: /web Şu an Bitcoin ve altın piyasasında durum nasıl?",
                    )
                    return
                await self.ask_wrapper(chat_id, arg, model="web")
                return
            if command == "/takip":
                await self._handle_briefing_command(chat_id, arg)
                return
            if command == "/oku":
                await self._handle_read_url_command(chat_id, arg)
                return
            if command == "/not":
                await self._handle_notes_command(chat_id, arg)
                return
            if command in {"/yeni", "/sifirla_sohbet"}:
                self._history.pop(chat_id, None)
                await self.send_text(
                    chat_id,
                    "🧹 Sohbet hafızası sıfırlandı. Yeni bir konuyla devam edebilirsiniz.",
                )
                return
            if command in _PROMPT_MODES:
                if not arg:
                    await self.send_text(
                        chat_id,
                        f"Kullanım: {command} <metin veya soru> "
                        "(ya da .txt/.log dosyasının açıklamasına yazın).",
                    )
                    return
                await self.ask_wrapper(
                    chat_id,
                    arg,
                    model=_PROMPT_MODE_MODELS.get(command),
                    system=_PROMPT_MODES[command],
                )
                return

        if text.startswith("/"):
            await self.send_text(chat_id, "Bilinmeyen komut. /help yazın.")
            return

        await self.ask_wrapper(chat_id, text, use_history=True)

    @staticmethod
    def _hub_quick_keyboard() -> dict[str, Any]:
        """API Deposu kartları için tek dokunuş inline buton seti."""
        return {
            "inline_keyboard": [
                [
                    {"text": "🌐 Filo & Modeller", "callback_data": "r:saglayicilar:-"},
                    {"text": "📊 Kullanım & Kota", "callback_data": "r:kullanim:-"},
                ],
                [
                    {"text": "🗞️ Takip Brifing", "callback_data": "r:takip:-"},
                    {"text": "📒 Not Kasası", "callback_data": "r:not:-"},
                ],
                [
                    {"text": "⚡ Şimdi Brifing", "callback_data": "r:takip_simdi:-"},
                    {"text": "🧹 Yeni Sohbet", "callback_data": "r:yeni:-"},
                ],
            ]
        }

    async def _show_hub_card(self, chat_id: int) -> None:
        """`/depo`: API Deposu canlı durum + hızlı işlem butonları kartı."""
        lines = ["🏠 API DEPOSU KOMUTA KARTI"]
        try:
            response = await self.wrapper.get("/v1/admin/providers")
        except httpx.HTTPError:
            response = None
        if response is not None and response.status_code == 200:
            try:
                data = response.json()
            except (ValueError, AttributeError):
                data = {}
            providers = [p for p in (data.get("providers") or []) if isinstance(p, dict)]
            configured = [p for p in providers if p.get("configured")]
            ready = [p for p in configured if p.get("available")]
            lines.append(
                f"• LLM Filosu: {len(ready)}/{len(configured)} yuva hazır "
                f"(toplam {len(providers)} yuva)"
            )
            web_info = data.get("web_search")
            if isinstance(web_info, dict) and web_info.get("enabled"):
                w_names = ", ".join(
                    str(p.get("name") or "")
                    for p in (web_info.get("providers") or [])
                    if isinstance(p, dict) and p.get("name")
                )
                lines.append(f"• Web Arama (/web): aktif ({w_names})")
            else:
                lines.append("• Web Arama (/web): kapalı")
            ask_budget = data.get("ask_budget")
            if isinstance(ask_budget, dict):
                used = int(ask_budget.get("used_today") or 0)
                limit = ask_budget.get("daily_limit")
                limit_txt = f"{used}/{limit}" if limit else f"{used} (sınırsız)"
                lines.append(f"• Dış /v1/ask kotası: {limit_txt}")
        else:
            lines.append("• Wrapper durumu şu an okunamadı (/ping ile kontrol edin).")

        cfg = self.briefings.get(chat_id)
        notes_count = len(self.notes.list_notes(chat_id))
        hist_turns = len(self._history.get(chat_id) or []) // 2
        times_txt = ", ".join(cfg.times) if cfg.times else "kapalı"
        lines.extend(
            [
                f"• Takip brifingi (/takip): {len(cfg.topics)} konu · TR {times_txt}",
                f"• Not kasası (/not): {notes_count} kayıt · Sohbet hafızası: {hist_turns}/6 tur",
                "",
                "Hızlı komutlar: /web <soru> · /oku <url> · /hizli · /derin · /kod",
            ]
        )
        await self.send_text(
            chat_id,
            "\n".join(lines),
            reply_markup=self._hub_quick_keyboard(),
        )

    async def _test_provider_slots(self, chat_id: int, arg: str) -> None:
        """Configured API slots, individually and sequentially test."""
        selector = " ".join(arg.lower().split())
        parts = selector.split()
        if len(parts) == 2 and parts[1] in {"1", "2"}:
            selector = f"{parts[0]}-{parts[1]}"
        if selector in {"", "all", "hepsi", "tumu", "tümü"}:
            params = {"group": "all"}
            label = "tüm yapılandırılmış yuvalar"
        elif selector in {"llm", "web"}:
            params = {"group": selector}
            label = "LLM yuvaları" if selector == "llm" else "web arama yuvaları"
        else:
            params = {"group": "all", "name": selector}
            label = selector.upper()

        await self.send_text(
            chat_id,
            f"🧪 {label} canlı test ediliyor. Her yuva için küçük bir istek gönderilir; "
            "kota kullanır.",
        )
        try:
            response = await self.wrapper.post("/v1/admin/providers/test", params=params)
        except httpx.TimeoutException:
            await self.send_text(
                chat_id,
                "API test zaman aşımına uğradı; /saglayicilar ile durumu kontrol edin.",
            )
            return
        except httpx.HTTPError as exc:
            logger.warning("telegram_provider_test_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "API test uç noktasına ulaşılamadı.")
            return

        if response.status_code != 200:
            message = ""
            try:
                payload = response.json()
                error = payload.get("error") if isinstance(payload, dict) else None
                if isinstance(error, dict):
                    message = " ".join(str(error.get("message") or "").split())[:180]
            except (ValueError, TypeError):
                pass
            await self.send_text(
                chat_id,
                f"API testi başlatılamadı (HTTP {response.status_code}). "
                + (message or "Komut ve yuva adını kontrol edin."),
            )
            return

        try:
            data = response.json()
            results = data.get("results") or []
        except (ValueError, AttributeError):
            await self.send_text(chat_id, "API test yanıtı okunamadı.")
            return

        if not results:
            await self.send_text(chat_id, "Test edilecek yapılandırılmış API yuvası bulunamadı.")
            return

        lines = ["🧪 API test sonuçları (her yuva ayrı test edildi)"]
        for item in results:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "?").upper()
            kind = str(item.get("kind") or "")
            elapsed = float(item.get("elapsed_ms") or 0) / 1000
            model = str(item.get("model") or "").strip()
            model_tag = f" · {model}" if model else ""
            detail0 = " ".join(str(item.get("detail") or "").split())[:120]
            route_tag = (
                " · aktif filoda değil"
                if kind == "llm" and item.get("routed") is False
                else ""
            )
            if item.get("probed") is False:
                # Yuva hiç denenmedi (anahtar yok / anahtarsız trafik kapalı):
                # başarısızlık değil, eksik yapılandırma.
                lines.append(
                    f"⏭️ {name}{model_tag}{route_tag} · test edilmedi · {detail0}"
                )
                continue
            if item.get("ok"):
                if kind == "web":
                    detail = f"{int(item.get('result_count') or 0)} sonuç"
                else:
                    detail = " ".join(str(item.get("detail") or "OK").split())[:80]
                lines.append(
                    f"✅ {name}{model_tag}{route_tag} · {elapsed:.1f} sn · {detail}"
                )
            elif item.get("reachable"):
                finish = str(item.get("finish_reason") or "unknown")
                lines.append(
                    f"⚠️ {name}{model_tag}{route_tag} · HTTP 200, "
                    "API erişilebilir ama görünür metin yok "
                    f"(finish={finish})"
                )
            elif item.get("error_type") == "upstream_busy":
                # Kota değil: uç geçici yüklü (Z.ai 1305). Anahtar sağlam, tekrar
                # denenebilir — kırmızı "bozuk API" satırı yanlış bilgilendirirdi.
                code = f"HTTP {item.get('status_code')}" if item.get("status_code") else "meşgul"
                lines.append(
                    f"🕐 {name}{model_tag}{route_tag} · {code} · geçici uç yükü"
                    + (f" · {detail0}" if detail0 else "")
                )
            else:
                status = item.get("status_code")
                code = f"HTTP {status}" if status else str(item.get("error_type") or "hata")
                detail = detail0[:140]
                lines.append(
                    f"❌ {name}{model_tag}{route_tag} · {code}"
                    + (f" · {detail}" if detail else "")
                )

        skipped = int(data.get("skipped") or 0)
        lines.append(
            f"Özet: yanıt üreten {int(data.get('passed') or 0)}/"
            f"{int(data.get('tested') or 0)} · HTTP 200 {int(data.get('reachable') or 0)}/"
            f"{int(data.get('tested') or 0)}"
            + (f" · denenmedi {skipped}" if skipped else "")
        )
        await self.send_text(chat_id, "\n".join(lines))

    async def _show_provider_status(self, chat_id: int) -> None:
        """Ücretsiz filo durumunu secret göstermeden okunur biçimde sun."""
        try:
            response = await self.wrapper.get("/v1/admin/providers")
        except httpx.HTTPError as exc:
            logger.warning("telegram_provider_status_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Sağlayıcı durumuna ulaşılamadı.")
            return
        if response.status_code != 200:
            await self.send_text(chat_id, f"Sağlayıcı durumu HTTP {response.status_code} döndürdü.")
            return
        try:
            data = response.json()
            providers = data.get("providers") or []
        except (ValueError, AttributeError):
            await self.send_text(chat_id, "Sağlayıcı durum yanıtı okunamadı.")
            return
        lines = ["🌐 Ücretsiz sağlayıcı filosu (hedef fallback: kapalı)"]
        for item in providers:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "?").upper()
            model_id = str(item.get("model") or "").strip()
            model_tag = f" ({model_id})" if model_id else ""
            if not item.get("configured"):
                lines.append(f"• {name}{model_tag}: yapılandırılmadı")
                continue
            if item.get("available"):
                status = "hazır"
            else:
                wait = float(item.get("cooldown_remaining_seconds") or 0.0)
                status = f"cooldown {int(wait + 0.999)} sn" if wait > 0 else "kullanılamıyor"
            attempts = int(item.get("daily_used") or 0)
            cap = item.get("daily_cap")
            quota = f"bugün {attempts}/{cap}" if cap else f"bugün {attempts} (tavan yok)"
            if item.get("daily_exhausted"):
                quota += " · tavan doldu, UTC gece yarısı sıfırlanır"
            successes = int(item.get("successes") or 0)
            failures = int(item.get("failures") or 0)
            lines.append(
                f"• {name}{model_tag}: {status} · {quota} · "
                f"toplam başarı {successes} · toplam hata {failures}"
            )
        if len(lines) == 1:
            lines.append("• Yapılandırılmış sağlayıcı yok.")
        web_info = data.get("web_search")
        if isinstance(web_info, dict):
            web_providers = web_info.get("providers") or []
            if web_info.get("enabled") and isinstance(web_providers, list):
                names = ", ".join(
                    str(p.get("name") or "")
                    for p in web_providers
                    if isinstance(p, dict) and p.get("name")
                )
                lines.append(f"\n🔎 Web arama (/web): aktif ({names})")
            else:
                lines.append("\n🔎 Web arama (/web): kapalı (EXA/TAVILY/SERPER anahtarı yok)")
        await self.send_text(
            chat_id,
            "\n".join(lines),
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "🔄 Yenile", "callback_data": "r:saglayicilar:-"},
                        {"text": "📊 Kullanım", "callback_data": "r:kullanim:-"},
                    ],
                    [
                        {"text": "🏠 Komuta Kartı", "callback_data": "r:depo:-"},
                    ],
                ]
            },
        )

    async def _show_usage_summary(self, chat_id: int) -> None:
        """Günlük API deposu tüketimi ve `/v1/ask` dış istek kotası özeti."""
        try:
            response = await self.wrapper.get("/v1/admin/providers")
        except httpx.HTTPError as exc:
            logger.warning("telegram_usage_summary_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Kullanım özetine ulaşılamadı.")
            return
        if response.status_code != 200:
            await self.send_text(chat_id, f"Kullanım özeti HTTP {response.status_code} döndürdü.")
            return
        try:
            data = response.json()
        except (ValueError, AttributeError):
            await self.send_text(chat_id, "Kullanım yanıtı okunamadı.")
            return
        providers = [p for p in (data.get("providers") or []) if isinstance(p, dict)]
        configured = [p for p in providers if p.get("configured")]
        total_today = sum(int(p.get("daily_used") or 0) for p in configured)
        lines = [
            "📊 API Deposu Günlük Kullanım Özeti (UTC)",
            (
                f"• Aktif LLM yuvası: {len(configured)}/{len(providers)} · "
                f"Bugün toplam deneme: {total_today}"
            ),
        ]
        for p in configured:
            model_id = str(p.get("model") or "-")
            attempts = int(p.get("daily_used") or 0)
            cap = p.get("daily_cap")
            used_txt = f"{attempts}/{cap}" if cap else str(attempts)
            successes = int(p.get("successes") or 0)
            failures = int(p.get("failures") or 0)
            lines.append(
                f"  - {str(p.get('name') or '?').upper()} [{model_id}]: "
                f"bugün {used_txt} · toplam {successes} ok / {failures} hata"
            )
        ask_budget = data.get("ask_budget")
        if isinstance(ask_budget, dict):
            used = int(ask_budget.get("used_today") or 0)
            limit = ask_budget.get("daily_limit")
            max_chars = ask_budget.get("max_prompt_chars")
            chars_today = int(ask_budget.get("chars_today") or 0)
            limit_txt = f"{used}/{limit}" if limit else f"{used} (sınırsız)"
            char_txt = f" · max {max_chars} krk/mesaj" if max_chars else ""
            lines.append(
                f"\n📥 Dış /v1/ask trafiği: {limit_txt} mesaj · {chars_today} karakter{char_txt}"
            )
        web_info = data.get("web_search")
        if isinstance(web_info, dict) and web_info.get("enabled"):
            web_list = [w for w in (web_info.get("providers") or []) if isinstance(w, dict)]
            web_today = sum(int(w.get("daily_attempts") or 0) for w in web_list)
            lines.append(f"🔎 Web arama (/web): bugün {web_today} sorgu")
        await self.send_text(
            chat_id,
            "\n".join(lines),
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "🔄 Yenile", "callback_data": "r:kullanim:-"},
                        {"text": "🌐 Filo Sağlık", "callback_data": "r:saglayicilar:-"},
                    ],
                    [
                        {"text": "🏠 Komuta Kartı", "callback_data": "r:depo:-"},
                    ],
                ]
            },
        )

    async def ping(self, chat_id: int) -> None:
        try:
            response = await self.wrapper.get("/healthz")
        except httpx.HTTPError as exc:
            logger.warning("telegram_wrapper_health_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Wrapper health kontrolüne ulaşılamadı.")
            return
        await self.send_text(
            chat_id,
            f"Wrapper /healthz: HTTP {response.status_code}"
            + (" (hazır değil)" if response.status_code != 200 else " (çalışıyor)"),
        )

    def _history_for_prompt(self, chat_id: int) -> list[dict[str, str]]:
        items = self._history.get(chat_id) or []
        if not items:
            return []
        selected: list[dict[str, str]] = []
        total_chars = 0
        for msg in reversed(items[-_MAX_CHAT_HISTORY_MESSAGES:]):
            msg_len = len(msg.get("content") or "")
            if total_chars + msg_len > _MAX_CHAT_HISTORY_CHARS:
                break
            selected.append(msg)
            total_chars += msg_len
        selected.reverse()
        return selected

    def _record_history(self, chat_id: int, prompt: str, reply: str) -> None:
        if not prompt.strip() or not reply.strip():
            return
        hist = self._history.setdefault(chat_id, [])
        hist.append({"role": "user", "content": prompt[:4000]})
        hist.append({"role": "assistant", "content": reply[:4000]})
        if len(hist) > _MAX_CHAT_HISTORY_MESSAGES:
            del hist[:-_MAX_CHAT_HISTORY_MESSAGES]

    async def ask_wrapper(
        self,
        chat_id: int,
        prompt: str,
        *,
        model: str | None = None,
        system: str | None = None,
        use_history: bool = False,
        user_content: str | list[dict[str, Any]] | None = None,
    ) -> None:
        messages: list[dict[str, Any]] = []
        if system and system.strip():
            messages.append({"role": "system", "content": system.strip()})
        if use_history:
            messages.extend(self._history_for_prompt(chat_id))
        messages.append(
            {
                "role": "user",
                "content": user_content if user_content is not None else prompt,
            }
        )
        payload = {
            "model": model or self.settings.telegram_model,
            "messages": messages,
            "stream": False,
        }
        try:
            response = await self.wrapper.post("/v1/chat/completions", json=payload)
        except httpx.TimeoutException:
            await self.send_text(
                chat_id, "Wrapper yanıtı zaman aşımına uğradı; sonra tekrar deneyin."
            )
            return
        except httpx.HTTPError as exc:
            logger.warning("telegram_wrapper_request_failed", error_type=type(exc).__name__)
            await self.send_text(chat_id, "Wrapper'a ulaşılamadı; bağlantıyı kontrol edin.")
            return

        if response.status_code != 200:
            # Kullanıcıya "upstream_failure" gibi anlamsız bir kod yerine
            # ne olduğunu ve ne yapılacağını tek bakışta söyle.
            code = wrapper_error_code(response)
            await self.send_text(
                chat_id,
                format_failure(response.status_code, code or None),
            )
            return

        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            await self.send_text(chat_id, "Wrapper 200 döndü ama OpenAI yanıtı okunamadı.")
            return
        if not isinstance(content, str):
            await self.send_text(chat_id, "Wrapper metin yerine beklenmeyen içerik döndürdü.")
            return
        if use_history and user_content is None:
            self._record_history(chat_id, prompt, content)
        await self.send_text(chat_id, content)

    async def _handle_read_url_command(self, chat_id: int, arg: str) -> None:
        """`/oku <url> [soru]`: SSRF korumalı web sayfası okuyucu + özet/soru-cevap."""
        tokens = arg.strip().split(maxsplit=1)
        if not tokens or not tokens[0]:
            await self.send_text(
                chat_id,
                "Kullanım: /oku <https://adres> [isteğe bağlı soru]\n"
                "Örnek: /oku https://github.com/fastapi/fastapi Ana yenilikler neler?",
            )
            return
        url = tokens[0].strip()
        question = (
            tokens[1].strip()
            if len(tokens) > 1 and tokens[1].strip()
            else "Bu sayfanın ana fikrini ve önemli noktalarını kısa, net Türkçe maddelerle özetle."
        )
        try:
            page = await fetch_url_text(url)
        except UrlReadError as exc:
            await self.send_text(chat_id, f"⚠️ Sayfa okunamadı: {exc}")
            return

        header = f"Başlık: {page.title}\n" if page.title else ""
        trunc = "\n[Not: uzun sayfa kısaltıldı]" if page.truncated else ""
        prompt = (
            f"Kaynak URL: {page.url}\n{header}\n"
            f"İstek: {question}\n\n"
            f"--- SAYFA İÇERİĞİ ---\n{page.text}{trunc}"
        )
        await self.ask_wrapper(
            chat_id,
            prompt,
            model="deep" if len(page.text) > 6000 else "fast",
            system=(
                "Yalnız aşağıda verilen sayfa içeriğine dayanarak yanıt ver; "
                "sayfada olmayan bilgi uydurma."
            ),
        )

    async def _handle_notes_command(self, chat_id: int, arg: str) -> None:
        """`/not`: kişisel bilgi/not kasası yönetimi ve notlar üzerinden soru-cevap."""
        tokens = arg.strip().split(maxsplit=1)
        sub = tokens[0].lower() if tokens else "liste"
        rest = tokens[1].strip() if len(tokens) > 1 else ""

        if sub in {"liste", "list"}:
            notes = self.notes.list_notes(chat_id)
            notes_markup = {
                "inline_keyboard": [
                    [
                        {"text": "🔄 Yenile", "callback_data": "r:not:-"},
                        {"text": "🏠 Komuta Kartı", "callback_data": "r:depo:-"},
                    ]
                ]
            }
            if not notes:
                await self.send_text(
                    chat_id,
                    "📒 Henüz kayıtlı not yok.\n"
                    "Komutlar: /not ekle <metin> · /not ara <kelime> · "
                    "/not sor <soru> · /not sil <no|hepsi>",
                    reply_markup=notes_markup,
                )
                return
            lines = [f"📒 Kişisel Not Kasası ({len(notes)} kayıt):"]
            for idx, item in enumerate(notes, start=1):
                lines.append(f"{idx}. {item.text} ({item.created_at})")
            lines.append(
                "\nKomutlar: /not ekle <metin> · /not ara <kelime> · "
                "/not sor <soru> · /not sil <no|hepsi>"
            )
            await self.send_text(chat_id, "\n".join(lines), reply_markup=notes_markup)
            return

        if sub in {"ekle", "add"}:
            ok, msg = self.notes.add_note(chat_id, rest)
            if ok:
                count = len(self.notes.list_notes(chat_id))
                await self.send_text(
                    chat_id, f"📝 Not kaydedildi (#{count}): {msg}"
                )
            else:
                await self.send_text(chat_id, msg)
            return

        if sub in {"ara", "search", "bul"}:
            matches = self.notes.search_notes(chat_id, rest)
            if not matches:
                await self.send_text(chat_id, "🔎 Eşleşen not bulunamadı.")
                return
            lines = [f"🔎 Bulunan notlar ({len(matches)}):"]
            for idx, item in matches[:15]:
                lines.append(f"{idx}. {item.text}")
            await self.send_text(chat_id, "\n".join(lines))
            return

        if sub in {"sor", "ask"}:
            if not rest:
                await self.send_text(chat_id, "Kullanım: /not sor <sorunuz>")
                return
            context = self.notes.build_qa_context(chat_id)
            if not context:
                await self.send_text(
                    chat_id, "Önce /not ekle <metin> ile en az bir not ekleyin."
                )
                return
            prompt = f"Soru: {rest}\n\n--- KAYITLI NOTLARIM ---\n{context}"
            await self.ask_wrapper(
                chat_id,
                prompt,
                model="fast",
                system=(
                    "Yalnız kullanıcının aşağıda verdiği kayıtlı notlara dayanarak "
                    "kısa ve net yanıt ver; notlarda yoksa açıkça belirt."
                ),
            )
            return

        if sub in {"sil", "del", "remove"}:
            _ok, msg = self.notes.remove_note(chat_id, rest)
            await self.send_text(chat_id, msg)
            return

        # `/not <doğrudan metin>` yazılırsa hızlıca not ekle
        ok, msg = self.notes.add_note(chat_id, arg)
        if ok:
            count = len(self.notes.list_notes(chat_id))
            await self.send_text(chat_id, f"📝 Not kaydedildi (#{count}): {msg}")
        else:
            await self.send_text(chat_id, msg)

    async def _handle_briefing_command(self, chat_id: int, arg: str) -> None:
        """`/takip`: sabah/akşam otomatik `/web` brifingi yönetimi."""
        tokens = arg.strip().split(maxsplit=1)
        sub = tokens[0].lower() if tokens else "liste"
        rest = tokens[1].strip() if len(tokens) > 1 else ""

        if sub in {"liste", "list", "durum"}:
            cfg = self.briefings.get(chat_id)
            times_txt = ", ".join(cfg.times) if cfg.times else "kapalı"
            lines = [
                f"🗞️ Otomatik /web Brifingi (TR saati: {times_txt})",
            ]
            if not cfg.topics:
                lines.append("• Henüz takip konusu yok.")
            else:
                for idx, topic in enumerate(cfg.topics, start=1):
                    lines.append(f"{idx}. {topic}")
            lines.append(
                "\nKomutlar: /takip ekle <konu> · /takip sil <no|hepsi> · "
                "/takip saat 09:00,20:00 · /takip simdi"
            )
            await self.send_text(
                chat_id,
                "\n".join(lines),
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "⚡ Şimdi Brifing", "callback_data": "r:takip_simdi:-"},
                            {"text": "🔄 Yenile", "callback_data": "r:takip:-"},
                        ],
                        [
                            {"text": "🏠 Komuta Kartı", "callback_data": "r:depo:-"},
                        ],
                    ]
                },
            )
            return

        if sub in {"ekle", "add"}:
            ok, msg = self.briefings.add_topic(chat_id, rest)
            if ok:
                cfg = self.briefings.get(chat_id)
                times_txt = ", ".join(cfg.times) if cfg.times else "kapalı"
                await self.send_text(
                    chat_id,
                    f"✅ Takip konusu eklendi: {msg}\n"
                    f"Toplam: {len(cfg.topics)} · Saatler (TR): {times_txt}",
                )
            else:
                await self.send_text(chat_id, msg)
            return

        if sub in {"sil", "kaldir", "kaldır", "del", "remove"}:
            _ok, msg = self.briefings.remove_topic(chat_id, rest)
            await self.send_text(chat_id, msg)
            return

        if sub in {"saat", "saatler", "zaman", "time"}:
            if not rest:
                await self.send_text(
                    chat_id,
                    "Kullanım: /takip saat 09:00,20:00 veya /takip saat kapali",
                )
                return
            try:
                parsed = self.briefings.set_times(chat_id, rest)
            except ValueError as exc:
                await self.send_text(chat_id, str(exc))
                return
            if parsed:
                await self.send_text(
                    chat_id, f"⏰ Brifing saatleri (TR) güncellendi: {', '.join(parsed)}"
                )
            else:
                await self.send_text(chat_id, "⏸️ Otomatik brifing zamanlaması kapatıldı.")
            return

        if sub in {"simdi", "şimdi", "calistir", "çalıştır", "now"}:
            cfg = self.briefings.get(chat_id)
            if not cfg.topics:
                await self.send_text(
                    chat_id,
                    "Önce /takip ekle <konu> ile en az bir konu ekleyin.",
                )
                return
            prompt = self.briefings.build_briefing_prompt(cfg.topics, label="Anlık")
            await self.ask_wrapper(chat_id, prompt, model="web")
            return

        # Kullanıcı `/takip <konu>` gibi kısaca yazdıysa doğrudan ekleme say.
        ok, msg = self.briefings.add_topic(chat_id, arg)
        if ok:
            await self.send_text(chat_id, f"✅ Takip konusu eklendi: {msg}")
        else:
            await self.send_text(chat_id, msg)

    async def maybe_run_due_briefings(self, now: datetime | None = None) -> int:
        """Zamanı gelen otomatik `/web` brifinglerini çalıştırır."""
        due = self.briefings.due_chats(now=now)
        sent_count = 0
        for chat_id, hhmm, topics in due:
            if not self._chat_allowed(chat_id):
                continue
            prompt = self.briefings.build_briefing_prompt(topics, label=f"{hhmm} TR")
            await self.ask_wrapper(chat_id, prompt, model="web")
            sent_count += 1
        return sent_count

    async def configure_polling(self) -> None:
        """Webhook çakışmasını kaldır ve güvenli komut menüsünü Telegram'a yaz."""
        webhook = await self.telegram.post(
            f"{self.telegram_api_url}/deleteWebhook",
            json={"drop_pending_updates": False},
        )
        try:
            webhook_data = webhook.json()
        except ValueError as exc:
            raise RuntimeError("Telegram deleteWebhook response is not JSON") from exc
        if webhook.status_code >= 400 or not isinstance(webhook_data, dict) or not webhook_data.get(
            "ok"
        ):
            raise RuntimeError("Telegram webhook could not be disabled")

        menu = await self.telegram.post(
            f"{self.telegram_api_url}/setMyCommands",
            json={"commands": list(_TELEGRAM_COMMAND_MENU)},
        )
        try:
            menu_data = menu.json()
        except ValueError:
            menu_data = None
        if menu.status_code >= 400 or not isinstance(menu_data, dict) or not menu_data.get("ok"):
            # Menü yardımcıdır; başarısızlığı mesaj alımını durdurmamalı.
            logger.warning("telegram_command_menu_rejected", status_code=menu.status_code)
        else:
            logger.info("telegram_command_menu_configured", commands=len(_TELEGRAM_COMMAND_MENU))

    async def poll_once(self, offset: int | None) -> int | None:
        payload: dict[str, Any] = {
            "timeout": self.settings.telegram_poll_timeout,
            # Butonlar (inline keyboard) `callback_query` güncellemesiyle gelir;
            # listede olmazsa Telegram bu güncellemeleri hiç göndermez.
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        response = await self.telegram.post(
            f"{self.telegram_api_url}/getUpdates", json=payload
        )
        if response.status_code == 409:
            # Aynı token'la ikinci bir bot örneği getUpdates'i alıyor. En sık
            # neden: ayrı Telegram worker servisi (Dockerfile.telegram) **ve**
            # gömülü bot aynı token'ı kullanıyor. İkisi de "başarıyla" çalışır
            # gibi görünür ama komutlar rastgele birine gider; bu yüzden ayrı
            # adla, saniyede bir log basmadan uyarılır.
            logger.warning(
                "telegram_poll_conflict",
                detail=(
                    "This bot token is already polled by another process "
                    "(409). Disable the embedded bot or the separate "
                    "Dockerfile.telegram worker; only one may run."
                ),
            )
            raise RuntimeError("Telegram getUpdates conflict (another poller)")
        if response.status_code >= 400:
            logger.warning("telegram_poll_rejected", status_code=response.status_code)
            raise RuntimeError("Telegram getUpdates rejected")
        data = response.json()
        if not isinstance(data, dict) or not data.get("ok"):
            logger.warning("telegram_poll_api_error")
            raise RuntimeError("Telegram getUpdates API error")
        updates = data.get("result") or []
        if not isinstance(updates, list):
            return offset
        for update in updates:
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                offset = update_id + 1
            message = update.get("message")
            if isinstance(message, dict):
                try:
                    await self.handle_message(message)
                except Exception as exc:  # bir mesaj polling döngüsünü öldürmesin
                    logger.warning("telegram_message_failed", error_type=type(exc).__name__)
            callback = update.get("callback_query")
            if isinstance(callback, dict):
                try:
                    await self.handle_callback_query(callback)
                except Exception as exc:
                    logger.warning(
                        "telegram_callback_failed", error_type=type(exc).__name__
                    )
        return offset

    async def run(self) -> None:
        offset: int | None = None
        while True:
            try:
                await self.configure_polling()
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "telegram_configuration_retry", error_type=type(exc).__name__
                )
                await asyncio.sleep(5)
        logger.info(
            "telegram_bot_started",
            model=self.settings.telegram_model,
            allowlist_configured=bool(self.settings.allowed_chat_ids),
            transport="long_polling",
        )
        # Yan menüdeki komut listesini kaydet: kullanıcı ezberlemek zorunda kalmasın.
        await self.sync_command_menu()
        conflict_wait = 0.0
        while True:
            try:
                offset = await self.poll_once(offset)
                conflict_wait = 0.0
                await self.maybe_run_due_briefings()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # httpx hata metni token içeren Telegram URL'sini taşıyabilir;
                # yalnız sınıf adını logla.
                if "conflict" in str(exc):
                    # Token başka bir süreçte: saniyede bir denemek 409 log'unu
                    # doldurur. Ayrı olay adıyla, artan bekleme ile devam et.
                    conflict_wait = min(60.0, max(10.0, conflict_wait * 2))
                    await asyncio.sleep(conflict_wait)
                    continue
                logger.warning("telegram_poll_failed", error_type=type(exc).__name__)
                await asyncio.sleep(5)


async def run_from_settings(settings: TelegramSettings) -> None:
    timeout = httpx.Timeout(settings.telegram_request_timeout, connect=10.0)
    async with (
        httpx.AsyncClient(
            base_url=settings.wrapper_base_url,
            headers={
                "Authorization": f"Bearer {settings.wrapper_api_key.strip()}",
                # Kaynağın loglarda görünmesi için (yetki vermez).
                "x-apiwrapper-source": "telegram",
            },
            timeout=timeout,
        ) as wrapper,
        httpx.AsyncClient(timeout=timeout) as telegram,
    ):
        await TelegramBot(settings, telegram, wrapper).run()


def main() -> None:
    configure_logging("INFO", True)
    try:
        settings = TelegramSettings()
    except ValueError:
        raise SystemExit("Telegram ayarları geçersiz; env değerlerini kontrol edin.") from None
    missing = settings.missing_secrets()
    if missing:
        raise SystemExit("Eksik Telegram env: " + ", ".join(missing))
    try:
        asyncio.run(run_from_settings(settings))
    except KeyboardInterrupt:
        logger.info("telegram_bot_stopped")


if __name__ == "__main__":
    main()
