# Render runbook

Bu belge servisi Render'da **dağıtmak** ve bir sorunda **hangi aşamanın** bozuk
olduğunu ayırt etmek için yazıldı.

> **Hangi dal?** `render.yaml` dal seçmez; Render servis ayarlarındaki production
> dalı kullanılır. Servisin izlediği dalı panelden doğrulayın.

## 0. Deploy'u ne tetikler?

| Tetik | Sonuç |
|---|---|
| `main`/production dalında yeni commit (`autoDeploy: true`) | Yeni imaj derlenir, `/readyz` geçerse trafik alır |
| Render panelinden **Manual Deploy** | Aynı |
| Free plan uykusu / Render'ın kendi restart'ı | **Yeni süreç**: süreç içi sayaçlar ve cooldown'lar sıfırlanır |

## 1. Dağıtım nasıl ilerler?

1. `Dockerfile` derlenir: `pip install -c requirements.lock ".[tokens]"` ardından
   `scripts/verify_lock.py --subset` (taban imaj + kritik yığın sürümleri sabit).
2. Container `uvicorn app.main:app --workers 1` ile başlar.
3. Render `healthCheckPath` = `/readyz` isteğini bekler; 503 alırsa trafik vermez.
4. `/readyz` 200 olunca servis trafik alır. Gömülü Telegram botu `TELEGRAM_BOT_TOKEN`
   tanımlıysa aynı süreçte ayağa kalkar.

## 2. Bir istek nasıl yürür?

```
istemci → middleware (request-id, gövde sınırı, hız sınırı, anahtar)
        → CompletionService → FleetRouter → sağlayıcı SSE
        → OpenAI parçaları / tek yanıt
```

Somut akış ve modül haritası: [`ARCHITECTURE.md`](ARCHITECTURE.md).

## 3. Blueprint ile kurulum

`render.yaml` tek bir Docker Web Service tanımlar:

| Alan | Değer |
|---|---|
| `plan` | `free` (operatör kararı; Free uyur, dış zamanlayıcı uyanık tutar) |
| `numInstances` | `1` (süreç içi sayaçlar bölünmesin) |
| `healthCheckPath` | `/readyz` |
| `AUTH_DISABLED` | `false` |
| `FLEET_ENABLED` | `true` |
| `PROVIDER_ORDER` | `groq-1,nvidia-1,cloudflare-1,gemini-1,groq-2,nvidia-2,cloudflare-2,gemini-2` |

Anahtarların ve modellerin hepsi `sync: false` ile tanımlıdır: değerler **Render
panosunda** durur, depoya yazılmaz. Zorunlu tek şey `API_KEYS` ve en az bir
sağlayıcı anahtarıdır.

### İlk kontroller

```bash
curl -s https://SERVICE.onrender.com/healthz          # {"status":"ok"}
curl -s https://SERVICE.onrender.com/readyz           # {"status":"ok"} ya da issues
curl -s -H "Authorization: Bearer $API_KEY" \
     https://SERVICE.onrender.com/v1/admin/providers
curl -s -H "Authorization: Bearer $API_KEY" \
     -H "Content-Type: application/json" \
     -d '{"model":"fleet","messages":[{"role":"user","content":"merhaba"}]}' \
     https://SERVICE.onrender.com/v1/chat/completions
```

## 4. `/readyz` hata kodları

| Kod | Anlamı | Çare |
|---|---|---|
| `fleet_disabled` | `FLEET_ENABLED=false` | `true` yap |
| `fleet_provider_missing` | Hiçbir yuva yapılandırılmamış | En az bir `*_API_KEY` (+ model) gir |
| `authentication_disabled` | `AUTH_DISABLED=true` | `false` yap |
| `api_keys_missing` | `API_KEYS` boş | Anahtar gir |
| `default_development_api_key` | `sk-local-dev-key` hâlâ geçerli | Üretim anahtarı gir |
| `default_model_missing` | Varsayılan model çözülemiyor | `config/models.yaml` / `MODELS_FILE` |
| `default_upstream_model_placeholder` | Model kimliği `REPLACE_WITH_…` | Gerçek kimlik gir |
| `state_dir_not_writable` | `STATE_DIR` yazılamıyor (boşsa `/tmp/apiwrapper-state`) | Yolu düzelt ya da boşalt |

`/readyz` **ağa çıkmaz**: sağlayıcı kesintisi readiness'i değiştirmez. Böylece
geçici bir sağlayıcı arızası Render restart döngüsü oluşturamaz.

## 5. Belirti → aşama → kontrol

| Belirti | Olası aşama | İlk kontrol |
|---|---|---|
| Render hiç active olmuyor | Build veya `/readyz` | Deploy logu + readiness `issues` |
| `/healthz` 200, sohbet 404 | Model adı | `GET /v1/models`; `config/models.yaml` |
| 503 `upstream_unavailable` | Filo boş/kapalı | `GET /v1/admin/providers`, `PROVIDER_ORDER` |
| 429 `upstream_rate_limited` | Sağlayıcı hız/kota | `GET /v1/admin/providers` → `cooldown_remaining_seconds` |
| 502 `upstream_failure` | Sağlayıcı 5xx / ağ | `stream_failed` logu, `POST /v1/admin/providers/test` |
| SSE 200 ama metin yok | Akış içinde sağlayıcı hatası | SSE `error.code` + aynı `request_id`'li log |
| Restart sonrası sayaçlar sıfır | `/tmp` de süreçle gider | Beklenen davranış; gerçek kalıcılık için Render disk bağlayıp `STATE_DIR`'ı o yola verin |
| İstek uzun sürüyor, sonra cevap | Free sleep / cold start | Servis uyanıyor; loglarda ilk istek gecikmesi |
| Telegram bildirimi gelmiyor | Token/sohbet yok | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALERT_CHAT_ID` |

## 6. Telegram ile canlı doğrulama

Aynı servis içinde gömülü bot vardır; ayrı worker gerekmez.

> **Tek poller kuralı.** Aynı `TELEGRAM_BOT_TOKEN`'ı **iki** süreç `getUpdates`
> ile çekerse Telegram ikincisine `409 Conflict` döner. İkisi de "çalışıyor"
> görünür ama mesajlar rastgele birine gider; `/readyz` bunu yakalamaz (ağa
> çıkmaz). Bu yüzden `render.yaml`'da tek servis vardır. `Dockerfile.telegram`
> ile ayrı bir worker açacaksanız web servisinin env'inden `TELEGRAM_BOT_TOKEN`'ı
> **kaldırın** (gömülü bot token yoksa hiç başlamaz). Çakışma olursa logda
> `telegram_poll_conflict` görünür ve bot artan beklemeyle (10→60 sn) devam eder.

```text
/testapi            # tüm LLM + web yuvaları (kota harcar)
/testapi llm        # yalnız LLM yuvaları
/testapi web        # yalnız web arama yuvaları
/testapi groq-1     # tek yuva
/saglayicilar       # yuvaların modeli, sağlığı, cooldown ve sayaçları
/kullanim           # günlük filo tüketimi + /v1/ask dış kota özeti
/ping               # wrapper sağlığı
```

## 7. Free plan sınırları

| Render'ın yazdığı | Bu servis için anlamı |
|---|---|
| 15 dk istek almayan Free servis uyur | Uyanış yeni süreçtir: cooldown'lar ve saatlik sayaçlar sıfırlanır |
| "Render might restart a Free web service at any time" | Elde olmayan restart kaynağı; disk bağlı değilse `/v1/ask` günlük sayacı ve filo kota defteri sıfırlanır (`/tmp` varsayılanı yalnız kısa ömürlü koruma) |
| Ayda 750 Free saat | 7/24 çalışan tek servis en çok 744 saat kullanır: sığar |
| Kalıcı disk yok | Varsayılan `STATE_DIR=/tmp/apiwrapper-state` kalıcı değildir; gerçek kalıcılık için ücretli disk gerekir |

## 8. JSON logları ve SSE hata ayıklama

Aynı `request_id` bir isteğin bütün satırlarında bulunur.

| Event | Ne zaman | Önemli alanlar |
|---|---|---|
| `completion_completed` | Akışsız yanıt hazır | `completion_id`, `model`, `content_chars`, `usage_total_tokens`, `duration_ms` |
| `stream_completed` | SSE akışı bitti | `finish_reason`, `content_chars`, `content_chunks`, `first_token_ms`, `duration_ms` |
| `stream_failed` | Akış içinde sağlayıcı hatası | `error_code`, `error_type`, `status`, `content_chars`, `first_token_ms` |
| `client_disconnected` | İstemci akışı kapattı | `completion_id`, `content_chars`, `duration_ms` |
| `fleet_model_failed` | Bir yuva başarısız | `provider`, `model`, `status` (cooldown süresi `/v1/admin/providers` içinde) |
| `ask_problem` | `/v1/ask` `problem` döndü | `ask_id`, `code`, `reason`, `upstream` |
| `ask_rejected` | Çağıranın kendi hatası | `ask_id`, `code`, `status` |

Loglar prompt/cevap metnini yazmaz; sayaç kullanır. Anahtar ve token değerleri
maskelenir.

**Önemli SSE ayrımı:** akış başlıkları sağlayıcı cevabından önce HTTP 200 ile
açılır; sonradan oluşan hata aynı gövdede `data: {"error": …}` olarak taşınır ve
`[DONE]` ile kapanır. Erişim logundaki `status=200` tek başına akışın başarılı
olduğunu kanıtlamaz: `stream_failed` var mı diye bakın.

## 9. Sökülen eski sistem

Hedef-site oturumu, `UPSTREAM_CURL`, cookie/token yenileme, reCAPTCHA sağlayıcıları
ve otopilot bu sürümde **yoktur**. Tarihsel runbook:
[`archive/RENDER.md`](archive/RENDER.md).
