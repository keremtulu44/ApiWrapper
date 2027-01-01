# Kod incelemesi — 2027-01-01

Kapsam: `app/core/config.py`, `app/providers/*`, `app/services/*`, `app/api/v1/*`,
`scripts/verify_fleet.py`, `tests/*`, env şablonları. §1 bu committe **düzeltildi**,
§2 sıradaki işler (kod değişmedi, gerekçesiyle), §3 stil/küçük şeyler.

---

## 1. Bu committe düzeltilenler

### 1.1 `/testapi` "TimeoutError" ölü demek değildi (senin test çıktındaki asıl kök neden)
`app/api/v1/admin.py` her yuvayı **sabit 12 saniye** ile sınırlıyordu
(`asyncio.wait_for(collect_text(), timeout=12.0)`). Düşünerek üreten bir model
12 sn'yi aşınca istisna `TimeoutError` olarak, `reachable: false` ile
raporlanıyordu — yani **yavaş** bir yuva **ölü** gibi görünüyor, "aktif filoda
değil" satırıyla birlikte. 2027-01-01 çıktındaki `GEMINI-2 · gemini-4-hydrogen ·
TimeoutError` bu koddur; `gemini-1 · gemini-helium · 4,8 sn` aynı ailenin
çalıştığını gösteriyordu.

Yaptığımız:
- `FLEET_PROBE_TIMEOUT_SECONDS` (varsayılan **30 sn**) — panel/`.env` ile ayarlanır.
- Zaman aşımı artık **ayrı** `error_type: "probe_timeout"` ve `reachable: true` ile
  döner; detay metni hangi ayarı yükseltmen gerektiğini söyler.
- Yine de sağlık önceliği kuralı gereği `gemini-2` varsayılanı, aynı anahtarla
  daha önce **çıktı üretmiş** `gemini-3.5-flash-lite` oldu. 2027-01-01 (2) commitinde
  `gemini-4-hydrogen` **katalogdan da çıkarıldı**: kart durdukça `/v1/models`
  ölü bir kimliği "seçilebilir" gösteriyor ve sohbet failover'ı ona da düşüyordu.
  Uzun probe ile tekrar denenmek istenirse (`/testapi gemini-2` +
  `FLEET_PROBE_TIMEOUT_SECONDS=90`) kart geri eklenebilir.

### 1.2 Anahtarsız yuvalar aynı kota kesesini paylaşıyordu
Günlük kota **anahtar parmak izi** ile sayılıyor (`DailyQuotaLedger`).
`key_fingerprint("")` boş anahtarın SHA-256'sıdır ve anahtarsız **bütün** yuvalar
için aynı değeri üretir: Kilo (tavan 0) ile Pollinations (tavan 90) aynı keseye
düşüyor, ileride anahtarsız yuva eklenirse sayaçlar birbirine yazılacaktı.
Düzeltme: `daily_quota.slot_fingerprint(provider)` — anahtar varsa onu, yoksa
`anonymous:{sağlayıcı}` imzasını kullanır. Router ve `build_fleet_router` artık
**aynı** fonksiyonu çağırır (önce ikisi ayrı hesaplıyordu). Test:
`test_anonymous_slots_do_not_share_one_daily_budget`,
`test_slot_fingerprint_separates_keyless_providers`.

### 1.3 Yuva tanımı üç ayrı yerde elle tutuluyordu → tek tablo
Aynı bilgi dört yerde duruyordu: `build_fleet_router` içinde 10 elle yazılmış
`OpenAICompatProvider(...)` bloğu, `admin.provider_status` içinde iki sözlük
(`configured`, `models_by_slot`), `/v1/admin/config` içinde üç ayrı elle liste
(`rpm_per_slot`, `output_cap`, `configured_slots`) ve `_ALL_LLM_PROVIDER_SLOTS`
tuple'ı. Yeni sağlayıcı eklemek 6 dosyada kopyala-yapıştır demekti; birini
unutmak panelde `None`/eksik yuva olarak ortaya çıkıyordu.

Yaptığımız: `app/providers/__init__.py:FLEET_SLOTS` (dataclass: yuva adı,
sağlayıcı anahtarı, anahtar/model alan adları, `account_field`, `anonymous`,
`auto_attach`). Panel, probe, RPM/günlük tavan ve çıktı tavanı bu tek
tablodan türetilir (`provider_rpm_limit`, `provider_daily_cap`, `output_cap`).
Testler artık "elle sayılan 9 yuva" yerine tabloyu doğruluyor.

### 1.4 `MODEL_FIELDS` her sağlayıcıda 2 yuva olduğunu varsayıyordu
`{provider}_model` ve `{provider}_model_2` çiftleri sabit listeden üretiliyordu.
Tek yuvalı bir sağlayıcı eklersen `COHERE_MODEL_2` **okunmayan ama var görünen**
bir ad üretirdi (tam da `test_env_example`'ın yakaladığı sürüklenme). Artık
`PROVIDER_SLOTS: dict[sağlayıcı, yuva_sayısı]` tek kaynak; `slot_names()` /
`all_slot_names()` oradan türetiyor.

### 1.5 Anahtarsız trafik varsayılan olarak kapalı
Kilo ve Pollinations anahtar istemeden çalışıyor; ama bir deploy'un haberi olmadan
kullanıcı metinlerini üçüncü taraflara (prompt kaydeden uçlar!) göndermesi kabul
edilemez. `FLEET_ALLOW_ANONYMOUS_SLOTS=false` varsayılanı bu izni operatöre bırakır.
Ayrıca `OpenAICompatProvider(allow_anonymous=True)` artık `Authorization`
başlığı **göndermez** (sahte `Bearer anonymous` yerine).

### 1.6 `PROVIDER_ORDER` semantiği netleşti
`FleetRouter` yuvaları `order` üzerinden süzüyor; ama `build_fleet_router` bir
dönem "yapılandırılmış her yuvayı" sıraya ekliyordu — bu, `PROVIDER_ORDER`ı bir
**izin listesi** olarak kullanan davranışı (ve `/readyz` testini) sessizce
bozdu. Geri aldık: izin listesi kuralı korundu, istisna yalnız `auto_attach`
bayraklı OpenRouter yuvaları (eskisi gibi). Denetim amaçlı tam liste gezintisi
`POST /v1/admin/providers/test` ve `verify_fleet.py --all` işidir.

### 1.7 Yetenek sınıflandırması koda işlendi (hızlı / güçlü / görsel)
`CatalogModel` artık `tier` + `vision` + `code` taşıyor; `/v1/models`
kartlarında `tier`, `vision`, `code`, `capabilities` alanları var ve
`GET /v1/models?tier=fast&vision=true&code=true&provider=zai` ile **istemci tarafında**
filtrelenebiliyor (doldurulmamış alanlar yanıttan düşer, OpenAI istemcileri
bozulmaz). `/v1/admin/config` katalog dağılımını (`tier_counts`) ve
`anonymous_slots_allowed` bayrağını gösterir.

### 1.8 Doğrulama aracı model bazlı çalışmıyordu
`scripts/verify_fleet.py` her yuvayı yalnız **kendi varsayılan modeli** ile
deniyordu; katalogdaki 41 kimliğin geri kalanı (ve 404/410 riski) görülmüyordu.
Eklenen bayraklar: `--all` (izin listesi dışındaki yuvalar), `--catalog`
(yuva başına tüm model kimlikleri), `--vision` (1×1 PNG ile görsel yol).
Çıkış kodu sözleşmesi aynı.

### 1.9 Her 429 "kota" sayılıyordu (Z.ai 1305 olayı)
`openai_compat` hata gövdesini **metne gömüyordu** (`Provider returned HTTP 429:
{"error":{"code":"1305",…}}`) ve router yalnız HTTP durumuna bakıyordu; sağlayıcının
iş kodu string içinde kayboluyordu. Sonuç: Z.ai'nin platform yükü yanıtı (`1305`) ile
hesabımızın limiti (`1302`) aynı cezayı alıyordu — sağlıklı bir yuva 60 sn
cooldown'a giriyor, kardeş modelleri de denenmiyordu.

Düzeltildi:
- `ProviderError.upstream_code` + `OpenAICompatProvider._error_code()`: HTTP gövdesi,
  JSON yanıtı ve SSE içi `error` nesnesinden kod çıkarılır (kod yoksa davranış eskisi).
- `app/providers/base.is_busy_error()`: ölçüt önce **kod**, sonra durum; `401/403`
  hangi kodla gelirse gelsin kalıcıdır. Tanımadığımız kod en koyu yoruma düşer.
- `_record_catalog_failure()` busy dalı: yuva cooldown'a girmez, yalnız
  `(yuva, model)` 15 sn çekilir (`_cooldown_seconds` busy dalı) → katalog failover
  kardeş modelleri denemeye devam eder.
- `FLEET_BUSY_RETRY=1`: aynı (yuva, model) bir kez daha denenir (`_stream_catalog`
  içinde `index -= 1`); tavan 3'te sıkıştırılır, deneme bütçesi `budget`ten düşer.
- `FLEET_SLOT_CONCURRENCY=zai-1=1,zai-2=1` → `FleetRouter(concurrency_limits=…)`:
  eşzamanlılık tavanı artık **yuva bazında** ezilebiliyor (Z.ai bedava flash ≈ 1).
- Z.ai/BigModel raporlarına göre UA'sız istekler de 1305 alabiliyor → tüm
  OpenAI-uyumlu istekler `USER_AGENT` ile gidiyor (`python-httpx` varsayılanı yerine).
- Görünürlük: `/testapi` satırları `upstream_code`, `error_type: upstream_busy`,
  `retryable` taşıyor; `verify_fleet.py` `transient` alanını ve insan çıktısında
  `· kod 1305 · geçici (uç yükü)` yazısını basıyor.
- Test: `tests/test_busy_upstream.py` (12 test) — kod ayrıştırma, 1305/1302/1308
  ayrımı, yuva değil model cezası, yuva bazlı eşzamanlılık, panel satırı.

---

## 2. Sıradaki öneriler (bilinçli olarak bu committe yapılmadı)

1. **Görsel yuvalar `VISION_SLOTS`ta elle tutuluyor.** Neden elle: görsel
   trafik, **canlı doğrulanmış** yuvalara gitmeli; catalogdaki `vision=True`
   bir iddiadır, kanıt değil. Öneri: `verify_fleet.py --vision` başarılı
   olduktan sonra `nvidia-1`, `zai-2`, `requesty-1`, `kilo-1` eklensin; uzun
   vadede `FLEET_SLOTS`a `vision_verified: bool` alanı konulursa liste ile
   katalog tek yerde birleşir.
2. **Kota yalnız istek sayıyor, token saymıyor.** `DailyQuotaLedger.record()`
   tokenları da saklıyor ama hiçbir tavan onları kullanmıyor. Cloudflare
   neuron, Requesty/NVIDIA token sayar; `*_DAILY_TOKENS_PER_SLOT` eklenirse
   uzun bağamlı bir gün ekonomik olarak da korunur (bugün yalnız 429'a tepki
   veriliyor).
3. **Cooldown süreç-ömrü.** Günlük sayaç `STATE_DIR/fleet_quota.json`da
   duruyor, ama `ProviderState.cooldown_until` `time.monotonic()` tabanlı ve
   Render uyanışında sıfırlanıyor: uyumadan önce 401 yiyen bir yuva uyanır
   uyanmaz tekrar denenir. Duvar saatiyle (`time.time`) yazılırsa uyanışta
   korunur — küçük değişiklik, gerçek kazanç.
4. **`GROQ_DAILY_PER_SLOT=1000` optimist.** Groq'un yeni dokümanı model başına
   **100 RPD** diyor (§5'teki çelişki belgeli). Yerel tavan gerçek hakka göre
   10 kat yüksekse filo günün ikinci yarısında 429 fırtınası yaşar. Öneri:
   canlı yanıt başlıklarından (`x-ratelimit-remaining-*`) ölçüp tavanı ona göre
   düşürmek; en azından 2027-01 içinde başlık okuma `openai_compat`te
   yakalanıp loglanmalı.
5. **Probe kota harcıyor.** 17 yuva × 1024 token, `/testapi` her çağrısında.
   Öneri: `?light=true` (64 token, yalnız HTTP 200 + ilk bayt) ve son başarılı
   denemenin zaman damgasını `/admin/providers` içinde göstermek
   (`last_success_at`), böylece Telegram kartı "ne zaman doğrulandı" der.
6. **İki şablon aynı sırayı kopyalıyor.** `.env.example` ve
   `env.mobile.example` aynı `PROVIDER_ORDER` dizisini taşıyor; `test_env_example`
   değer eşitliğini yalnız `.env.example` için denetliyor. Öneri: iki şablonun
   ortak anahtarlarını karşılaştıran bir test (veya birini diğerinden türetmek).
7. **`_default_if_blank_primary_model` ölü kod** (`app/core/config.py`): model
   adları zaten ortamdan okunmuyor (`MODEL_FIELDS` ayıkliyor), bu validator
   "boş gelirse varsayılana düşür" diyor ama boş değer ancak doğrudan
   `Settings(gemini_model="")` ile gelebilir (testler). Ya kaldırılsın ya da
   testte "boş verilirse koddaki varsayılana döner" davranışı açıkça asserted
   edilsin; şu haliyle "model adı env'den gelir" izlenimi veriyor.
8. **`app/telegram/bot.py` 1.636 satır.** Komut işleyicileri / medya /
   bülten-hatırlatma / yardım metinleri ayrı modüllere bölünürse test okunurluğu
   artar (mevcut testler davranışı kapsıyor; bölme mekanik).
9. **Katalog, yuvaya değil sağlayıcı tipine göre deneniyor.** `stream_model`
   aynı sağlayıcının **diğer hesabında** da modeli dener; iki hesabın
   yetkileri farklıysa (biri görsel erişimli) gereksiz 403/404 turu olur.
   `FleetSlotSpec.models` çoklu kimlik alacak şekilde genişletilip
   "bu yuvada denenir" listesi yuva bazına indirilebilir.

---

## 3. Küçük notlar

- `pyproject.toml` üst sınırları bilinçli kilitli (rebuild'de majör atlama
  riski) — iyi; `requirements.lock` üretim imajıyla aynı küme.
- CI üç Python sürümünde koşuyor ve `respx` ile ağsız testler var; yeni
  sağlayıcılar için **sözleşme testi** (base URL + `Authorization` yokluğu +
  payload) `respx` ile eklenebilir — şu an anonim/kartsız akışını yalnız benim
  eklediğim `test_anonymous_slots_*` testleri kilitliyor.
- `MODEL_FIELDS` + `ignored_model_env()` + `test_model_names_come_only_from_code`
  üçlüsü, panelde kalan eski model adının yuvayı öldürmesini engelleyen en
  değerli koruma; yeni sağlayıcılarda da otomatik kapsandı.
- Gizlilik: hata gövdelerinde anahtar temizliği (`_scrub`, `[redacted]`) ve
  probe sonuçlarında anahtar dönmemesi korunuyor; eklenen
  `probe_timeout` detayı da secret içermiyor.


---

## 4. 2027-01-01 (2): sessiz başarısızlık üreten beş ayar hatası

Kullanıcı "kod sorunu varsa onu çöz" dedi; yeni özellik yok, yalnız mevcut
sözleşmelerin koda doğru işlenmesi. Beşinin de ortak yanı: **hiç log vermeden**
filoyu topal bırakıyorlardı.

| # | Hata | Etkisi | Düzeltme |
|---|---|---|---|
| 1 | `FLEET_MAX_ATTEMPTS_PER_REQUEST=0` belgede "0 = sınırsız", kodda `budget == 0` ile **hiç denemeden** dönüyor | O değeri giren kurulumda her istek 503 | `stream()` ve `_stream_catalog()`ta `0` gerçekten sınırsız; test: `test_max_attempts_zero_means_unlimited` |
| 2 | `PROVIDER_ORDER`daki çıplak/eski adlar (`groq`) `FleetRouter`da sessizce eleniyor | 2026-12 öncesi panel değeri = **sıfır yuva**, filo tamamen durur; `/testapi` bunu gizliyor (probe tüm yuvaları kendisi ekliyor) | `normalize_slot_name()`: `groq`→`groq-1`, `groq 2`→`groq-2`; eşleşmeyen ad `fleet_provider_order_ignored` uyarısı + `provider_order_ignored` alanı |
| 3 | `PROVIDER_ORDER=` boş → izin listesi boş | Aynı sessiz outage | Boş değer `DEFAULT_PROVIDER_ORDER`a düşer (trafiği kapatmak = `FLEET_ENABLED=false`) |
| 4 | Mükerrer ad sıraya iki kez giriyor | Round-robin ağırlığı iki kat, panelde iki satır, `/readyz` iki sayar | Router'da tekilleştirme (sıra korunur) |
| 5 | `FLEET_BUSY_RETRY=3` router'da `min(2,...)` ile kırpılıyor; `/v1/models?code=true` filtresi **hiç yok** (kartta alan var, sorgu FastAPI'de yutuluyor) | Belgelenen ayar sessizce farklı değer; istemci "kod modeli" süzdüğünü sanıp 41 kartın tamamını alıyor | Clamp tek kaynak (0–3); `code` sorgu parametresi eklendi; `busy_retry`/`slot_concurrency`/`provider_order_ignored` artık `/v1/admin/config`te |

Ayrıca `/readyz` yeni bir sorun kodu veriyor: **`fleet_provider_order_excludes_all`** —
anahtarlar duruyor ama sıra hiçbir yuvayı bırakmıyorsa, operatör yanlış yere
(anahtarlara) bakmasın.

Kilit: `tests/test_config_traps.py` (18 test). `docs/FLEET.md`'deki bayat 8 yuvalık
`PROVIDER_ORDER` örneği de gerçek 15 yuvayla değiştirildi — kopyalayan kişi beş yeni
sağlayıcıyı filodan düşürüyordu.
