# ApiWrapper — mimari

ApiWrapper, bir ya da daha fazla **ücretsiz LLM sağlayıcısını** tek bir
OpenAI-uyumlu REST kapısı arkasında toplayan bir servistir. Hedef web sitesi
oturumu, cURL, çerez ve reCAPTCHA yolu bu sürümde **yoktur**; istekler doğrudan
sağlayıcı API'lerine gider.

## Katmanlar

```
                       ┌──────────────────────────────────────────┐
  OpenAI SDK / curl ──▶│  FastAPI (app/main.py)                   │
  Telegram botu    ──▶ │   middleware: request-id, gövde sınırı,  │
  /v1/ask çağıranı ──▶ │   hız sınırı, gizlilik başlıkları        │
                       └───────────────┬──────────────────────────┘
                                       │
             ┌─────────────────────────┼───────────────────────────┐
             ▼                         ▼                           ▼
   app/api/v1/chat.py        app/api/v1/ask.py           app/api/v1/audio.py
   (SSE + tam yanıt)         (wait/done/problem)         (Groq Whisper)
             │                         │                           │
             └────────────┬────────────┘                           │
                          ▼                                        ▼
        app/services/completion_service.py          Groq audio API (doğrudan
        • validate_client_request                   httpx istemcisi, ses dosyası)
        • filo yönlendirmesi (FleetRouter)
        • web aramalı `web` modeli
        • stop dizisi, vekil birleştirme, token sayımı
                          │
                          ▼
              app/providers/router.py  (FleetRouter)
              • round-robin başlangıç, cooldown, yuva başına RPM
              • ilk görünür metinden önce failover
                          │
        ┌─────────────────┼──────────────────┬───────────────┐
        ▼                 ▼                  ▼               ▼
   Groq (2 yuva)   NVIDIA NIM (2)   Cloudflare AI (2)   Gemini (2)
                          │
                          ▼
              OpenRouter `:free` (opsiyonel 2 yuva)
```

## Modüller

| Yol | Sorumluluk |
|---|---|
| `app/core/config.py` | Tek yapılandırma kaynağı (`Settings`, env → alan eşlemesi). |
| `app/core/errors.py` | OpenAI biçimli hata tipleri ve hata kodları. |
| `app/core/diagnostics.py` | Kod → operatör diline çeviri (`explain_failure`, `format_failure`). |
| `app/core/middleware.py` | İstek kimliği, gövde sınırı, güvenlik başlıkları, hız sınırı. |
| `app/core/metrics.py` | Süreç-içi Prometheus kayıt defteri (`/metrics`). |
| `app/schemas/openai.py` | İstemciye dönük OpenAI şeması. |
| `app/schemas/upstream.py` | Sağlayıcı akışının iç olay modeli (`StreamEvent`). |
| `app/adapters/openai_to_upstream.py` | Girdi doğrulaması (tek kapı: `validate_request`). |
| `app/adapters/prompt_builder.py` | Mesaj listesi → tek prompt (token sayımı için). |
| `app/adapters/upstream_to_openai.py` | İç olaylar → OpenAI yanıt/SSE parçaları. |
| `app/providers/openai_compat.py` | OpenAI-uyumlu sağlayıcı adaptörü (SSE ayrıştırma, hata sınıflandırma). |
| `app/providers/router.py` | Filo: sıra, cooldown, dakikalık RPM, günlük tavan, eşzamanlılık, failover, `snapshot()`; paylaşılan HTTP havuzunun sahibi. |
| `app/providers/daily_quota.py` | Anahtar parmak izi başına günlük deneme defteri; `STATE_DIR/fleet_quota.json` dosyasına atomik yazım, UTC gece yarısı sıfırlama. |
| `app/providers/catalog.py` | Seçilebilir model kataloğu ve görev profilleri. |
| `app/services/completion_service.py` | Sohbet/`ask` orkestrasyonu, token sayımı, loglama. |
| `app/services/alerting.py` | Telegram arıza bildirimi (`AlertPolicy` + `TelegramAlerter`). |
| `app/services/ask_budget.py` | `/v1/ask` günlük kota + karakter zarfı (kalıcı olabilir). |
| `app/services/web_search.py` | Exa/Tavily/Serper araması ve `web` modeli bağlamı. |
| `app/services/model_registry.py` | `config/models.yaml` → sanal model kayıt defteri. |
| `app/api/v1/*.py` | Uç noktalar: `chat`, `models`, `ask`, `admin`, `health`, `audio`. |
| `app/telegram/*.py` | Gömülü bot: komutlar, notlar, brifing, sesli not, fotoğraf. |

## İstek akışı (sohbet)

1. `api_key_dependency` anahtarı doğrular (`API_KEYS`; `/v1/ask` için ayrıca `ASK_API_KEYS`).
2. `BodyLimitMiddleware` `MAX_BODY_BYTES` sınırını uygular; hız sınırı anahtar başına.
3. `validate_client_request`: model çözümü + `validate_request` (tool çağrısı filo yolunda reddedilir).
4. `CompletionService._events` filoyu seçer: görev profili (`fast`/`deep`/`code`), görsel varsa
   multimodal yuvalar, `web` ise önce arama yapılıp bağlam enjekte edilir.
5. `FleetRouter.stream` sırayı döndürür; sağlayıcı hatası cooldown'a yazılır ve ilk görünür
   metinden önce sıradaki yuva denenir. İlk metinden sonra failover **yoktur** (karışık yanıt olmaz).
6. `completion_service` olayları OpenAI parçalarına çevirir: rol parçası, içerik parçaları,
   bitiş, (istenirse) kullanım. Vekil emoji yarımları birleştirilir.
7. Hata: SSE gövdesinde `error` nesnesi (akış başladıysa) ya da HTTP 4xx/5xx (`upstream_failure`,
   `upstream_rate_limited`, `upstream_unavailable`).

## `/v1/ask` akışı

`wait` satırları → tek `done` ya da tek `problem`. Neden istemciye söylenmez; ayrıntı
Telegram'a gider. İstek başına süre `ASK_REQUEST_TIMEOUT_SECONDS`; günlük kota ve karakter
sınırı `ASK_*` ayarlarındadır. Sözleşme ayrıntısı: [`ASK_API.md`](ASK_API.md).

## Süreç içi durum (tek worker)

| Durum | Nerede | Kalıcı mı |
|---|---|---|
| Yuva cooldown / RPM sayaçları | `FleetRouter._states` | ❌ (restart'ta sıfırlanır) |
| `/v1/ask` günlük bütçesi | `AskBudgetTracker` | ✅ `STATE_DIR/ask_budget.json` (`STATE_DIR` boşsa `/tmp/apiwrapper-state`) |
| Telegram brifing / notlar | `BriefingStore`, `NoteStore` | ✅ `STATE_DIR` altında JSON |
| Bildirim seyreltme | `AlertPolicy` | ❌ |

Bu yüzden Docker imajı kasıtlı olarak **tek Uvicorn worker** ile çalışır: sayaçlar ve
cooldown'lar süreç içindedir, çoklu worker bunları böler.

## Sağlık uçları

| Uç | Anlamı |
|---|---|
| `/healthz` | Liveness: proses ayakta. |
| `/readyz` | Readiness: filo yapılandırılmış mı, `API_KEYS` üretim değeri mi, `STATE_DIR` yazılabilir mi. Ağa çıkmaz. |
| `/health` | Filo özeti: kaç yuva yapılandırılmış, kaçı kullanılabilir. |
| `/metrics` | Prometheus metin çıktısı (`METRICS_REQUIRE_AUTH` ile korunabilir). |

Eski mimari (hedef site, cURL, reCAPTCHA, otopilot) kaydı: [`archive/ARCHITECTURE.md`](archive/ARCHITECTURE.md).
