# Sorun Tespit Raporu — 2 Aralık 2026

**Kapsam:** deponun tamamı (90 kaynak dosya, 55+ test modülü, `app/`, `config/`, `tests/`).
**Amaç:** kullanıcının tanımıyla *"güçlü bir bedava API deposu, dışarıdan gelen isteği
kesinlikle cevaplasın"*. Bu rapor o hedefe uymayan her ölçülmüş davranışı, kök nedenini,
yapılan düzeltmeyi ve düzeltmeyi kilitleyen testi kaydeder.
**Dal:** `arena/c11965bd-apiwrapper` (taban: `7029f22`).

> **Okuma sırası:** önce §1 özet tablosu, sonra ilgini çeken bulgunun bölümü.
> Telegram tarafının geliştirme süreci ayrı belgede:
> [`TELEGRAM_GELISTIRME_SURECI.md`](TELEGRAM_GELISTIRME_SURECI.md).

---

## 1. Özet

Altı bulgu tespit edildi; **altısı da düzeltildi ve testle kilitlendi**.

| Kod | Bulgu | Önem | Durum | Kilit test |
|---|---|---|---|---|
| **S-01** | Bilinmeyen model adı `404` ile reddediliyordu; dışarıdan gelen istek cevapsız kalıyordu | 🔴 Kritik | ✅ Düzeltildi | `tests/test_model_resolution.py` |
| **S-02** | `stream:true` + bilinmeyen model → **`200` ve bomboş gövde** (istemci sonsuza dek bekler) | 🔴 Kritik | ✅ Düzeltildi | `tests/test_model_resolution.py` |
| **S-03** | Yanıt başlığı enjeksiyonu: `model` ve `X-Request-ID` içindeki satır sonu olduğu gibi geri yankılanıyordu | 🟠 Yüksek | ✅ Düzeltildi | `tests/test_model_resolution.py` |
| **S-04** | Bozuk **parametre** (`temperature=2.5`, `n=3`, `response_format:"json"`, 9 `stop`) isteği `422/400` ile düşürüyordu | 🟠 Yüksek | ✅ Düzeltildi | `tests/test_request_param_tolerance.py` |
| **S-05** | `/health` filo hiç yapılandırılmamışken (sohbet `503` verirken) `"status":"ok"` diyordu | 🟡 Orta | ✅ Düzeltildi | `tests/test_health_consistency.py` |
| **S-06** | Telegram polling döngüsü **sabit 5 sn** bekliyordu: geri çekilme yok, jitter yok, `retry_after` yok sayılıyor, kalıcı hata `warning` seviyesinde | 🟡 Orta | ✅ Düzeltildi | `tests/test_telegram_resilience.py` |

**Kapı durumu (bu rapor yazılırken):**

| Kapı | Komut | Sonuç |
|---|---|---|
| Testler | `.venv/bin/python -m pytest -q --no-header -p no:cacheprovider` | **1189 passed, 8 skipped** (81 sn) |
| Lint | `.venv/bin/ruff check app tests scripts` | All checks passed |
| Tip | `.venv/bin/mypy app` | Success, 90 kaynak dosya |

Başlangıç ölçümü **1052 passed, 8 skipped** idi; bu turda **137 yeni/parametrelenmiş vaka**
eklendi (yalnız dört yeni dosya: 55 + 53 + 6 + 18 = 132).

---

## 2. Yöntem (nasıl tarandı)

Rapor "kod okudum, şöyle görünüyor" demez; her bulgu **çalıştırılarak** ölçüldü.

1. **Statik okuma.** `app/main.py`, `app/providers/*`, `app/services/completion_service.py`,
   `app/services/model_registry.py`, `app/api/v1/*`, `app/core/middleware.py`,
   `app/telegram/bot.py` (3758 satır; `handle_message` dağıtıcısı, `ask_wrapper`, polling
   döngüsü) satır satır incelendi.
2. **Düşmanca prob koşuları.** `TestClient(app, raise_server_exceptions=False)` ile —
   `raise_server_exceptions=True` uygulama hatalarını probun kendisine fırlattığı için
   5xx gövdeleri görünmez olur; bu ayrıntı ilk koşuda yanıltıcı sonuç verdi.
   - *Model matrisi:* 20'den çok model dizesi (`gpt-4o`, `claude-3-5-sonnet-20241022`,
     `openai/gpt-4`, `fleett`, `"42"`, `"fleet\nX-Injected: 1"`, 300 karakterlik `x`
     dizisi, `""`, `"   "`, `None`, alanın hiç olmaması, `int`, `dict`).
   - *Gövde matrisi:* bozuk JSON, eksik `messages`, `messages:[]`, `messages:"x"`,
     rol hataları, 500 mesaj, boş gövde.
   - *Parametre matrisi:* `temperature`, `top_p`, `n`, `max_tokens`, `stop`, `seed`,
     `presence_penalty`, `logprobs`, `functions`, `stream_options`, `response_format`.
   - *Yönlendirme/yetki matrisi:* boş `Authorization`, yanlış anahtar, `x-api-key`,
     `/chat/completions` (`/v1` olmadan), sondaki `/`, bilinmeyen yol, `GET`→`POST` rotası,
     `OPTIONS`, `/v1/models`, `/health`, `/readyz`, `/metrics`, `/v1/admin/*`.
   - *Sağlayıcı arıza probu:* Groq `401`, `400`, `429`, tüm yuvalar `503`; akış ve
     akışsız yollar ayrı ayrı.
3. **Yapılandırma matrisi.** Beş sağlayıcı ailesi × (var/yok) = **32 kombinasyon** ve
   ayrıca **8 "yalnız ikinci hesap" durumu** üretildi; her birinde
   `_deployment_issues()` (yani `/readyz`) ile `build_fleet_router()` sonucu
   (yani sohbetin gerçekten cevap verip veremeyeceği) karşılaştırıldı. **Sıfır
   uyumsuzluk** ölçüldü — bkz. §5.1, ilk prob notundaki şüphe burada çürütüldü.
4. **Gerçek filoyla uçtan uca deneme.** Ağ erişimi olmayan bir sandbox'ta filo
   sağlayıcıları `ConnectError` verdiği için, tamamlama yolunu sınayan testler
   `httpx.MockTransport` ile sarılmış bir `FleetRouter` kullanır
   (`tests/test_model_resolution.py::_served`). Aksi halde testler `502` üretir ve
   hiçbir şeyi kanıtlamaz — bu, ilk deneme sürümünün 19 vakayle çökmesinin nedeniydi.

---

## 3. Bulgular

### S-01 — Bilinmeyen model adı isteği reddediyordu 🔴

**Belirti.** `base_url` ve API anahtarı doğru olan bir istemci, deposun tanımadığı bir
model adı yazdığı anda `404 model_not_found` alıyordu:

```
POST /v1/chat/completions  {"model": "gpt-4o", ...}          → 404
POST /v1/chat/completions  {"model": "claude-3-5-sonnet-20241022", ...} → 404
POST /v1/chat/completions  {"model": "meta/llama-3.3-70b-instruct", ...} → 404
POST /v1/chat/completions  {"model": "tamamen-uydurma-bir-ad", ...}      → 404
```

**Neden kritik.** Depo bir **yönlendirici**: elinde altı sanal profil (`fleet`, `web`,
`fast`, `deep`, `code`, `vision`) ve beş ücretsiz sağlayıcı ailesi var. İstemcinin
`gpt-4o` demesi *"bana iyi bir genel model ver"* demektir; OpenAI SDK'sıyla bağlanan
her istemci varsayılan olarak kendi model adını gönderir. Bu davranış, depoya bağlanan
hazır istemcilerin **tamamını** daha ilk istekte koparıyordu.

**Kök neden.** `app/services/model_registry.py::resolve()` yalnız tam eşleşme ve
`config/models.yaml`'daki takma adları tanıyor, gerisinde `ModelNotFoundError`
fırlatıyordu.

**Düzeltme.** Çözümleyici baştan yazıldı (`resolve_lenient`, satır 272):

1. **Tam eşleşme / takma ad** — `fleet`, `max`, `free`, `auto`, `default`, `web` …
2. **Sağlayıcı öneki soyulur** — `openai/fleet`, `groq/fast-model`, `@cf/meta/llama-…`
   önekleri atılır, kalan parçalar yeniden denenir.
3. **Görev anahtar kelimesi** — `_TASK_KEYWORDS` (satır 61): `web`/`vision`/`code`/
   `deep`/`fast`. Dört harften uzun anahtarlar alt dizi olarak da eşleşir
   (`claude-3-5-sonnet-web-search` → `web`); daha kısa olanlar (`o1`, `r1`, `ara`)
   yalnız tam parça olarak eşleşir ki `video1-generator` yanlışlıkla `deep`'e
   düşmesin. Parçalama `_SEGMENT_SPLIT = re.compile(r"[^a-z0-9]+")` (satır 79) ile
   yapılır; bu, `o1-preview` → `deep` eşleşmesini mümkün kılan düzeltmedir
   (eski ayraç `-` içermiyordu).
4. **Varsayılan profil** — hiçbiri tutmazsa `fleet`. Yani **her model dizesi cevaplanır.**

Ayrıca gerçek filo modelleri kayıt defterine yazıldı (`app/main.py::register_fleet_models`,
`app/providers/__init__.py::fleet_model_slots`, satır 161): `model="meta/llama-3.3-70b-instruct"`
artık **tam olarak o modeli** (ve o modelin hesap yuvalarını, örn. `groq-1,groq-2`)
seçer; `model="groq"` o ailenin tüm hesaplarında dengeler. Vitrin `EXPOSE_FLEET_MODELS`
ile açılıp kapanır ve `config/models.yaml`'daki operatör kayıtları **asla** ezilmez.

**Yeni davranış (ölçüldü).**

| İstek | Sonuç | `x-apiwrapper-model-strategy` |
|---|---|---|
| `gpt-4o` | 200 → `fleet` | `default_profile` |
| `openai/fleet` | 200 → `fleet` | `provider_model` |
| `gpt-4o-mini`, `gemini-2.5-flash`, `groq/fast-model` | 200 → `fast` | `task_keyword` |
| `deepseek-r1`, `o1-preview`, `o3-reasoning` | 200 → `deep` | `task_keyword` |
| `claude-3-5-sonnet-web-search` | 200 → `web` | `task_keyword` |
| `some-coder-model` | 200 → `code` | `task_keyword` |
| `gpt-4-vision` | 200 → `vision` | `task_keyword` |
| `meta/llama-3.3-70b-instruct` | 200 → o gerçek model, yuvalara sabitlenir | `real_model` |
| `tamamen-uydurma-bir-ad`, `""`, `"   "` | 200 → `fleet` | `default_profile` |

Karar üç başlıkla istemciye açıkça bildirilir: `x-apiwrapper-model`,
`x-apiwrapper-model-requested`, `x-apiwrapper-model-strategy`; sunucu tarafında
`model_fallback_applied` loglanır. Sessiz yönlendirme yoktur.

**Kaçış yolu.** Katı davranış isteyen operatör `UNKNOWN_MODEL_POLICY=error` der:
o zaman bilinmeyen model hem düz hem akışlı yolda **`404 model_not_found`** üretir
(akışta bu, SSE başlıkları gönderilmeden **önce** olur; gövde `application/json`).
`GET /v1/models/{id}` her iki politikada da katıdır: vitrinde olmayan ad `404`'tür.

---

### S-02 — Akışlı istekte `200` + bomboş gövde 🔴

**Belirti.**

```
POST /v1/chat/completions  {"model": "gpt-4o", "stream": true}
→ HTTP 200, content-type: text/event-stream, gövde: b''
```

Hiç `data:` satırı yok, `[DONE]` yok, hata yok. İstemci tarafında görünen: bağlantı
açık, olay yok. OpenAI SDK'sı `async for chunk in stream` döngüsünde **hiç tur
atmadan** çıkar; çoğu istemci bunu "model boş cevap verdi" diye yorumlar, bazıları
sonsuz beklemeye geçer. Bu, *"dışarıdan gelen isteği kesinlikle cevapla"* hedefinin
en ağır ihlaliydi: istek **cevaplanmış gibi** görünüp cevaplanmıyordu.

**Kök neden.** `app/services/completion_service.py` içinde model çözümlemesi
(`entry = self.registry.resolve(request.model)`) akış gövdesinin **dışında**, yani
`GuardedStreamingResponse`'un sarmaladığı üretecin kurulmasından **sonra** ama ilk
bayt yazılmadan **önce** çalışıyordu. `ModelNotFoundError` oradan kaçınca başlıklar
çoktan gönderilmiş olduğundan `app/api/streaming.py` durumu `500`'e çeviremiyor,
Starlette yanıtı boş gövdeyle kapatıyordu.

> **Yapısal not (düzeltilmedi, kaydedildi):** HTTP'de başlıklar gönderildikten sonra
> durum kodu değiştirilemez. `GuardedStreamingResponse` üretecin kapanmasını
> **garanti eder** (kuyruk yuvası sızıntısını kapatan düzeltme budur) ama sonradan
> çıkan bir hatayı `5xx`'e dönüştüremez. Bu yüzden akış yolunda doğru davranış
> *hatayı bir SSE olayı olarak göndermektir* — yapılan düzeltme de budur.

**Düzeltme.** Çözümleme üretecin **içine**, `try/except` altına alındı
(`stream_completion`, satır 1217; red yolu satır 1250):

```python
except ModelNotFoundError as exc:
    metrics.increment("apiwrapper_requests_total", ...)
    logger.warning("stream_rejected", reason="unknown_model", ...)
    yield sse_event(api_error.to_payload(exc))   # istemcinin okuyabileceği hata
    yield sse_done()                             # ...ve akışın bittiği sinyali
    return
```

S-01'in hoşgörülü çözümleyicisiyle bu yol artık normalde **hiç tetiklenmiyor**
(bilinmeyen model filoya düşer); yine de korundu, çünkü `UNKNOWN_MODEL_POLICY=error`
kipinde ve gelecekte eklenecek başka ret nedenlerinde aynı tuzak duruyor.

**Ölçülen yeni davranış.**

| Politika | Yol | Sonuç |
|---|---|---|
| `fallback` (varsayılan) | akış | `200`, `role` parçası + içerik + `data: [DONE]` |
| `error` | akış | **`404` `application/json`** (SSE başlıkları hiç gönderilmez) |
| `error` | düz | `404 model_not_found` |
| tüm yuvalar `503` | akış | `200` + SSE hata olayı + `[DONE]` (istemci akışı okuyabilir) |
| tüm yuvalar `503` | düz | `502 upstream_failure` |

**Ek düzeltme (bu turda ölçüldü).** Katı politikanın `404` mesajı eskiden bilinen
tüm model adlarını (`", ".join(sorted(...))`) gövdeye döküyordu; gerçek filo
modelleri listelenmeye başlayınca bu mesaj birkaç bin karaktere çıktı. Artık kısa:
`_clip(model)` (satır 150) ile kırpılmış istenen ad + `profile_ids()` (satır 332) +
`GET /v1/models` işareti.

---

### S-03 — Yanıt başlığı enjeksiyonu 🟠

**Belirti.**

```
POST /v1/chat/completions  {"model": "fleet\nX-Injected: 1", ...}
→ yanıt başlığı: x-apiwrapper-model-requested: fleet
                 X-Injected: 1
```

İstemcinin gönderdiği serbest metin, ASCII'ye çevrilmekle birlikte **kontrol
karakterleri ayıklanmadan** yanıt başlığına yazılıyordu; satır sonu başlık sınırını
bitirip yeni bir başlık başlatıyordu. Aynı kusur `RequestIDMiddleware`'de de vardı:
istemcinin `X-Request-ID` değeri olduğu gibi yankılanıyor ve ayrıca **log'a**
yazılıyordu (log sahteciliği: tek satırda iki sahte olay üretilebilirdi).

**Kök neden.** `app/api/v1/chat.py::_ascii_header` (satır 77) yalnız
`.encode("ascii", "replace")` yapıyordu; `\n` ASCII olduğu için geçiyordu.

**Düzeltme.** İki yerde de aynı temizlik: `ch >= " " and ch != "\x7f"` koşulunu
sağlamayan her karakter atılır, sonra ASCII'ye çevrilir, kenar boşlukları kırpılır
ve uzunluk sınırlanır (başlık 120, `X-Request-ID` 128 karakter).

```python
def _ascii_header(value: str, limit: int = 120) -> str:
    cleaned = "".join(ch for ch in value if ch >= " " and ch != "\x7f")
    return cleaned.encode("ascii", "replace").decode("ascii").strip()[:limit]
```

**Kilit test.** `test_model_response_headers_do_not_allow_header_injection` ve
`test_request_id_header_is_sanitized_before_being_echoed`
(`tests/test_model_resolution.py`). İkincisi `"abc\u0001def"` gönderir ve yanıtta
kontrol karakterinin kalmadığını doğrular.

---

### S-04 — Bozuk parametre isteği tamamen düşürüyordu 🟠

**Belirti (ölçüldü).**

| Gönderilen | Eski sonuç |
|---|---|
| `temperature: 2.5` | `422` "Input should be less than or equal to 2" |
| `temperature: -1` | `422` |
| `top_p: 5` | `422` |
| `n: 3` | `400` "Only n=1 is supported by this upstream provider." |
| `n: 0` | `422` |
| `max_tokens: 0` / `-5` | `422` |
| `stop: [9 dizi]` | `422` "At most 8 stop sequences are supported." |
| `response_format: "json"` | `422` "Input should be a valid dictionary" |
| `seed: "abc"` | `422` |
| `presence_penalty: 99` | `422` |

**Neden önemli.** S-01 model **adı** hakkındaydı; bu bulgu model
**parametreleri** hakkında ve aynı hedefi vuruyor: `base_url` + anahtar doğru, istek
anlamlı, ama istemci kütüphanesi `temperature`'ı `2.5` gönderiyor ya da
`response_format`'ı dize olarak yazıyor → depo **hiç cevap vermiyor**.
`response_format: "json"` özellikle yaygın: OpenAI şeması `{"type": "json_object"}`
ister ama pek çok el yazması istemci dize gönderir.

**Düzeltme.** `app/schemas/openai.py::ChatCompletionRequest` hoşgörülü doğrulayıcılarla
donatıldı. İlke: **aralık hataları kırpılır, şema ihlalleri reddedilir.**

| Doğrulayıcı | Ne yapar |
|---|---|
| `_coerce_numbers` (satır 188) | `"0.7"` → `0.7`; `"high"` gibi hiç sayı olmayan değer → **düşer** (422 üretmez) |
| `_clamp_ranges` (satır 218) | `_PARAM_BOUNDS` (satır 117) sınırlarına kırpır: `temperature` 0–2, `top_p` 0–1, `presence/frequency_penalty` −2–2, `n` → 1, `max_tokens` ≥ 1 |
| `_coerce_stop` (satır 241) | 8'den uzun liste kırpılır (`_MAX_STOP_SEQUENCES`), boş değerler düşer |
| `_coerce_response_format` (satır 249) | `"json"` → `{"type":"json_object"}`, `"text"`/`"none"` → `{"type":"text"}`; tanınmayan → düşer |
| `_coerce_stream` | `"yes"`/`"1"`/`"on"` → `True` |

Her kırpma **loglanır** (`request_params_coerced`, `_log_coerced`, satır 131) —
sessiz kırpma operatör için tanı koyulmaz olurdu; istemci `temperature=9` gönderip
`2.0` davranışı gördüğünde nedeni bu satır söyler. Loglanan değerler 80 karaktere
kırpılır (düşmanca uzun girdi logu şişirmesin).

**Kırpılan değer gerçekten sağlayıcıya gidiyor mu?** Evet ve testle kilitli:
`test_clamped_values_are_what_reaches_the_provider` taklit edilmiş Groq yuvasına
inen gövdeyi yakalar ve `temperature == 2.0`, `top_p == 1.0`,
`response_format == {"type": "json_object"}` olduğunu doğrular.

**Sınır nerede?** Hoşgörü parametrelerle sınırlıdır; gövde OpenAI biçiminde
olmalıdır. `test_schema_violations_are_still_rejected` şunları `422/400` olarak
kilitler: eksik `messages`, `messages:"x"`, `model` alanının hiç olmaması, geçersiz
rol, `messages:[]` (400, iş kuralı). Ayrıca `UNSUPPORTED_PARAMS=error` diyen
operatörün seçimi kırpmanın **üstündedir**
(`test_unsupported_param_error_policy_still_wins`): kırpma aralığı düzeltir, bu
politika parametrenin hiç gönderilmemesini ister; ikisi çelişmez.

**Savunma katmanı korundu.** `app/adapters/openai_to_upstream.py:62`'deki `n > 1`
kontrolü duruyor: doğrulayıcılar `model_construct` ile atlandığında (iç çağrılar)
ikinci bir ağ olarak çalışır. `tests/test_adapters.py`'deki iki vaka bu ayrımı
belgeler (`test_n_greater_than_one_is_clamped_instead_of_rejected`,
`test_validate_still_rejects_n_greater_than_one_when_validators_are_bypassed`).

---

### S-05 — `/health` "ok" derken sohbet `503` veriyordu 🟡

**Belirti (ölçüldü).**

```
GET  /health   → 200 {"status":"ok", ...}        # filo: 0 yuva
GET  /readyz   → 503 {"status":"not_ready","issues":["fleet_provider_missing"]}
POST /v1/chat/completions → 503 "The free provider fleet is not configured or enabled…"
```

**Neden önemli.** `/health` kimlik doğrulamasızdır ve uptime panolarının okuduğu
uçtur. Tek bir isteği bile cevaplayamayan bir dağıtım "ok" görünüyordu: pano yeşil,
çağrı sahibi hata alıyor. Bu, *"kesinlikle cevaplasın"* hedefinin **izlenebilirlik**
ayağındaki kırılma — arızayı fark edecek sistem arızayı görmüyor.

**Kök neden.** `app/api/v1/health.py::health()` durumu yalnız devre kesiciye
(`BreakerState`) bağlıyordu. Filonun yapılandırması ve `/readyz`'in hesapladığı
dağıtım eksikleri bu uçta hiç görünmüyordu.

**Düzeltme.** `/health` artık `/readyz` ile **aynı** hesabı paylaşır:

```jsonc
{
  "status": "ok" | "degraded",     // kesici OPEN, eksik var ya da cevap yolu yok → degraded
  "can_answer": false,             // filo mu hedef site mi cevap verebiliyor?
  "fleet": {"enabled": false, "slots": 0, "slot_names": [], "can_answer": false},
  "readiness": {"ready": false, "issues": ["fleet_provider_missing"]}
}
```

- `readiness.issues` birebir `_deployment_issues()` çıktısıdır: iki ayrı doğruluk
  kaynağı yoktur, dolayısıyla iki uç çelişemez
  (`test_readyz_and_health_agree_across_configurations` altı yapılandırmada bunu
  dener).
- `can_answer` iki cevap yolunu da kapsar: `TARGET_AGENT_ONLY=false` iken filo boş
  olsa bile istekler hedef siteden cevaplanır, bu yüzden `can_answer: true` kalır
  (`test_health_stays_ok_when_the_target_site_can_answer`).
- Gizli değer sızmaz: yuva **adları** paylaşılır (`groq-1`), anahtarlar paylaşılmaz
  (`test_health_never_leaks_secrets` gövdede `SIZMA-GROQ` arar).
- HTTP kodu her zaman `200`: `/health` teşhis ucudur, alarm üretmez. Liveness
  `/healthz`, readiness `/readyz`'dedir.

**İlk prob notuna dair dürüst düzeltme.** Taramanın erken aşamasında
"`/readyz` `200` dönerken sohbet `503` veriyor" şüphesi kaydedilmişti. §2.3'teki
**32 kombinasyonluk matris** ve **8 "yalnız ikinci hesap" durumu** bu şüpheyi
**çürüttü**: `/readyz` ile gerçek filo durumu ölçülen her durumda tutarlı.
(İkinci hesap senaryoları özellikle denendi çünkü `/readyz`'in statik kontrolü
`*_2` alanlarını atlıyor olabilirdi; atlamıyor.) Gerçek kusur `/health`'te idi ve
yukarıdaki gibi düzeltildi.

---

### S-06 — Telegram döngüsünde sabit 5 sn yeniden deneme 🟡

**Belirti.** `app/telegram/bot.py::run()` hem başlangıç yapılandırmasında
(`configure_polling`) hem polling döngüsünde hatadan sonra `await asyncio.sleep(5)`
diyordu. Sonuçları:

1. **Kalıcı hata ayırt edilmiyordu.** Token iptal edildiğinde Telegram `401` döner;
   bot sonsuza dek 5 sn'de bir `getUpdates` çağırır ve hata yalnız `warning`
   seviyesinde kalırdı. Operatör kalıcı arızayı geçici gürültüden ayıramazdı.
2. **`retry_after` yok sayılıyordu.** `429` gövdesinde
   `{"parameters": {"retry_after": N}}` gelir — Telegram'ın *tam da yavaşla* talebi.
   Bot aynı hızda denemeye devam ediyordu.
3. **Jitter yoktu.** Sabit bekleme, birden çok kopya çalıştığında hepsinin aynı
   anda uyanması demek (thundering herd).
4. **Kurtarma görünmüyordu.** Arıza geçince hiçbir iz bırakılmıyordu; "kaç tur
   başarısız oldu" sorusu logdan cevaplanamıyordu.

**Düzeltme.**

- `TelegramPollRejected` (satır 708): durum kodu + `retry_after` taşıyan tipli hata,
  `permanent` özelliği `401/403/404` için `True`.
- `poll_once`: `4xx/5xx` gövdesinden `retry_after` çözümlenir
  (`_POLL_RETRY_AFTER_MAX = 300` ile sınırlı); gövde çözülemezse (ör. HTML `502`)
  hata yine tipli ve durum kodludur.
- `_retry_delay` (satır 3738): Telegram'ın `retry_after` değeri bağlayıcıdır; yoksa
  **tam jitter'lı üstel geri çekilme** (`app/utils/backoff.py::full_jitter_delay`,
  depo içinde zaten kullanılan yardımcı): taban `_POLL_BASE_DELAY = 2 sn`, tavan
  `_POLL_MAX_DELAY = 120 sn`, zemin `_POLL_MIN_DELAY = 1 sn`. Zemin şart: full
  jitter `0`'a çok yakın değer üretebilir ve kalıcı bir hatada sıkı döngüye
  dönüşür.
- `_start_polling` (satır 3751): başlangıç yapılandırması da aynı politika ile
  yeniden denenir; `401/403/404` burada da `error` seviyesindedir
  (`telegram_configuration_rejected`).
- `run()` (satır 3784): döngü **asla kendiliğinden ölmez**; sayaç ilk başarıda
  sıfırlanır ve `telegram_poll_recovered` loglanır. `offset` hata arasında korunur
  (mesajlar yeniden işlenmez).

**Kilit testler** (`tests/test_telegram_resilience.py`, 18 vaka): bekleme
sınırları/jitter varlığı/zemin, `retry_after`'ın üstünlüğü ve tavanı, kalıcı–geçici
sınıflandırması, `429` sonrası kurtarma (`slept == [17.0, 17.0]`), sürekli `401`
altında üç tur boyunca yeniden deneme, başlangıç yapılandırmasının geri çekilerek
düzelmesi, bozuk güncellemenin döngüyü düşürmemesi, `offset`'in korunması.

> **Test hijyeni notu:** bu dosyadaki her `asyncio.sleep` yaması `_MAX_SLEEPS = 12`
> sınırında `CancelledError` üretir. Sebep: ilk sürümde yanlış `Settings` sınıfı
> kullanıldığı için döngü hiç düzelmedi ve **test paketi 600 sn'de asılı kaldı**.
> Sonsuz döngü sınayan bir test, hatayı *hızlı başarısızlıkla* değil *kilitlemeyle*
> bildirmelidir.

---

## 4. Yeni model sözleşmesi (tek yerde)

```
istemci model dizesi
  ├─ 1. tam eşleşme / takma ad         (config/models.yaml + filo kayıtları)
  ├─ 2. sağlayıcı öneki soyulmuş hâli   (openai/…, groq/…, @cf/…)
  ├─ 3. görev anahtar kelimesi          (web · vision · code · deep · fast)
  └─ 4. varsayılan profil: fleet        ← hiçbir istek burada cevapsız kalmaz
```

| Env | Varsayılan | Etki |
|---|---|---|
| `UNKNOWN_MODEL_POLICY` | `fallback` | `error` → bilinmeyen ad `404` (düz ve akış) |
| `EXPOSE_FLEET_MODELS` | açık | `GET /v1/models` gerçek filo modellerini ve aile kayıtlarını listeler |

**İstemcinin görebileceği başlıklar** (CORS `expose_headers` bunları içerir, yani
tarayıcıdaki istemciler de okuyabilir):

```
x-apiwrapper-model: fleet
x-apiwrapper-model-requested: gpt-4o
x-apiwrapper-model-strategy: default_profile
```

Sabitlenen (`pin`) bir yuva görsel girdiyi kabul etmiyorsa **pin gevşetilir** ve
çok modlu yuvalara geçilir: cevabın gelmesi, pine sadakatten önce gelir
(`test_pinned_slot_relaxes_for_images`).

---

## 5. Doğrulanan doğru davranışlar (değiştirilmedi)

Bulgu olmayan ama ölçülüp **doğru** bulunan davranışlar; bir sonraki turda
yanlışlıkla bozulmasınlar diye kaydedildi.

### 5.1 Gövde doğrulama

| İstek | Sonuç | Not |
|---|---|---|
| Bozuk JSON | `422` | OpenAI biçiminde hata zarfı |
| `messages` yok | `422` | |
| `messages: []` | `400` | iş kuralı, şema değil |
| `messages: "x"` | `422` | |
| `[{"role":"user"}]` (içerik yok) | `200` | boş içerik geçerli |
| Geçersiz `role` | `422` | |
| Boş gövde | `422` | |
| 500 mesaj | `413` "Too many messages: 500 > 400." | `BodyLimitMiddleware` |

### 5.2 Yönlendirme ve yetki

| İstek | Sonuç |
|---|---|
| Boş / yanlış `Authorization` | `401` |
| `x-api-key` başlığı | `200` (alternatif şema destekli) |
| `/chat/completions` (`/v1` olmadan), sondaki `/` | `200` |
| Bilinmeyen yol | `404` + rota ipuçları |
| `POST` rotasına `GET` | `405` |
| `OPTIONS` | `200` (CORS ön istek) |
| `/v1/models` anahtarsız | `401` |
| `/health`, `/readyz`, `/healthz` anahtarsız | `200`/`503` (bilerek açık) |
| `/metrics` anahtarsız | **`401`** — üretim varsayılanı `metrics_require_auth=True` |
| `/v1/admin/*` anahtarsız | `401` |

> **Prob notu düzeltmesi:** erken bir koşuda "`/metrics` kimlik doğrulamasız"
> kaydedilmişti. Bu, `tests/conftest.py::make_settings`'in **test kolaylığı için**
> `metrics_require_auth=False` ve `rate_limit_enabled=False` vermesinden kaynaklanan
> bir fikstür artefaktıydı; üretim varsayılanı `True`'dur ve ölçüldü (`401`).

### 5.3 Failover

| Senaryo | Sonuç |
|---|---|
| `groq-1` → `401` | sonraki yuva → `200` (akış ve düz) |
| `groq-1` → `400` | yuva içinde bir kez `minimal=True` ile yeniden deneme, sonra sonraki yuva → `200` |
| Tüm yuvalar `503` | düz → `502 upstream_failure`; akış → `200` + SSE hata + `[DONE]` |
| `/v1/ask` bilinmeyen/eksik model | `200 {"status":"done", …}` |
| `/v1/ask` istemcinin kendi hatası | sayaçlara *kesinti* olarak yazılmaz |

### 5.4 Telegram

`ask_wrapper` isteği `stream:false` ile gönderir ve zaman aşımı / HTTP hatası /
`200` olmayan durum / çözümlenemeyen JSON hâllerinin hepsini ayrı işler. Bu yüzden
S-02'den **etkilenmiyordu**; yine de S-02 düzeltildi, çünkü aynı kapıyı kullanan
dış istemciler etkileniyordu.

---

## 6. Düzeltilmeyenler / sonraki tur

Bilerek dışarıda bırakıldı; her biri için gerekçe ve öneri:

| # | Konu | Neden şimdi değil | Öneri |
|---|---|---|---|
| 1 | `GuardedStreamingResponse` başlık sonrası hatayı `5xx`'e çeviremez | HTTP protokolünün sınırı, kusur değil | Akış yolunda her ret **SSE olayı** olarak yazılmaya devam etsin (yapılıyor) |
| 2 | `model` alanı hiç yoksa `422` | Gövde OpenAI biçiminde değil; alan uydurmak istemcinin hatasını gizler | Değişmesin. İstemciye hata zarfında `param: "model"` dönüyor |
| 3 | `/v1/admin/providers` ve `/v1/admin/config` sıradan `API_KEYS` anahtarıyla erişilebilir | Ayrı bir "admin anahtarı" kavramı bu sürümde yok; uçlar gizli değer sızdırmıyor (ölçüldü: `admin/config` gövdesinde anahtar yok) | İstenirse `ADMIN_API_KEYS` ayrımı eklenmeli; karar operatörün |
| 4 | `mypy tests/…` → `tests/conftest.py:64` kaynaklı 14 hata (`**dict[str, object]`) | CI yalnız `mypy app` koşuyor; üretim kodu temiz | `make_settings` imzası `**overrides: Any` yapılınca kaybolur |
| 5 | `app/autopilot/orchestrator.py` (3159 satır) ve `app/api/v1/autopilot.py` **denetlenmedi** | Bu turun bütçesi dış istek yoluna harcandı | Sonraki turda aynı yöntemle: prob + sözleşme testi |
| 6 | `app/telegram/bot.py` 3758 satır; komut dağıtıcısı tek dosyada | Çalışıyor ve testli; bölme riski faydasından büyük | Yeni komut eklerken dosyayı değil **modülü** büyütmeyi düşün |

---

## 7. Regresyon kapıları

Yerel kapılar CI ile birebir aynı (`.github/workflows/ci.yml`: Python 3.10/3.11/3.12
+ üretim imajının içinde testleri yeniden koşan Docker işi):

```bash
cd /home/user/ApiWrapper
.venv/bin/ruff check app tests scripts          # lint (satır 100; E,F,I,UP,B,C4,SIM; B008 yok)
.venv/bin/mypy app                              # tip
.venv/bin/python -m pytest -q --no-header -p no:cacheprovider   # ~81 sn
```

Bu turun eklediği dosyalar:

| Dosya | Vaka | Ne kilitler |
|---|---|---|
| `tests/test_model_resolution.py` | 55 | S-01, S-02, S-03 + çözümleme sırası, gerçek model sabitleme, iki hesap dengesi, aile yönlendirme, vitrin |
| `tests/test_request_param_tolerance.py` | 53 | S-04: kırpma sınırları, uçtan uca cevap, sağlayıcıya giden gövde, şema ihlallerinin hâlâ reddi |
| `tests/test_health_consistency.py` | 6 | S-05: `/health` ↔ `/readyz` tutarlılığı, gizli değer sızmaması |
| `tests/test_telegram_resilience.py` | 18 | S-06: geri çekilme, `retry_after`, kalıcı/geçici ayrımı, döngünün ölmezliği |

Mevcut testlerde yapılan sözleşme göçü (bilerek; geri alınmamalı):
`tests/test_api.py` (katı politika için `strict_client` fikstürü eklendi),
`tests/test_ask.py`, `tests/test_queue_integration.py` (hayalet model `404` vakası →
boş içerik `400`), `tests/test_adapters.py`.

---

## 8. Canlıya alma kontrol listesi

1. **Env'i doğrula.** Beş aile × iki hesap doldurulmuş mu?
   `GROQ_API_KEY[_2]`, `NVIDIA_API_KEY[_2]`, `CLOUDFLARE_API_KEY[_2]` +
   `CLOUDFLARE_ACCOUNT_ID[_2]`, `GEMINI_API_KEY[_2]`, `OPENROUTER_API_KEY[_2]`,
   `EXA_API_KEY`. `TARGET_AGENT_ONLY=true`, `FLEET_ENABLED=true`.
2. **`GET /readyz` → `200`.** `503` ise `issues` listesi tam olarak neyin eksik
   olduğunu söyler (`fleet_provider_missing`, `fleet_disabled`, `api_keys_missing`,
   `default_model_missing`, …).
3. **`GET /health` → `"status":"ok"` ve `"can_answer": true`.** `fleet.slot_names`
   beklenen yuvaları (ör. `groq-1 … gemini-2`) listeliyor mu?
4. **Dış istemci provası — bu turun ana senaryosu.** Anahtarı ve `base_url`'i bilen
   bir istemci **yanlış model adıyla** istesin:
   ```bash
   curl -sS $BASE/v1/chat/completions -H "Authorization: Bearer $KEY" \
     -H 'content-type: application/json' \
     -d '{"model":"gpt-4o","messages":[{"role":"user","content":"merhaba"}]}' -i
   ```
   Beklenen: `200`, gövdede içerik, başlıklarda `x-apiwrapper-model: fleet` ve
   `x-apiwrapper-model-strategy: default_profile`.
5. **Akışlı prova.** Aynı isteğe `"stream": true` ekle: ilk satır `data:` ile
   başlamalı, son satır `data: [DONE]` olmalı. **Boş gövde = S-02 geri gelmiş.**
6. **Parametre provası.** `"temperature": 9, "response_format": "json"` ile iste:
   `200` dönmeli, log'da `request_params_coerced` görünmeli.
7. **Katı kip isteniyorsa** `UNKNOWN_MODEL_POLICY=error` ver ve 4. adımı tekrarla:
   bu kez `404 model_not_found` (akışta da `404` + `application/json`) beklenir.
8. **Telegram.** `telegram_bot_started` → `telegram_command_menu_configured` loglarını
   gör; `/ping` ve `/saglayicilar` komutlarını dene. `telegram_poll_rejected`
   `permanent=true` görürsen token iptal edilmiştir: yeniden deneme düzeltmez.
