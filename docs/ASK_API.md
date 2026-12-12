# `/v1/ask` — otomatik sistemler için "bekle / bitti / problem" ucu

`/v1/chat/completions` bir insan ya da OpenAI SDK'sı içindir: cevap gelene dek
sessizdir, arızayı ayrıntılı hata koduyla bildirir. Bir alarm sistemi için ikisi
de yanlıştır — sessizlik "çalışıyor mu, asıldı mı" sorusunu cevapsız bırakır,
hata kodu ise karşı tarafa yorumlayamayacağı bir yük bindirir.

`/v1/ask` sözleşmeyi üç kelimeye indirir:

| Karşı sistem ne görür | Anlamı | Ne yapar |
|---|---|---|
| `wait` | İstek alındı, cevap hazırlanıyor | Beklemeye devam eder |
| `done` | Cevap hazır — **tamamı, tek parça** | Cevabı kullanır |
| `problem` | Cevap alınamadı (**neden söylenmez**) | **Yedek sistemine geçer** |

Neden söylenmez, çünkü karşı sistemin yapacağı şey nedene göre değişmez. Ayrıntı
Telegram'dan operatöre gelir (§6).

> **Bu sürümde:** istekler hedef-site oturumu yerine ücretsiz sağlayıcı filosuna
> gider. Sıra (queue), hesap havuzu, keepalive probe, cURL/cookie ve reCAPTCHA
> kavramları **yoktur**. Filo ayrıntısı: [`FLEET.md`](FLEET.md).

---

## 1. Sözleşme

### İstek

```
POST https://<servis>.onrender.com/v1/ask
Authorization: Bearer <API anahtarı>
Content-Type: application/json

{"prompt": "Soru metni"}
```

| Alan | Zorunlu | Açıklama |
|---|---|---|
| `prompt` | evet¹ | Sorulacak metin |
| `system` | hayır | Sistem talimatı (ör. "Türkçe ve kısa cevap ver") |
| `model` | hayır | Model adı (`GET /v1/models`). Verilmezse `ASK_DEFAULT_MODEL` (varsayılan `fleet`) |
| `max_tokens` | hayır | Çıktı token sınırı; verilmezse `ASK_MAX_OUTPUT_TOKENS`, o da 0 ise filo zarfı |
| `messages` | hayır¹ | `prompt` yerine OpenAI biçiminde mesaj listesi. İkisi birden gönderilemez |

¹ `prompt` ya da `messages`'tan tam biri. Tanınmayan alanlar yok sayılır.

Adresteki `/v1` öneki isteğe bağlıdır: `/ask` aynı uçtur. Karşı sisteme
`API_KEYS`'ten değil, yalnız bu uçta geçerli `ASK_API_KEYS`'ten bir anahtar ver (§8).

**Her soru bağımsızdır:** sorular arasında bağlam taşınmaz.

### Yanıt

HTTP `200`, `Content-Type: text/event-stream`. Bağlantı açık kalır ve satırlar
şu sırayla gelir:

```
: ok                                  ← yorum satırı (sözleşmenin parçası değil)
data: {"status":"wait","elapsed":30}
data: {"status":"wait","elapsed":45}
data: {"status":"done","text":"...", "model":"fleet", "elapsed":52.3, "id":"req_..."}
```

`wait` satırları yalnız `status` ve `elapsed` taşır. Son satır **tek** bir
`done` ya da `problem`'dir ve akış ondan sonra kapanır:

```
data: {"status":"problem","id":"req_..."}
```

Gövde **tamamen ASCII**'dir (ASCII dışı karakterler `\uXXXX` kaçışıyla yazılır).
Böylece `str.splitlines()` tabanlı okuyucular (httpx `iter_lines`, requests
`decode_unicode=True`) satırı U+2028 / U+2029 / U+0085 yüzünden bölmez.

`done.text` cevabın **tamamıdır**; parça parça akmaz. Uzun cevaplar tek satırda
gelir (istek başına sınır `ASK_MAX_OUTPUT_TOKENS` / filo zarfı).

---

## 2. Kimlik doğrulama

| Anahtar | Nerede geçerli |
|---|---|
| `API_KEYS` içindeki her anahtar | Tüm uçlar (`/v1/chat/completions`, `/v1/models`, `/v1/ask`, `/v1/admin/*`, ses) |
| `ASK_API_KEYS` içindeki her anahtar | **Yalnız** `/v1/ask` (ve `/ask`) |

Eksik anahtar `401 missing_api_key`, yanlış anahtar `401 invalid_api_key` döner.
Yanlış anahtarla gelen istek operatöre **saatte en çok bir kez** bildirilir (§6).

---

## 3. Hızlı deneme

```bash
curl -N https://<servis>.onrender.com/v1/ask \
  -H "Authorization: Bearer sk-..." -H "Content-Type: application/json" \
  -d '{"prompt":"Tek kelimeyle cevap ver: merhaba"}'
```

`-N` çıktının tamponlanmadan, geldiği anda gösterilmesini sağlar.

---

## 4. Eşzamanlılık ve süreler

`/v1/ask`, `/v1/chat/completions` ve Telegram mesajları **tek bir sıradan
geçmez**: her istek bağımsız olarak filoya gider; eşzamanlılık yuva başına RPM
sınırı (`*_RPM_PER_SLOT`) ve cooldown ile denetlenir.

| Kural | Varsayılan | Ayar |
|---|---|---|
| İstek başına toplam süre | 180 sn | `ASK_REQUEST_TIMEOUT_SECONDS` |
| İlk `wait` işareti | 30 sn | `ASK_FIRST_WAIT_SECONDS` |
| Sonraki `wait` aralığı | 15 sn | `ASK_WAIT_INTERVAL_SECONDS` |
| Sağlayıcı okuma/bağlantı sınırı | 60 sn | `FLEET_TIMEOUT_SECONDS` |

Sağlayıcı hata verirse istek, **ilk görünür metin istemciye gitmeden** sıradaki
yuvaya taşınır: tek yuva arızası karşı sisteme yansımaz. İlk metinden sonra
failover yapılmaz (iki farklı yanıt birleştirilmez).

---

## 5. `problem` ne zaman döner

| Durum | İç kod | Tür |
|---|---|---|
| Sağlayıcı kotası doldu (`429` + kota ifadesi) | `upstream_quota_reached` | geçici |
| Sağlayıcı yavaşlattı (`429`, kota işareti yok) | `upstream_rate_limited` | geçici |
| Sağlayıcı 180 sn içinde cevap vermedi | `upstream_timeout` | geçici |
| Sağlayıcı 5xx / ağ hatası | `upstream_failure` | geçici |
| Hiçbir yuva yapılandırılmadı | `upstream_unavailable` | geçici |
| Cevap boş geldi | `empty_response` | geçici |
| İç hata | `internal_error` | geçici |

Tüm kodlar için operatör dili: `app/core/diagnostics.py`. Karşı sistem bu ayrımı
görmez; operatör Telegram mesajındaki `Tür:` satırında görür.

**Arıza kaydı ve seyreltme:** bir arıza ilk görüldüğünde tek mesaj gider; aynı
arıza sürerken gelen istekler sayılır, mesaj üretmez; filo düzelince tek bir
"yeniden çalışıyor" mesajı arıza boyunca `problem` alan dış istek sayısını taşır
(`TELEGRAM_ALERT_REPEAT_SECONDS`, varsayılan 6 saat, hatırlatma aralığıdır).

**Çağıranın kendi hatası** (`400`, `404`, `413`, `401`) arıza kaydı açmaz;
operatöre tür başına saatte en çok bir kez "REDDEDİLDİ" mesajı gider.

---

## 6. Sana ne gelir: Telegram

Karşı sisteme tek kelime, operatöre ayrıntı. Kural: **olay başına tek mesaj.**

```
⚠️ ApiWrapper — dış istek cevaplanamadı; karşı sisteme "problem" döndü.
Ne oldu: Sağlayıcı isteği geçici olarak yavaşlattı (HTTP 429). [upstream_rate_limited]
Tür: GEÇİCİ sayılır — önce bekleyin, dokunmayın.
Yapılacak: Bekleyin; filo otomatik olarak başka yuvaya geçer. ...
Sağlayıcı cevabı (groq-1): HTTP 429 · rate limit reached for requests
İstek req_abc123 · işlem 3 sn
2026-12-12 14:05 UTC
```

* Sağlayıcının kendi cevabı ayrıntı satırındadır (jeton/anahtar `[gizlendi]` olur).
* Bildirim yalnız `/v1/ask` için üretilir; `/v1/chat/completions` istemcisi hatayı
  kendi gördüğü için orada mesaj yoktur.
* Telegram token'ı ya da bildirim sohbeti tanımlı değilse bildirim sessizce kapalıdır.

---

## 7. Teşhis

### `GET /v1/admin/providers`

Filo durumu (anahtar ister): her yuva için model, yapılandırılmış mı, kullanılabilir
mi, kalan cooldown, günlük/dakikalık deneme, başarı/hata sayısı. Web arama yuvaları
ve `/v1/ask` bütçesi de aynı yanıtta.

### `POST /v1/admin/providers/test`

Yuvaları **canlı** dener (kota harcar): `?group=all|llm|web`, `?name=groq-1`.
Telegram'da karşılığı `/testapi`'dir.

### `GET /v1/admin/config`

Anahtar göstermeyen etkin yapılandırma: filo sırası, RPM tavanları, çıktı zarfı,
yapılandırılmış yuva sayısı, hız sınırı, gövde/prompt sınırları.

### Metrikler

`apiwrapper_ask_total{status}` · `apiwrapper_requests_total` ·
`apiwrapper_upstream_requests_total{provider}` ·
`apiwrapper_upstream_errors_total{provider,status}` ·
`apiwrapper_time_to_first_token_seconds` · `apiwrapper_tokens_total`.

---

## 8. Ayarlar

| Ayar | Varsayılan | |
|---|---|---|
| `ASK_FIRST_WAIT_SECONDS` | `30` | İlk `wait` |
| `ASK_WAIT_INTERVAL_SECONDS` | `15` | Sonraki `wait`'ler |
| `ASK_REQUEST_TIMEOUT_SECONDS` | `180` | İstek başına işlem süresi |
| `ASK_DEFAULT_MODEL` | `fleet` | İstekte model yoksa kullanılacak model |
| `ASK_MAX_PROMPT_CHARS` | `0` | `/v1/ask` için karakter sınırı (`0` = yalnız `MAX_PROMPT_CHARS`) |
| `ASK_DAILY_LIMIT` | `0` | UTC gün başına istek sınırı (`0` = sınırsız) |
| `ASK_MAX_OUTPUT_TOKENS` | `0` | Çıktı token sınırı (`0` = filo zarfı) |
| `ASK_API_KEYS` | boş | **Yalnız `/v1/ask`'te** geçerli ek anahtarlar |
| `STATE_DIR` | `/tmp/apiwrapper-state` | Günlük kotanın yazılacağı klasör; boş bırakılırsa `/tmp/apiwrapper-state` (süreçle birlikte gider, gerçek kalıcılık için bağlı disk yolu verin) |

`ASK_DAILY_LIMIT` dolarsa istek `429 ask_daily_limit_reached` alır. Günlük sayaç
`STATE_DIR/ask_budget.json` dosyasına yazılır; restart aynı UTC gününde sayaca
kaldığı yerden devam eder (dosya yazılamazsa sayaç bellekte kalır, `/readyz`
`state_dir_not_writable` bildirir).

---

## 9. Karşı sisteme ne söylenir (entegrasyon özeti)

1. `POST /v1/ask` — `Authorization: Bearer <ASK_API_KEYS anahtarı>`.
2. Gövdeyi satır satır oku (`data:` öneki). `wait` → bekle.
3. `done` → `text` alanını kullan. `problem` → yedek sistemine geç.
4. Bağlantı koparsa isteği **tekrar gönderme**; yedek sistemine geç. Wrapper'ın
   `/v1/ask` tarafında istek başına tek deneme vardır.
5. Arıza nedenini karşı sistemde yorumlamaya çalışma; ayrıntı operatöre gider.
