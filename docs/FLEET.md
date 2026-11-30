# Ücretsiz Sağlayıcı Filosu (Faz 1)

> Durum: Kod iskeleti hazır; varsayılan kapalıdır. Canlı anahtar/model adları
> girilip gerçek sağlayıcılara karşı doğrulanmadan açılmamalıdır.

## Amaç

Normal sohbet, `/v1/ask` ve Telegram trafiğini sırasıyla Groq, NVIDIA ve
Cloudflare'a aktarır. Bir sağlayıcı ilk metin parçasından önce `401`, `429`, ağ
hatası veya `5xx` verirse sıradaki sağlayıcı denenir. Hepsi tükenirse istek hata
alır; hedef siteye kesinlikle düşmez.

Yalnız açık Agent trafiği hedef web LLM'de kalır. Otopilotun Max tarafı filoya
gider; hedef keepalive'ları kapatılır. Dış API yolu ve OpenAI istek/yanıt biçimi
değişmez.

## Ortam değişkenleri

```env
TARGET_AGENT_ONLY=true
FLEET_ENABLED=true
PROVIDER_ORDER=groq,nvidia,cloudflare
FLEET_TIMEOUT_SECONDS=300

GROQ_API_KEY=...
GROQ_MODEL=...

NVIDIA_API_KEY=...
NVIDIA_MODEL=...

CLOUDFLARE_API_KEY=...
CLOUDFLARE_ACCOUNT_ID=...
CLOUDFLARE_MODEL=...
```

Base URL'ler `.env.example` içindeki varsayılanlarda bulunur ve gerekirse
`*_BASE_URL` ile değiştirilebilir. Bir sağlayıcının anahtarı veya modeli boşsa o
sağlayıcı sıradan sessizce çıkarılır. Hiç dış sağlayıcı yapılandırılmadıysa
mevcut hedef-site davranışı korunur.

## Güvenlik ve failover kuralları

- API anahtarları yalnız ortam değişkeninden okunur; hata yanıtına veya loga
  yazılmaz.
- Failover yalnız istemciye henüz metin gitmediyse yapılır. Kısmi iki yanıt
  birbirine karıştırılmaz.
- Kalıcı istek hataları (`400`, `403`, `404` vb.) başka sağlayıcıda tekrarlanmaz.
- `401`, `429`, ağ hataları ve `5xx` geçici kabul edilir.
- `Retry-After` son hata istemciye dönerse korunur.
- `target`, `PROVIDER_ORDER` içine yanlışlıkla yazılsa bile filo yönlendiricisi
  tarafından yok sayılır; hedef-site fallback yolu yoktur.
- Filo kapalı/boşsa normal API, Telegram ve `/v1/ask` açık `503` alır; hedef
  hesap kullanılmaz.
- Hedef sitenin Agent wire contract'ı değiştirilmemiştir.

## Canlıya alma

1. Faz 0 listesinden gerçek hesap limitlerini ve geçerli model adlarını doğrula.
2. Anahtarları Render secret olarak ekle; repoya veya belgeye yazma.
3. Önce yalnız bir dış sağlayıcıyla aç.
4. Basit non-stream, stream, Telegram ve `/v1/ask` isteğini doğrula.
5. Sağlayıcıda bilinçli `429` üretip isteğin hedef siteye düşmeden hata aldığını doğrula.
6. Sonra kalan iki sağlayıcıyı `PROVIDER_ORDER` listesine ekle.

Render Blueprint ana hedef `UPSTREAM_CURL` ve reCAPTCHA değişkenlerini artık
istemez. Agent cURL'ü gerektiğinde Telegram `/agent_curl` akışından verilir.
Provider secret/model değişiklikleri yine restart üretir; toplu uygulanmalıdır.

## Test

```bash
pytest -q tests/test_fleet_providers.py
ruff check app tests scripts
mypy app
```

MockTransport testleri OpenAI SSE dönüşümünü, model eşlemesini, `429`
sınıflandırmasını, sağlayıcılar arası geçişi ve hedef-site son yedeğini kapsar.
