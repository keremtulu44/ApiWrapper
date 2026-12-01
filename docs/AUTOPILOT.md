# Otopilot (`max` ↔ Agent Mode) & Canlı 2-Hesap Yönetimi Kılavuzu

Bu modül (`app/autopilot/`), canlı `max` sohbet hattına (`app/upstream/*`) hiç dokunmadan:
1. Gündüz 2 ayrı Google hesabıyla (`upstream_curl` + `upstream_curl2`) `max` yük paylaşımı yapmanızı,
2. Akşam `/upstream_curl2 kapat` komutuyla 2. hesabın `max` bağlantısını ve keepalive görevini **kökten kesip** aynı 2. hesabı gece **Agent Mode** (`/agent_curl`) için çakışmasız kullanmanızı,
3. **Durumsuz (stateless) `max` modelini** Baş Yazılım Mimarı gibi konumlandırarak sandbox sahibi Agent Mode oturumuyla uçtan uca yazılım projeleri geliştirmenizi sağlar.

---

## 1. Gündüz Çift `max` ↔ Gece `max` + Agent Akışı (2 Google Hesabı)

Render üzerinde yeniden deploy atmadan (1. hesabın çalışan oturumunu sıfırlamadan) tüm cURL geçişleri doğrudan Telegram'dan canlı yapılır:

1. **Gündüz (`09:00 – 21:50` — Çift `max` Yük Paylaşımı):**
   - 1. ana hesap zaten çalışır; arızalanırsa `/upstream_curl` yazıp cURL'ü bölmeden yapıştırın, parçalar gidince `/bitir` yazın.
   - 2. hesabı gündüz `max`'a eklemek için `/upstream_curl2` yazıp `create-evaluation` cURL'ünü bölmeden doğrudan yapıştırın (Telegram otomatik 3–4 mesaja böler), ardından `/bitir` yazın. İstekler iki hesap arasında 50/50 bölünür.
2. **Akşam Geçişi (`22:00` öncesi — 2. Hesabı Agent'a Hazırlama):**
   - **`/upstream_curl2 kapat`** yazın.
   - Bu komut 2. hesabın HTTP/2 bağlantı havuzunu ve çerez kavanozunu (`aclose()`) kapatır, keepalive görevini durdurur ve bellekteki tüm 2. yuva kimliklerini siler. 1. ana hesap kesintisiz çalışmaya devam eder.
   - Kapatmayı unutup `/agent_curl` yapıştırırsanız bot çakışmayı yakalar ve önce `/upstream_curl2 kapat` yazmanızı hatırlatır.
3. **Gece (`22:00 – 07:00` TR — Agent Mode Proje Geliştirme):**
   - 2. Google hesabından aldığınız Agent `/api/chat/{id}/input` cURL'ünü **`/agent_curl`** ile yapıştırıp **`/bitir`** yazın, ardından proje fikrinizi gönderin.
   - Gece Agent projesi aktifken yanlışlıkla aynı hesabı `/upstream_curl2` olarak açmaya çalışırsanız ters çakışma kilidi devreye girerek iki oturumun birbirini düşürmesini engeller.
4. **Ertesi Sabah (`07:00` sonrası):**
   - Sabah teslim raporunuz gelir; gündüz tekrar çift `max` kullanmak istediğinizde 2. hesaptan taze `create-evaluation` cURL'ü alıp `/upstream_curl2` + `/bitir` ile açabilirsiniz.

> **Not:** Telegram üzerinden yüklenen cURL'ler güvenlik gereği diske yazılmaz, çalışan konteyner belleğinde (RAM) tutulur. Render servisi yeniden başlatılırsa başlangıç ortam değişkenlerine (`UPSTREAM_CURL`) döner.

---

## 1.5 Süreklilik ilkesi (2026-11 güncellemesi)

Koşu artık **tek bir kötü turda ölmez**:

| Durum | Eski davranış | Yeni davranış |
|---|---|---|
| `TAKILDI` | koşu `failed` | 1 kurtarma turu, sonra `stopped` (`/devam` ile sürer) |
| Ağ/timeout hatası | koşu `failed` | 30 + 60 sn sonra 2 kez yeniden dene; olmazsa `stopped` |
| 401 / captcha | koşu `failed` | yeniden denenmez (kilidi uzatır), `stopped` + Telegram bildirimi |
| Kota (429) | koşu hemen `stopped` | 5 + 15 + 30 dk beklenir, aynı tur yeniden denenir; hâlâ sürüyorsa `stopped` |
| Tur tavanı | koşu kapanır | otomatik +3 tur; `/extend` ile istenirse daha fazla |
| Süreç restart | koşu bellekten silinir | `AUTOPILOT_STATE_DIR` ile diskten yüklenir, `/devam`a açık |
| Gece penceresi | varsayılan açık (22:00'e kadar bekleme) | varsayılan kapalı; `/gece` ile opt-in |
| Tur aralığı | 15–30 sn × 2 | 0–3 sn (nazik aralık tel üstünde `REQUEST_GAP_*`) |

### 1.5.1 Dış servis kesintisi ve Telegram gürültüsü (2026-12)

| Konu | Davranış |
|---|---|
| Max (`/v1/ask` / `/v1/chat/completions`) cevap vermiyor | Koşu **ölmez**: soğuma takvimi (`60/180/420/900 sn`) döngüye alınır, `AUTOPILOT_MAX_BRIDGE_PATIENCE_SECONDS` (vars. 3 saat) boyunca beklenir. Süre dolarsa durum `failed` değil **`stopped`** olur; tur geçmişi, hafıza ve Agent sohbeti korunur, `/devam` ile sürer. Kırmızı "hata ile durdu" alarmı üretilmez. |
| Base URL + şifre doğru, istek "hatalı" dönüyor | Köprü kendini onarır: model adı tanınmıyorsa `GET /v1/models`'tan geçerli model seçilir, uç yolu yoksa `chat` ↔ `ask` çevrilir, istem "çok uzun/geçersiz" denirse kısaltılıp bir kez daha denenir. Kimlik hatası (401/403) onarılmaz. |
| Otopilotun kendi `/v1/ask` çağrıları | `x-apiwrapper-source: autopilot` taşıyan isteklerde wrapper ayrıca Telegram alarmı yazmaz (aynı arıza koşunun kendi özetinde var). Arıza kaydı, bekleme ve metrikler işlemeye devam eder. |
| Agent turu geçici hatayla düştü (ağ/502/503/akış kesintisi) | Koşu **durmaz**: `30/60/120/300/600 sn` kademeli beklenip **aynı tur** yeniden denenir (`AUTOPILOT_AGENT_PATIENCE_SECONDS`, vars. 30 dk). Bütçe dolarsa `failed` değil `stopped`; tur geçmişi/sohbet korunur, `/devam` sürer. `0` = eski davranış (2 hızlı deneme). |
| Telegram mesaj sıklığı | Tur başlangıcı satırları `AUTOPILOT_TELEGRAM_UPDATE_GAP_SECONDS` (vars. 30 dk), faz/hedef dönüm noktaları `AUTOPILOT_TELEGRAM_MILESTONE_GAP_SECONDS` (vars. 10 dk) aralıkla yazılır; kritik mesajlar (plan, kabul, duraklatma, hata, teslim raporu) freni beklemez. İlk turun "▶️ Tur 1 başladı" satırı **kritik** sayılır (fren beklemez): `/simdi` sonrası gece sırası mesajının kurduğu 10 dakikalık aralık yüzünden kullanıcı "başlamadı" sanmasın. Ayrıca saatlik sert tavan vardır (24 kritik olmayan mesaj). Kalp atışı ve sessizlik nöbetçisi kendi frenlerini korur. |

### 1.5.2 Max karar motoru kaldırıldı — yerel sistematik motor (varsayılan)

> **"O yok artık."** Otopilotun kararları artık **hiçbir dış LLM'e/köprüye** bağlı
> değil. 2026-12 itibarıyla varsayılan karar motoru `local`
> (`AUTOPILOT_DECISION_MODE=local`, `app/autopilot/local_engine.py`).

Neden: bedava API ile yürüyen ajan, **basit** sorunlar yüzünden duruyordu — 429
kota, boş yanıt, model adı bulunamaması, WAF/HTML bloğu, yanlış base URL, dış
servisin 5xx'i. Her biri "karar üretilemedi" demek olduğu için tur döngüsü
kilitleniyor, koşu `stopped`/`failed` oluyordu. Karar üretimi artık Agent'ın
kendi ürettiği kanıttan **deterministik** olarak yapılır.

| Konu | Davranış |
|---|---|
| Karar kaynağı | `LocalDecisionEngine`: 5 aşama (🧭 vizyon/çekirdek → 🎨 yaratıcı derinlik → ✨ deneyim/cila → 🧪 doğrulama/sunucu → 🏁 kabul), her aşamada hedef + yapılacaklar + **kanıt anahtarları** |
| Dış çağrı | **Yok.** Yerel modda `max_bridge` hiç kurulmaz/açılmaz; `LocalMaxBridge` yalnız arayüzü doldurur ve çağrılırsa açık hata verir |
| Aşama ilerlemesi | Ajanın metni/araç kanıtı aşamanın anahtarını içeriyorsa aşama kapanır (`HEDEF_TAMAM` → "✅ Hedef N kabul edildi", onay beklenmez). Kanıt yoksa aşama **sert tur bütçesiyle** kısmi geçilir: koşu asla tek aşamada kilitlenmez |
| Basit hata | 429, boş yanıt, model yok, WAF bloğu, 5xx → karar üretimini **etkilemez** (yerel motor ağa çıkmaz) |
| Bitiş | Son aşama tamam + tur bütçesi dolduysa `TAMAMLANDI`; aksi hâlde sağlamlaştırma turu. `TAKILDI` **hiç üretilmez** |
| Ajan oturumuna bağlanılamıyor (DNS/ağ/5xx) | Koşu **`failed` olmaz**: `agent_retry_schedule` (30/60/120/300/600 sn) ile `AUTOPILOT_AGENT_PATIENCE_SECONDS` boyunca yeniden denenir; bütçe dolarsa `stopped` + `/devam`. Canlı doğrulamada bulunan kusur buydu (eskiden kırmızı "hata ile durdu" alarmı geliyordu). |
| Etkileşim engeli | `ask_user`/onay penceresi görülürse talimata "ask_user yasak, kendi kararınla yürü" satırı eklenir; koşu durmaz |
| `/devam` | Karar modu ve aşama durum dosyasında saklanır (`decision_mode`, `current_phase`); restart sonrası aynı motordan sürer, **ek servis gerekmez** |
| Hafıza | Her kararda işaretli kontrol listesi (`- [x]`/`- [ ]`) `memory_summary` olarak saklanır; `/durum` kartında görünür |

**Yüzeyde Max yok.** Karar motoru seçimi istemciye açık değildir: HTTP isteğinde
`max_mode`/`max_base_url`/`max_api_key` alanları **kaldırıldı**, CLI'de
`--max-mode/--max-url/--max-api-key/--max-endpoint/--max-model` bayrakları yok.
Eski modlar yalnız sunucu tarafında ortam değişkeniyle (deney amaçlı) açılabilir:

```bash
AUTOPILOT_DECISION_MODE=local            # varsayılan: dış çağrı yok
AUTOPILOT_DECISION_MODE=in_process       # eski "Model A" (süreç içi servis)
AUTOPILOT_DECISION_MODE=external_http \
  MAX_BASE_URL=https://... MAX_API_KEY=sk-...   # uzak köprü (elle)
```

Bu modlarda dış servis cevap veremezse bile koşu ölmez: `local_fallback_on_outage`
(varsayılan açık) kararı **yerel motora devreder**, koşu aynı yerden sürer.

### 1.5.3 Teslim raporu: tek uzun mesaj, tavanda 8000 karakter

- Rapor, bitişte **tek mesaj** olarak gider (Telegram 4096'lık dilimlere böler).
- Üst sınır `REPORT_MAX_CHARS = 8000`: kabul edilen hedefler, son kanıt satırları ve
  kalan işler korunur; kuyruk kesilirse görünür `… (rapor kısaltıldı; ayrıntı için
  /durum ve /rapor)` notu eklenir — sessiz veri kaybı yok.
- Özet için Agent'a en fazla 180 sn beklenir (`HANDOFF_ASK_TIMEOUT_SECONDS`);
  yanıt gelmezse rapor **yerelde** (tur kayıtları + kontrol listesi) kurulur, yani
  rapor için koşu dakikalarca beklemez ve Max'e hiç sorulmaz.

### 1.6 Uzun süreli hedef döngüsü (duvar saati + tutarlı evrim)

- Kullanıcı 1–168 saatlik bir pencere verir; süre **takvim saatiyle** işler, bekleme ve
  kesintiler de bütçeden düşer.
- İç sözleşme hedef kabulüdür: karar motoru `HEDEF_TAMAM` verdiğinde (yerel motorda
  aşama kanıtı tamamlandığında) yalnız o hedef kabul edilir; koşu kapanmaz. Sistem öğrendiklerinden ürün pusulasıyla uyumlu en değerli
  yeni hedefi (`<SONRAKI_HEDEF>`) seçer, sahibine bildirir ve onay beklemeden sürdürür.
- Aktif hedef, öğrenilenler, fikir defteri, kabul edilen hedefler/kanıtları ve seçim
  gerekçesi checkpoint'e yazılır; süreç yeniden başlarsa aynı hedeften devam edilir.
- Tur sayısı hâlâ **teslim hedefi değildir**, ama bütçeyle birlikte büyür: tur freni
  `240 + 2 × saat` (24 saat → 288, 168 saat → 576, sert üst sınır 1000). Aksi halde
  168 saatlik bir işte 240 tur dolup koşu süre bitmeden "tur sınırı" ile duruyordu.
- Pencerenin son diliminde yeni büyük hedef açılmaz; regresyon, güvenlik, performans ve
  çalıştırma doğrulaması istetilir.
- Bitiş durumu `deadline_reached` olur (tamamlanma değildir): kabul edilen hedefler,
  yarıda kalan aktif hedef ve fikir defteri raporlanır.

> **Sohbet sözleşmesi korunur:** dış modda `max` her turda **yeni** (durumsuz) sohbet açar;
> Agent aynı sohbet üzerinde ilerler. Varsayılan yerel modda bu kural gereksizdir (dış sohbet
> yok); Agent yine tek sohbet üzerinde yürür.

---

### 1.5.4 Canlı doğrulama betiği

`scripts/live_check_autopilot.py`, çalışan bir örneğe **gerçek HTTP** ile bağlanıp
sözleşmeyi yerinde kontrol eder (şema, bildirim profili, koşu açma, dayanıklılık):

```bash
python scripts/live_check_autopilot.py \
  --base-url http://127.0.0.1:8000 --api-key sk-... \
  --agent-curl-file agent_curl.txt --start-run
```

Beklenen çıktı: 5-6 kontrol ✅ (ağ yoksa koşu `stopped` + `/devam` olur ve
"basit hata koşuyu `failed` yapmıyor" kontrolü yine geçer).

### 1.5.5 Tur = iş paketi (2026-12): mikro adım tur sayılmaz

**Şikâyet:** ajan her turda tek küçük adım atıp dönüyordu; 3-5 dakikalık iş 20
ayrı tura bölünüyor, her tur yeni talimat + yeni karar demek oluyordu (gereksiz
API kullanımı, ajanın boşa meşgul edilmesi, `max_turns` bütçesinin erimesi).

**Sözleşme (talimat tarafı).** Ajan talimatı artık bir tür sözleşmesi taşır
(`local_engine` `_WORK_PACKAGE_HINT` + `prompts.AGENT_*_GUARDRAIL`):

| Kural | Metin |
|---|---|
| Kapsam | "Tur bir **iş paketi**dir, tek komut değil: 20-90 dakikalık gerçek iş" |
| Süre | "Uzun çalışma serbesttir: tek istek 1-2 saat sürebilir; süre doldu diye yarıda bırakma" |
| Alt sınır | "Turda en az 3 somut değişiklik + en az 1 doğrulama komutu" |
| Yasak | "'Sırada şu var' deyip turu kapatma; madde listesi bitene kadar devam et" |

**Ölçüm (orkestratör tarafı).** Tur kapandığında `is_micro_turn()` kanıta bakar:
araç yoksa, tek araçla birlikte doğrulama yoksa **ya da** tur 10 dakikanın
altında kapanıp doğrulama üretmediyse tur *mikro* sayılır.

* Mikro tur **tur sayılmaz**: aynı tur içinde `build_continuation_nudge()`
  mesajı gider ("AYNI TURDA DEVAM — tur sayılmadı" + talimat hatırlatması).
* Birleştirme **ilerleme şartına** bağlıdır: dürtme sonrası yeni araç/kanıt
  gelmezse döngü durur — çalışmayan ajanı dürtmek API ve ajan süresi yakmaz
  (tur başına en fazla 1 dürtme). Üst sınır `MICRO_TURN_MAX_CONTINUATIONS = 4`.
* Doğrulama üreten tur (test çıktısı, HTTP kodu, `exit_code`) süresi ne olursa
  olsun **gerçek iştir**; 90 dakikalık tek tur bölünmez.
* Tur kaydında `continuations` alanı görünür (`/v1/autopilot/runs` çıktısında).

**Kanıt.** `python scripts/simulate_turn_policy.py` gerçek orkestratörü sahte
ajan + sahte saatle koşturur:

| Senaryo | Tur | Ajan çağrısı | Birleştirme |
|---|---|---|---|
| Eski (birleştirme yok), 12 mikro adım | 12 | 12 | 0 |
| Yeni, aynı 12 mikro adım | **3** | 13 | 10 |
| Yeni, tur başına 90 dk iş paketi | 3 | 3 | 0 |
| Yeni, hiç çalışmayan ajan | 12 | 24 | 12 |

Aynı 12 adımlık iş: **12 tur → 3 tur (%75 daha az)**; ajanın yaptığı iş aynı.
90 dakikalık iş paketi tek turda kalır (0 dürtme). Testler:
`tests/test_autopilot.py::test_micro_*`, `test_long_verified_work_package_is_not_interrupted`,
`test_nudge_stops_when_agent_makes_no_progress`.

---

## 2. Telegram Komut Özeti

### Canlı Hesap & cURL Komutları
- `/upstream_curl` + cURL yapıştır + `/bitir` — 1. ana `max` hesabını canlı güncelle
- `/upstream_curl2` + cURL yapıştır + `/bitir` — 2. `max` hesabını canlı ekle/güncelle
- `/upstream_curl3` + cURL yapıştır + `/bitir` — 3. hesabı (yedek / gece Agent hesabı) canlı ekle
- `/upstream_curl2 kapat` — 2. (veya `3 kapat` ile 3.) `max` hesabını kökten serbest bırak
- `/rotasyon [a b]` — İki yuva arasında **hesapları takas et** (varsayılan `1 2`); üç hesabın
  hiçbiri tamamen tükenmesin diye rolleri dönüşümlü tut (`yuva 1` ana, `yuva 2` ikinci, `yuva 3` yedek/Agent)
- `/hesaplar` — Tüm yuvaların sağlık, sıra, keepalive, bağlantı durumu **ve rol görünümü**
  (`roles.max_primary` / `max_secondary` / `max_spare`)

### Otopilot (Agent Mode) Komutları
- `/agent_curl` (veya `/curl`) + cURL yapıştır + `/bitir` — Parçalı Agent `/input` cURL'ünü birleştir, çerez bütünlüğünü ve canlı oturum sağlığını doğrula
- `/agent_test` — Bellekteki doğrulanmış Agent cURL oturumunun canlı (`200 OK` / `401`) durumunu tekrar yokla
- `/tur oto` | `/tur <1-60>` — Otomatik tur (varsayılan) veya sabit emniyet zarfı
- `/sure <1-168>` — Duvar saati çalışma bütçesi (saat; varsayılan 24). Süre dış zarf,
  bitiş değildir: her hedef kanıtla kabul edilir, bütçe dolunca kısmi teslim raporlanır.
- `/baslangic simdi | YYYY-AA-GG SS:DD` — Planlı başlangıç (Türkiye saati)
- `/gece` | `/gece kapat` | `/simdi [run_id]` — Gece penceresi artık **opt-in** (varsayılan:
  gönderildiği an başla). `/gece` 22:00–07:00 penceresini açar; `/gece kapat` geri alır.
- `/devam [run_id] [simdi]` — `stopped` / `failed` / `max_turns_reached` koşuyu aynı Agent
  sohbetinde sürdür (tur geçmişi + hafıza korunur)
- `/menu` (veya `/panel`) — **Premium kontrol paneli**: her aktif koşu için kart + butonlar
- `/projeler` | `/durum [run_id]` — Tüm projelerin anlık durumu, hata özeti ve Agent linkleri
  (`/durum` artık ilerleme çubuğu, aşama, son kanıt ve butonlarla gelir)
- `/rapor [run_id]` — Akşam başlangıç planı ve Agent sabah teslim raporunu görüntüle
- `/durdur [run_id | zorla <run_id> | hepsi]` — Çalışan/bekleyen projeyi güvenli veya anında (`zorla` / `hepsi`) durdur
- `/temizle [hepsi | bitenler | <run_id>]` — Çalışan/bekleyen/hatalı otopilot projelerini durdurup bellekten sil (1. ana `max` hesabına dokunmaz)
- `/iptal` — Açık cURL/fikir girişini temizle
- `/sessiz [dk | hepsi]` · `/sesli` · `/bildirim` — Otopilot **bildirim profili**
  (aşağıdaki 2.1)

### 2.1 Premium Telegram katmanı (2026-12)

| Bileşen | Ne yapar |
|---|---|
| `/menu` kontrol paneli | Çalışan koşular için tek ekran; her kartta 📊 Durum · 📑 Rapor · ⏸ Durdur · ▶️ Devam · ⚡ Şimdi · 🎛️ Panel butonları. Butonlar **duruma göre** görünür (bitmiş koşuda "Durdur" yok). |
| Koşu kartı | İlerleme çubuğu (`▰▰▰▱▱▱ %30`), aşama etiketi (`✨ Deneyim & Cila`), tur/plan/emniyet zarfı, ortalama tur süresi, araç+hata sayısı ve hata yüzdesi, aktif hedef, son adım, son tur **kanıtı**, gerekçeli sonuç ve Agent linki. |
| `/durum <run_id>` | Aynı kart + fikir/çalışma penceresi/son tur kanıtı; altında aksiyon butonları. |
| `/rapor <run_id>` | Bölümlenmiş teslim raporu + **"Agent'ı Aç"** URL butonu + durum/panel butonları. |
| Buton güvenliği | `callback_query` yalnız `TELEGRAM_ALLOWED_CHAT_IDS` içindeki sohbetlerden kabul edilir; her basışta `answerCallbackQuery` yanıtlanır (buton "dönüyor" kalmaz). |
| `/sessiz [dk]` | Yalnız **ilerleme** satırları susar; plan, kabul, duraklatma, hata ve teslim raporu gelmeye devam eder. Varsayılan 120 dk, süre bitince kendiliğinden tam bildirime döner. |
| `/sessiz hepsi [dk]` | Otopilotla ilgili **hiçbir** Telegram mesajı gelmez (koşu etkilenmez). |
| `/sesli` · `/bildirim` | Tam bildirime dön / mevcut profili göster. |

Bildirim profili sunucuda `TelegramAlerter` üzerinde tutulur ve etiket bazlıdır:
ilerleme satırları `autopilot`, kritik satırlar `autopilot_critical`, sabah raporu
`autopilot_morning` etiketiyle gider. Uçlar:

- `GET  /v1/autopilot/notifications` — `{mode, muted_labels, expires_in_seconds}`
- `POST /v1/autopilot/notifications` — `{"mode": "full|quiet|off", "minutes": 30}`

### 2.2 Yol haritası — sıradaki anlamlı fikirler

Bunlar bilinçli olarak **henüz uygulanmadı**; her biri ayrı bir sözleşme/test ister:

1. **Günlük tek özet (09:00)**: gece boyunca olan biten tek mesajda — tur sayısı, kabul edilen
   hedefler, hata oranı, sabah raporu bağlantısı. (bugün: sabah raporu + ayrı satırlar)
2. **Sıkışma dedektörü**: 2 saat ilerleme yoksa "takılmış olabilir" kartı + `⏸ / 🔁 Devam` butonu.
3. **Kota/rate-limit paneli**: `/saglik` tek ekranda Max köprüsü, kota penceresi, sabır bütçesi.
4. **`/devam` sihirbazı**: butonla açılan adım adım "yeni cURL yapıştır → doğrula → sürdür" akışı.
5. **Aşama geçişinde Telegram'da tek satırlık "ne değişti" özeti** (yerel motorda aşama
   kapanınca kanıt cümlesi + yeni hedef; bugün kritik "Hedef N kabul edildi" mesajı var).
   Agent'a bağlanma kesintisinde koşu durmaz ve ilk başarısız denemede kritik
   "⏳ Agent'a bağlanılamadı — koşu DURMADI" satırı gönderilir; sessiz bekleme yoktur.
   Sohbette bizden önce başlamış (ya da `pending` işaretli kalmış) bir tur varsa
   en fazla `pending_wait_seconds` (vars. **900 sn**) beklenir; süre dolunca
   `UpstreamTimeout` yükselir ve koşu yeniden dener — sonsuz sessiz bekleme yok.
   Talimat gönderildikten sonra sunucudan kabul (`200` + `seq`) **180 sn** içinde
   gelmezse kritik "⏳ Agent'a talimat iletilemedi — koşu hâlâ deniyor" mesajı
   gider; "talimat gönderildi" satırı artık kabul sinyaliyle doğrulanır.
   `/events` akışı **HTTP 200** olsa bile içinde `errorText` ile kalıcı hata
   (`recaptcha validation failed`, kimlik reddi) gelebilir: bu durumda koşu
   sonsuz döngüye girmez, `RecaptchaRejected`/`UpstreamAuthRejected` ile
   duraklar ve "🔐 Agent oturumu reddedildi — taze /agent_curl" mesajı gider.
   Olay gelmeyen pencerelerde bekleme katlanır (2→4→8→16→30 sn): boş akışta
   saniyede bir istek atılmaz.
6. **Tur bazlı mikro özet**: her tur sonunda tek satır (süre, araç, hata) — bildirim profilinden
   bağımsız, `/sessiz` iken bile isteğe bağlı.
7. **Hedef onayı isteğe bağlı**: `HEDEF_TAMAM` sonrası "yeni hedefi onayla / değiştir" butonu
   (bugün onay beklenmez, tutarlı evrim sürer).

---

## 3. Komut Satırından (CLI) Kullanım

```bash
python -m app.autopilot inspect --agent-curl-file agent_curl.txt
python -m app.autopilot check-agent --agent-curl-file agent_curl.txt
# Varsayılan: Max'sız yerel karar motoru (dış çağrı yok)
python -m app.autopilot run \
  --agent-curl-file agent_curl.txt \
  --auto-turns \
  --state-file autopilot_state.json \
  --idea "..."

# Deney (ortam değişkeniyle, CLI bayrağı yok):
#   AUTOPILOT_DECISION_MODE=external_http MAX_BASE_URL=... MAX_API_KEY=... \
python -m app.autopilot run --agent-curl-file agent_curl.txt --idea "..."
```

---

## 4. HTTP API Uçları (`/v1/autopilot/*`, `Authorization: Bearer <API_KEYS>`)

- `GET  /v1/autopilot/upstream-slots` — Tüm yuvaların (1..4) durumu + rol görünümü (secret içermez)
- `POST /v1/autopilot/upstream-slots/{slot}` — Yuva 1..4 `max` cURL canlı güncelleme
- `POST /v1/autopilot/upstream-slots/{slot}/close` — Yuva 2..4'ü kökten serbest bırakma
  (`1. yuva bırakılamaz`; eski `/2/close` yolu korunur)
- `POST /v1/autopilot/upstream-slots/swap` — `{"slot_a": 1, "slot_b": 3}` iki yuvanın hesabını
  **atomik** takas eder (aynı hesap iki yuvaya düşerse reddedilir)
- `POST /v1/autopilot/inspect-curl` — Agent cURL doğrulaması, çerez parça sağlığı, `verify_live` canlı oturum testi ve yuva bazlı çakışma kontrolü (`conflict_slots`)
- `POST /v1/autopilot/runs` — Yeni otopilot koşusu başlatma (`auto_turns`, `respect_night_window` destekli).
  Karar motoru alanı **yoktur**: koşu her zaman yerel motorla açılır (sunucu tarafı
  `AUTOPILOT_DECISION_MODE` deney ayarı hariç)
- `GET  /v1/autopilot/runs` — Koşuları listeleme
- `GET  /v1/autopilot/runs/{run_id}` — Detay, hafıza defteri, akşam planı ve sabah teslim raporu
  (süreç yeniden başladıysa kayıt diskten yüklenir; `restored_from_disk: true`)
- `POST /v1/autopilot/runs/{run_id}/start-now` — Gece sırasındaki koşuyu derhal uyandırma
- `POST /v1/autopilot/runs/{run_id}/extend` — `{"extra_turns": 4}` tur tavanını uzat; `max_turns_reached`
  artık koşunun ölümü değil, kaldığı Agent sohbetinde devam eder (ömür boyu tavan: 48 ek tur)
- `POST /v1/autopilot/runs/{run_id}/stop?force=false|true` — Tek koşuyu güvenli veya anında durdurma
- `POST /v1/autopilot/runs/stop-all` — Tüm aktif/bekleyen koşuları topluca durdurma
- `POST /v1/autopilot/runs/clear` — Aktif/bekleyen/bitmiş otopilot koşularını durdurup bellekten temizleme
