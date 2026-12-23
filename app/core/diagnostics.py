"""İnsan diline çevrilmiş arıza açıklamaları.

API cevapları OpenAI uyumluluğu için İngilizce kalır; **operatöre** dönen yüzeyler
(Telegram botu, `/v1/ask` arıza bildirimleri, log `hint` alanları) ise "ne oldu" ve
"ne yapmalıyım" sorusunu tek satırda yanıtlamalıdır. Bu modül tek doğruluk
kaynağıdır: aynı kod her yerde aynı cümleyle anlatılır.

Kurallar:
* Metinler kısa ve eyleme dönük; spam'e dönüşmemesi için bildirim katmanı
  tekrar sıklığını ayrıca sınırlar.
* Hiçbir metin gizli değer (cookie/token/URL kimliği) içermez.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FailureHint:
    """Bir arıza kodunun operatör diliyle karşılığı."""

    title: str
    action: str
    #: "critical" → elle müdahale gerekir, "warning" → bekle/kendiliğinden geçer.
    severity: str = "warning"


#: Kod → açıklama. Anahtarlar `app/core/errors.py` ve `_translate` çıktılarıyla
#: birebir aynıdır; eşleşmeyen kodlar için `explain_failure` durum koduna düşer.
_HINTS: dict[str, FailureHint] = {
    "upstream_quota_reached": FailureHint(
        title="Sağlayıcı bu yuvayı geçici olarak kilitledi (kota penceresi doldu).",
        action=(
            "Retry-After süresi dolana kadar bekleyin; filo sıradaki sağlıklı "
            "yuvaya geçer. /v1/admin/providers hangi yuvanın dinlendiğini gösterir. "
            "Israrla denemek kilidi uzatır."
        ),
    ),
    "upstream_rate_limited": FailureHint(
        title="Sağlayıcı isteği geçici olarak yavaşlattı (HTTP 429).",
        action=(
            "Bekleyin; filo otomatik olarak başka yuvaya geçer. Kalıcıysa ilgili "
            "sağlayıcının ücretsiz katman tavanını panelden doğrulayıp "
            "*_RPM_PER_SLOT değerini düşürün."
        ),
    ),
    "upstream_unavailable": FailureHint(
        title="Filo geçici olarak kullanılamıyor.",
        action=(
            "Kısa süre bekleyin. Kalıcıysa /v1/admin/providers ve Telegram "
            "/saglayicilar ile yuvaların durumunu, ardından "
            "/v1/admin/providers/test ile canlı erişimi kontrol edin."
        ),
    ),
    "upstream_timeout": FailureHint(
        title="Sağlayıcı süresinde cevap vermedi (zaman aşımı).",
        action=(
            "Ölçümde geçiciydi: 2 saate kadar bekleyin. Sürekli olursa "
            "FLEET_TIMEOUT_SECONDS ve ASK_REQUEST_TIMEOUT_SECONDS değerlerini, "
            "live tail'de sağlayıcı hata satırlarını gözden geçirin."
        ),
    ),
    "upstream_failure": FailureHint(
        title="Filo isteği tamamlayamadı (sağlayıcı hatası).",
        action=(
            "/v1/admin/providers/test ile yuvaları tek tek canlı doğrulayın; "
            "anahtar değişmişse Render Environment'ı, model kapanmışsa "
            "app/core/config.py dosyasını güncelleyin."
        ),
    ),
    "client_closed_request": FailureHint(
        title="İstemci cevabı beklemeden bağlantıyı kapattı (HTTP 499).",
        action=(
            "Cevap kimseye ulaşmadı; istek sağlayıcıya gitmeden iptal edildiyse "
            "filonun sağlığıyla ilgisi yoktur. İstemci zaman aşımını artırın."
        ),
    ),
    "empty_response": FailureHint(
        title="Sağlayıcı boş cevap döndürdü.",
        action=(
            "Tek seferlikse yok sayın. Tekrarlıyorsa app/core/config.py "
            "içindeki model adını doğrulayın; reasoning modelleri düşük "
            "max_tokens ile metin üretmeden kesilebilir."
        ),
    ),
    "invalid_api_key": FailureHint(
        title="API anahtarı reddedildi (401).",
        action=(
            "Telegram botundaki WRAPPER_API_KEY ile servisteki API_KEYS aynı mı? "
            "Anahtar değiştiyse botu yeniden başlatın."
        ),
        severity="critical",
    ),
    "missing_api_key": FailureHint(
        title="İstekte API anahtarı yok (401).",
        action="Authorization: Bearer <API_KEYS> başlığını ekleyin.",
        severity="critical",
    ),
    "rate_limit_exceeded": FailureHint(
        title="Yerel hız sınırı aşıldı (429).",
        action=(
            "RATE_LIMIT_RPM / RATE_LIMIT_BURST değerlerini artırın ya da istek "
            "sıklığını düşürün."
        ),
    ),
    "invalid_request": FailureHint(
        title="İstek gövdesi geçersiz (400).",
        action=(
            "Gövdeyi uç noktanın beklediği biçime getirin; neyin eksik ya da hatalı "
            "olduğu sunucunun cevabında yazar."
        ),
    ),
    "model_not_found": FailureHint(
        title="İstenen model tanımlı değil (404).",
        action="config/models.yaml içindeki id/alias değerlerini kontrol edin.",
        severity="critical",
    ),
    "payload_too_large": FailureHint(
        title="İstek gövdesi/prompt çok büyük (413).",
        action="MAX_BODY_BYTES, MAX_MESSAGES ve MAX_PROMPT_CHARS sınırlarını gözden geçirin.",
    ),
    "internal_error": FailureHint(
        title="Wrapper içinde beklenmeyen hata (500).",
        action="Live tail'de aynı request_id ile unhandled_exception satırına bakın.",
        severity="critical",
    ),
}

#: Yalnızca durum kodundan çıkarılabilen yedekler.
_STATUS_HINTS: dict[int, FailureHint] = {
    401: FailureHint(
        title="Kimlik doğrulanamadı (HTTP 401).",
        action=(
            "İstemcinin gönderdiği Authorization başlığını ve API_KEYS/"
            "ASK_API_KEYS değerlerini kontrol edin."
        ),
        severity="critical",
    ),
    403: FailureHint(
        title="Erişim reddedildi (HTTP 403).",
        action="Hesabın bu modele/uç noktaya yetkisi var mı kontrol edin.",
        severity="critical",
    ),
    404: FailureHint(
        title="Uç nokta bulunamadı (HTTP 404).",
        action="Yol ve model tanımlarını kontrol edin.",
        severity="critical",
    ),
    429: FailureHint(
        title="Hız/kota sınırı (HTTP 429).",
        action="Retry-After süresi kadar bekleyin.",
    ),
    502: FailureHint(
        title="Filo isteği başarısız (HTTP 502).",
        action="Sağlayıcı cevabını live tail'den ve /v1/admin/providers/test ile kontrol edin.",
    ),
    503: FailureHint(
        title="Servis geçici olarak hizmet veremiyor (HTTP 503).",
        action="Kısa süre sonra tekrar deneyin.",
    ),
    504: FailureHint(
        title="Filo zaman aşımı (HTTP 504).",
        action="FLEET_TIMEOUT_SECONDS değerini ve sağlayıcı gecikmesini kontrol edin.",
    ),
}

_FALLBACK = FailureHint(
    title="Beklenmeyen bir arıza oluştu.",
    action="Live tail'de aynı request_id ile ilgili log satırlarına bakın.",
)


def explain_failure(status_code: int | None, code: str | None = None) -> FailureHint:
    """Arıza kodunu (yoksa HTTP durumunu) operatör diline çevirir."""
    if code:
        hint = _HINTS.get(code.strip())
        if hint is not None:
            return hint
    if status_code is not None:
        hint = _STATUS_HINTS.get(int(status_code))
        if hint is not None:
            return hint
    return _FALLBACK


def format_failure(status_code: int | None, code: str | None, *, action: bool = True) -> str:
    """Telegram'da tek bakışta okunacak iki satırlık özet üretir."""
    hint = explain_failure(status_code, code)
    head = f"{hint.title}"
    if code:
        head += f" [{code}]"
    if not action:
        return head
    return f"{head}\n→ {hint.action}"
