# Ücretsiz Sağlayıcı Filosu

Normal OpenAI API, `/v1/ask`, Telegram ve otopilot Max yalnız ücretsiz API
filosuna gider. Hedef web-site fallback'i yoktur. Agent, ayrı
`app/autopilot/agent_client.py` taşımasını ve mevcut wire contract'ını korur.

## Sıra ve yuvalar

Varsayılan sıra:

```env
PROVIDER_ORDER=groq-1,nvidia-1,cloudflare-1,gemini-1,groq-2,nvidia-2,cloudflare-2,gemini-2
```

Her yuva ayrı hesap/API anahtarıdır. İstek başlangıcı yuvalar arasında round-robin
döner. `401/403` 300 saniye, diğer geçici hata en az 30 saniye; `429` varsa
`Retry-After` kadar cooldown uygular. Failover yalnız istemciye ilk görünür metin
gitmeden yapılır; kısmi iki yanıt asla birleştirilmez. Sekiz yuva da beklemedeyse
503 ve en erken tekrar süresi döner.

`FLEET_RPM_PER_SLOT=20`, sağlayıcıların modele ve hesap türüne göre değişen canlı
limitleri panelden doğrulanana dek muhafazakâr süreç-içi sınırdır. Günlük sayaçlar
00:00 UTC'de sıfırlanır. `/v1/admin/providers`, Telegram `/saglayicilar` ve
metrikler yuva durumunu gösterir. Sayaç/cooldown bellektedir; tek Uvicorn worker
kullanılması bu nedenle kasıtlıdır.

## Ortam değişkenleri

```env
TARGET_AGENT_ONLY=true
FLEET_ENABLED=true
GROQ_API_KEY=...
GROQ_API_KEY_2=...
GROQ_MODEL=...
NVIDIA_API_KEY=...
NVIDIA_API_KEY_2=...
NVIDIA_MODEL=...
CLOUDFLARE_API_KEY=...
CLOUDFLARE_ACCOUNT_ID=...
CLOUDFLARE_API_KEY_2=...
CLOUDFLARE_ACCOUNT_ID_2=...
CLOUDFLARE_MODEL=...
GEMINI_API_KEY=...
GEMINI_API_KEY_2=...
GEMINI_MODEL=...
```

Önerilen dengeli model seti, aynı modeli dört kez çoğaltmak yerine farklı güçlü
yönleri birleştirir:

```env
GROQ_MODEL=openai/gpt-oss-120b
NVIDIA_MODEL=meta/llama-3.3-70b-instruct
CLOUDFLARE_MODEL=@cf/zai-org/glm-4.7-flash
GEMINI_MODEL=gemini-3.8-flash
```

Ortak 8.192 çıktı-token ve 240.000 karakter prompt zarfı, model sınırı
farklarının failover sırasında 400 üretmesini önler. Sağlayıcı kendi tavanını
daha düşük tutuyorsa (NVIDIA NIM: `max_tokens` 1..4096) gerçek tavan ikisinin
küçüğüdür — `output_cap()`. Model kimlikleri, bağlam/çıktı sınırları ve ücretsiz
katman kotaları: [`MODELS.md`](MODELS.md). Provider başına kod
varsayılanları Groq 10, NVIDIA 5, Cloudflare 10, Gemini 5 RPM'dir; bilinmeyen
sağlayıcı fallback'i 20 RPM'dir. Bunlar Render Environment'a ayrıca girilmez.

Anahtar veya model boşsa ilgili yuva kurulmaz. Cloudflare'da key ve Account ID
aynı hesaba ait olmalıdır. Gemini kotası API key'den çok Google Cloud projesi ve
model bazında uygulanabildiğinden ikinci key bağımsız projeye ait değilse ek kota
sağlamayabilir. Hiç yuva yoksa readiness ve istek 503 verir; hedefe
düşmez.

## Hata matrisi

- `400/404/422` gibi kalıcı istek/model hatası: istemciye doğrudan hata; aynı
  bozuk istek diğer provider'larda kota tüketmez.
- `401/403`: anahtar/izin hatası, yuva cooldown'a alınır ve sonraki yuva denenir.
- `408/409/425/429`, `5xx`, bağlantı/okuma/yazma/protokol hatası: sonraki yuva.
- Bozuk JSON/SSE veya metinsiz bitiş: ilk metinden önceyse sonraki yuva.
- İlk metinden sonraki timeout/bozuk stream: failover yok; karışık cevap önlenir.
- Tüm yuvalar kapalı/eksik: açık 503; hedef-site fallback'i hiçbir koşulda yok.

## Canlı doğrulama

Secret'ların bulunduğu Render Shell'de, her yapılandırılmış yuvayı tek tek küçük
bir gerçek istekle sınayın:

```bash
python scripts/verify_fleet.py
```

Bağımlılık ağacını yeniden üretmek için:

```bash
python scripts/generate_architecture.py
```

Merkez artefakt `architecture.svg`, kaynak ağ `architecture.dot` dosyasıdır.
Referans araç: [pydeps](https://github.com/thebjorn/pydeps).
