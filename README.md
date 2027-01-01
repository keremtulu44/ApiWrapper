# ApiWrapper

Ücretsiz LLM sağlayıcılarını (Groq, NVIDIA NIM, Cloudflare Workers AI, Gemini,
OpenRouter, Z.ai, Requesty, Cohere, Kilo, Pollinations) tek bir **OpenAI uyumlu**
REST API arkasında toplayan FastAPI servisi.
OpenAI SDK, LangChain, Open WebUI, Cursor, Continue gibi istemciler `base_url` ve
`api_key` değiştirerek çalışır.

```
İstemci ──(OpenAI şeması)──▶ ApiWrapper ──(OpenAI şeması)──▶ Groq / NVIDIA / Cloudflare / Gemini / OpenRouter / Z.ai / Requesty / Cohere / Kilo / Pollinations
        ◀──(SSE chat.completion.chunk)──            ◀──(SSE)──
```

Filo, sağlayıcı başına bir-iki **hesap yuvası** (17 yuva; tek tanım
`app/providers/__init__.py: FLEET_SLOTS`) ve `round_robin_with_cooldown` ile çalışır: bir yuva 429/5xx verirse soğumaya alınır, istek **ilk bayttan önce**
sıradaki sağlıklı yuvaya devredilir. Ayrıca canlı web arama (`model=web`) ve Groq
Whisper ile ses çözümleme vardır.

> **Kapsam notu.** Hedef Web LLM oturumu, cURL/çerez içe aktarma, reCAPTCHA
> sağlayıcıları, hesap havuzu/kuyruk ve otopilot **bu sürümde yoktur**; ilgili
> kod, ayar ve belgeler kaldırıldı. Tarihsel kayıtlar `docs/archive/` altında
> duruyor ama anlattıkları ayarlar artık okunmaz.

## Belgeler

| Belge | İçerik |
|---|---|
| [`docs/INDEX.md`](docs/INDEX.md) | Doküman rehberi ve tek doğruluk kaynakları |
| [`docs/FLEET.md`](docs/FLEET.md) | Yuva sırası, cooldown, RPM, failover, canlı doğrulama |
| [`docs/MODELS.md`](docs/MODELS.md) | Model kimlikleri, bağlam/çıktı sınırları, ücretsiz kota matematiği |
| [`docs/ASK_API.md`](docs/ASK_API.md) | `POST /v1/ask` sözleşmesi (`wait`/`done`/`problem`) |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Katmanlar, istek akışı, süreç içi durum, sağlık uçları |
| [`docs/RENDER.md`](docs/RENDER.md) | Render Blueprint, deploy, `/readyz` kodları, log okuma |

## Özellikler

| Alan | Ayrıntı |
|---|---|
| Uç noktalar | `POST /v1/chat/completions`, `POST /v1/completions`, `POST /v1/ask`, `POST /v1/audio/transcriptions`, `GET /v1/models`, `GET /v1/models/{id}`, `GET /health`, `/healthz`, `/readyz`, `GET /metrics`, `GET/POST /v1/admin/*` |
| Sanal modeller | `fleet` (varsayılan; `max`, `free`, `auto` takma adları), `web`, `fast`, `deep`, `code`, `vision` |
| Filo | Yuva başına cooldown (429 `Retry-After`, 401 → 300 sn), dakikalık RPM sınırı, çıktı-öncesi failover, sağlayıcı başına çıktı tavanı |
| Web arama | `model=web`: Exa → Tavily → Serper sırası; sonuçlar filo özetine enjekte edilir |
| Ses | `/v1/audio/transcriptions` → Groq Whisper (`whisper-large-v3-turbo`), iki Groq yuvası arasında failover |
| Akış | OpenAI SSE; `[DONE]` garantili, UTF-8 sınır güvenli, `stream_options.include_usage` |
| Dış sistem ucu | `/v1/ask`: `wait` / `done` / `problem` satırları, ayrı `ASK_API_KEYS`, günlük kota, ASCII-only gövde |
| Güvenlik | Sabit zamanlı anahtar doğrulama, gövde/mesaj/prompt sınırları, log maskeleme, anahtar başına hız sınırı |
| Dayanıklılık | İstemci kopmasında iptal, idle/toplam zaman aşımı, korumalı akış (üretici kapanır) |
| Gözlemlenebilirlik | structlog JSON, `X-Request-ID`, `stream_completed`/`stream_failed` olayları, Prometheus metrikleri |
| Bildirim | `/v1/ask` arızalarını Telegram'a seyreltilmiş biçimde bildirir (`TELEGRAM_ALERT_REPEAT_SECONDS`) |
| Telegram botu | Sohbet, `/web`, `/oku`, `/takip`, `/not`, `/testapi`, `/saglayicilar`, `/kullanim`, fotoğraf ve sesli not |

## Hızlı Başlangıç

```bash
git clone <repo> && cd ApiWrapper
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,tokens]"

cp .env.example .env
$EDITOR .env        # API_KEYS + en az bir sağlayıcı anahtarı

make run            # http://localhost:8000/docs
```

### Zorunlu yapılandırma

Yalnız iki şey gerekir: `API_KEYS` ve **en az bir** sağlayıcı anahtarı.

| Değişken | Açıklama |
|---|---|
| `API_KEYS` | İstemcilerin kullanacağı anahtarlar (virgülle). `/v1/admin/*` uçlarını da açar. |
| `ASK_API_KEYS` | Yalnız `/v1/ask` için geçerli ek anahtarlar (boşsa devre dışı). |
| `GROQ_API_KEY` / `GROQ_API_KEY_2` | Groq yuvaları; birinci yuva `qwen/qwen3.8-27b`, ikinci `openai/gpt-oss-20b`. |
| `ZAI_API_KEY(_2)` · `REQUESTY_API_KEY(_2)` · `COHERE_API_KEY` | 2027-01 eklemeleri: kartsız ücretsiz katmanlar (Z.ai görsel yuvası, Requesty 200/gün, Cohere 1.000/ay). |
| `FLEET_BUSY_RETRY` · `FLEET_SLOT_CONCURRENCY` | Sağlayıcı "uç geçici yüklü" (Z.ai `1305`) derken ek deneme ve yuva başına eşzamanlılık tavanı. Detay: [`docs/FLEET.md`](docs/FLEET.md). |
| `KILO_API_KEY` · `POLLINATIONS_API_KEY` · `FLEET_ALLOW_ANONYMOUS_SLOTS` | Anahtar **gerektirmeyen** yuvalar. Bayrak `false` iken filo iznin olmadan üçüncü tarafa gitmez. |
| `NVIDIA_API_KEY` / `NVIDIA_API_KEY_2` | NVIDIA NIM yuvaları (çıktı tavanı 4096). |
| `CLOUDFLARE_API_KEY` (+ `_ACCOUNT_ID`) | Cloudflare Workers AI; hesap kimliği zorunlu. |
| `GEMINI_API_KEY` / `GEMINI_API_KEY_2` | Google Gemini (OpenAI uyumlu uç). |
| `OPENROUTER_API_KEY` / `_2` | İsteğe bağlı 5. sağlayıcı (`:free` modeller). |
| `PROVIDER_ORDER` | Yuva sırası; varsayılan `groq-1,nvidia-1,cloudflare-1,gemini-1,groq-2,…`. |
| `EXA_API_KEY` / `TAVILY_API_KEY` / `SERPER_API_KEY` | `model=web` için; hiçbiri yoksa `web` 503 döner. |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_ALERT_CHAT_ID` | Gömülü bot ve arıza bildirimi (isteğe bağlı). |
| `STATE_DIR` | `ask_budget.json`, `fleet_quota.json` gibi küçük durum dosyalarının klasörü (boşsa `/tmp/apiwrapper-state`). |

Gerçek sağlayıcı modellerinin adları yalnız `app/core/config.py` içindeki `*_model` /
`*_model_2` alanlarından gelir; aynı adlı ortam değişkenleri okunmaz. İstemcinin
gördüğü sanal modeller `config/models.yaml` dosyasındadır. Tüm ayarların tek doğruluk
kaynağı `app/core/config.py`; şablon `.env.example` `tests/test_env_example.py` ile
koda karşı denetlenir.

### Doğrulama

```bash
make test                                   # pytest
make lint                                   # ruff
python scripts/test_client.py --model fleet # canlı servise karşı akış + akışsız test
python scripts/verify_fleet.py              # her yuvayı gerçekten dene (kota harcar)
python scripts/verify_fleet.py --status     # ağa çıkmadan cooldown + günlük kota
python scripts/verify_fleet.py --json       # CI için JSON çıktı
curl -s localhost:8000/readyz
```

## Kullanım

**cURL — akış**

```bash
curl -N http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer sk-local-dev-key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "fleet",
    "stream": true,
    "stream_options": {"include_usage": true},
    "messages": [{"role": "user", "content": "Merhaba, kendini tanıt."}]
  }'
```

**OpenAI Python SDK**

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="sk-local-dev-key")

stream = client.chat.completions.create(
    model="fleet",
    messages=[{"role": "user", "content": "FastAPI'yi üç cümlede anlat."}],
    stream=True,
)
for chunk in stream:
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)
```

**Web aramalı yanıt**

```bash
curl -s http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $API_KEY" -H "Content-Type: application/json" \
  -d '{"model":"web","messages":[{"role":"user","content":"Bugünkü altın fiyatı?"}]}'
```

**Ses çözümleme**

```bash
curl -s http://localhost:8000/v1/audio/transcriptions \
  -H "Authorization: Bearer $API_KEY" \
  -F file=@not.ogg -F model=whisper-large-v3-turbo
```

### Modeller

| `model` | Ne yapar |
|---|---|
| `fleet` (vars. `max`, `free`, `auto`) | Dengeli filo; failover etkin |
| `fast` | Gecikme önceliği: Groq → Cloudflare → Gemini Lite → NIM |
| `deep` | Uzun bağlam/derin akıl yürütme önceliği |
| `code` | Kod yazma/inceleme önceliği |
| `vision` | `image_url` içeren istekler; yalnız Gemini/OpenRouter yuvaları |
| `web` | Exa/Tavily/Serper araması + filo özeti |

Ayrıntı ve çıktı tavanları: [`docs/MODELS.md`](docs/MODELS.md).

## Dış sistem entegrasyonu: `/v1/ask`

Otomatik sistemler için "bekle / bitti / problem" sözleşmesi. Ayrıntı ve örnek
istemci: [`docs/ASK_API.md`](docs/ASK_API.md), `scripts/ask_client.py`.

```bash
curl -N http://localhost:8000/v1/ask \
  -H "Authorization: Bearer $ASK_KEY" -H "Content-Type: application/json" \
  -d '{"prompt":"Sunucu disk doluluğu nedir?"}'
```

```
data: {"status":"wait"}
data: {"status":"done","text":"..."}
```

## İşletim

```bash
make test      # regresyonlar
make lint      # ruff
make docker    # docker compose up --build
```

| Uç | Anlamı |
|---|---|
| `GET /healthz` | Liveness: süreç ayakta mı? |
| `GET /readyz` | Readiness: dağıtım ayarları tamam mı? (ağa çıkmaz) |
| `GET /health` | Filo özeti: yapılandırılmış/uygun/soğuyan yuva sayısı, model sayısı |
| `GET /metrics` | Prometheus (varsayılan `METRICS_REQUIRE_AUTH=true`) |
| `GET /v1/admin/providers` | Yuva başına model, cooldown, deneme/başarı/hata sayaçları |
| `POST /v1/admin/providers/test` | Her yuvaya küçük canlı istek (**gerçek kota harcar**) |
| `GET /v1/admin/config` | Gizli değer içermeyen etkin yapılandırma (`output_cap` dahil) |

- Aynı `request_id` bir isteğin bütün log satırlarında bulunur; akış 200 ile
  başlayıp içinde hata taşıyabilir, bu yüzden `stream_failed` olayına bakın
  ([`docs/RENDER.md §8`](docs/RENDER.md)).
- Bildirimler: aynı arıza `TELEGRAM_ALERT_REPEAT_SECONDS` (vars. 6 saat) aralıkla
  bir kez hatırlatılır; düzelme tek mesajla bildirilir ve kaç dış isteğin
  "problem" aldığı yazılır.

### Ayar politikaları

| Ayar | Değer | Davranış |
|---|---|---|
| `UNSUPPORTED_PARAMS` | `ignore` (vars.) | Sağlayıcının kullanmadığı parametre sessizce yok sayılır |
| | `hint` | Prompt'a doğal dil ipucu olarak eklenir |
| | `error` | 400 ile reddedilir |
| `FLEET_TIMEOUT_SECONDS` | 60 | Sağlayıcı başına toplam zaman aşımı |
| `FLEET_PROBE_TIMEOUT_SECONDS` | 30 | `/testapi` ve `/v1/admin/providers/test` bekleme tavanı (yavaş yuva "ölü" görünmesin) |
| `FLEET_MAX_OUTPUT_TOKENS` | 8192 | Ortak çıktı zarfı; sağlayıcı tavanı daha küçükse o kullanılır |
| `RATE_LIMIT_RPM` / `_BURST` | 120 / 30 | Anahtar başına yerel hız sınırı |

## Sorun giderme (kısa)

| Belirti | İlk bakılacak yer |
|---|---|
| `503 upstream_unavailable` | Hiç yuva yok/kapalı → `GET /v1/admin/providers`, `PROVIDER_ORDER` |
| `429 upstream_rate_limited` | Yuva soğumada → `cooldown_remaining_seconds`; bekleyin |
| `502 upstream_failure` | Sağlayıcı 5xx/ağ → `fleet_model_failed` logu, `/providers/test` |
| `/readyz` 503 `fleet_provider_missing` | `PROVIDER_ORDER`'daki hiçbir yuva için anahtar+model yok |
| `model_not_found` | `config/models.yaml` id/alias |
| Yanıt boş | Sağlayıcı tavanı (`output_cap`) ve `max_tokens`; reasoning modelleri kesilebilir |
| Anahtar değişti ama etkisi yok | `Settings` bilinmeyen adı sessizce yok sayar; `.env.example`'daki adı kullanın |

## Yasal Uyarı

Bu araç yalnızca eğitim ve birlikte çalışabilirlik amaçlıdır. Kullanılan
sağlayıcıların kullanım koşullarına, oran sınırlarına ve yürürlükteki mevzuata
uyum tamamen kullanıcının sorumluluğundadır.

## Teslimat Raporu

Eski sürümün teknik teslimat özeti tarihsel kayıt olarak
[`docs/archive/DELIVERY_REPORT.md`](docs/archive/DELIVERY_REPORT.md) içinde
duruyor; güncel mimari için [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).
