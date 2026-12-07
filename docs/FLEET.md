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

Önerilen dengeli model seti (1. ve 2. hesaplar farklı veya aynı modelle çalıştırılabilir):

```env
GROQ_MODEL=openai/gpt-oss-120b
GROQ_MODEL_2=openai/gpt-oss-20b
NVIDIA_MODEL=nvidia/llama-3.3-nemotron-super-49b-v1
NVIDIA_MODEL_2=nvidia/llama-3.3-nemotron-super-49b-v1
CLOUDFLARE_MODEL=@cf/zai-org/glm-4.7-flash
CLOUDFLARE_MODEL_2=@cf/meta/llama-3.3-70b-instruct-fp8-fast
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_MODEL_2=gemini-3.5-flash-lite
# Opsiyonel 5. sağlayıcı (OpenRouter :free):
OPENROUTER_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free
OPENROUTER_MODEL_2=google/gemma-4-31b-it:free
```

Canlı haber/durum araması (`model="web"` ve Telegram `/web <soru>`):

```env
EXA_API_KEY=...
EXA_API_KEY_2=...
TAVILY_API_KEY=...
TAVILY_API_KEY_2=...
SERPER_API_KEY=...
```

Dış sistem `/v1/ask` kota/karakter koruması (varsayılan `0` = kapalı):

```env
ASK_DAILY_LIMIT=15
ASK_MAX_PROMPT_CHARS=7500
ASK_MAX_OUTPUT_TOKENS=1500
```

Ek yetenekler:
- Görev-bazlı sanal modeller (`config/models.yaml`): `fleet` (dengeli), `web` (canlı arama), `fast` (`/hizli`), `deep` (`/derin`), `code` (`/kod`), `vision` (multimodal `image_url` / Telegram fotoğraf analizi).
- `POST /v1/audio/transcriptions`: Groq Whisper (`whisper-large-v3-turbo`, `groq-1` → `groq-2` failover); Telegram sesli notları otomatik yazıya dökülüp özetlenir.
- Telegram komuta merkezi: `/depo` canlı komuta kartı (inline butonlar), son 6 tur kayan sohbet hafızası (`/yeni` ile sıfırlama), `/kisalt`, `/cevir`, `/hizli`, `/derin`, `/kod`, `/oku <url>`, `/not`, `/takip`, `/web`, `/kullanim`, fotoğraf ve `.txt/.log/.md/.csv` analizi.
- Kalıcılık: `AUTOPILOT_STATE_DIR` tanımlıysa `/v1/ask` günlük kotası (`ask_budget.json`), `/takip` (`briefings.json`) ve `/not` (`notes.json`) restart sonrası korunur.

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

Telegram botunda deploy edilmiş sürümden, tüm yapılandırılmış LLM ve web arama
yuvalarını sırayla küçük gerçek isteklerle sınayın:

```text
/testapi          # tüm LLM + web yuvaları
/testapi llm      # tüm LLM yuvaları (iki key/slot dahil)
/testapi web      # tüm web arama yuvaları
/testapi groq-1   # tek yuva
/testapi groq 2   # aynı şekilde ikinci yuva
/testapi exa-2    # tek web arama yuvası
```

Her yuva doğrudan sınanır; başka bir sağlayıcının failover ile cevap vermesi
başarılı test gibi gösterilmez. LLM testinde yapılandırılmış tüm key yuvaları,
`PROVIDER_ORDER` dışında kalsalar bile yoklanır; `aktif filoda değil` etiketi bu
yuvanın normal trafiğe dahil olmadığını belirtir. Her yapılandırılmış LLM yuvası
için küçük bir chat çağrısı, her web yuvası için bir arama isteği gönderilir ve
ilgili kota kullanılır. LLM yoklaması reasoning modellerin görünür yanıt üretebilmesi için
128 token sınırındadır. HTTP 200 gelip metin yoksa API erişimi ile yanıt üretimi
ayrı gösterilir (⚠️); bu durum tek başına model yuvasının kapalı olduğu anlamına
gelmez. API anahtarları yalnızca mevcut environment ayarlarından okunur;
Telegram'a anahtar gönderilmez. Komut `/v1/admin/providers/test` yönetim ucunu
kullandığından Telegram'ın kullandığı `WRAPPER_API_KEY` yetkisi gerekir.

Shell'de doğrulama gerekiyorsa:

```bash
python scripts/verify_fleet.py
```

Bağımlılık ağacını yeniden üretmek için:

```bash
python scripts/generate_architecture.py
```

Merkez artefakt `architecture.svg`, kaynak ağ `architecture.dot` dosyasıdır.
Referans araç: [pydeps](https://github.com/thebjorn/pydeps).
