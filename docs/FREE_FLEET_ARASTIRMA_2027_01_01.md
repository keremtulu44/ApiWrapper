# Ücretsiz LLM API havuzu araştırması — 2027-01-01

Amaç: ApiWrapper filosundaki **anahtar deposunu** büyütmek. Kullanıcının koyduğu
üç filtre katıdır ve hepsini birlikte sağlayan sağlayıcı seçilir:

1. **Bedava** — $0/-token katmanı olan, kredi kartı çekmeden çalışan.
2. **Kimlik/kart gerektirmemesi** — kart istenmez; mümkünse e-posta/telefon/2FA de
   istenmez. (Yalnız e-posta ile hesap açılan katmanlar "kabul", telefon/KYC
   isteyenler "koşullu" sayıldı.)
3. **Aylık veya günlük yenileme** — kota bir kez verilen **deneme kredisi** değil,
   periyodik sıfırlanan bir hak olmalı. (Tek seferlik 100M token, $5 deneme kredisi
   gibi teklifler elendi.)

Yöntem: her aday için sağlayıcının **kendi** dokümanı/pricing/rate-limit sayfası
okundu; ikincil kaynaklar (2026-11 ve 2026-12 tarihli canlı denetimler,
`free-llm.com`, `freellmapihub.com`, `freellmapi.co`, topluluk issue'ları) yalnız
çelişkiyi göstermek için kullanıldı. Çelişki varsa iki kaynak birlikte yazıldı ve
**kabul kararı temkinli** verildi. Not: bu sandbox'tan dış ağa çıkılamıyor
(`api.groq.com` TLS el sıkışmasında `SSL_ERROR_SYSCALL`), bu yüzden **hiçbir satır
canlı doğrulanmış değildir** — doğrulama deploy sonrası §6'daki komutlarla yapılır.

---

## 1. Filoya alınanlar (5 yeni sağlayıcı)

| # | Sağlayıcı | Ücretsiz hak | Yenileme | Kart/Kimlik | OpenAI uyumlu base URL | Karar |
|---|---|---|---|---|---|---|
| 1 | **Z.ai (Zhipu GLM)** | GLM flash modelleri $0 (girdi/çıktı/cache) | Kota yayımlanmadı; **model başına ~1 eşzamanlı** | **Yok** (e-posta ile kayıt) | `https://api.z.ai/api/paas/v4` | Alındı — `zai-1` (`glm-4.7-flash`), `zai-2` (`glm-4.6v-flash`, görsel) |
| 2 | **Requesty** | 200 istek/gün + 20 RPM, tüm free modellerde ortak | **Günlük** (UTC) | **Yok** (e-posta) | `https://router.requesty.ai/v1` | Alındı — `requesty-1` (`google/gemma-4-31b-it`), `requesty-2` (`nvidia/nemotron-3.5-lightning-30b-a3b`) |
| 3 | **Kilo AI Gateway** | 200 istek/saat, IP başına; anonim de çalışır | **Saatlik** | **Yok** (hesap da kartsız) | `https://ai-gateway.kilo.ai/api/v1` | Alındı — `kilo-1` (`nvidia/nemotron-3.5-super-vl:free`), anahtarsız mod bayraklı |
| 4 | **Pollinations (Classic uç)** | 100 metin yanıtı/gün, IP başına, 45 sn aralık | **Günlük** (00:00 UTC) | **Yok, hesap da yok** | `https://text.pollinations.ai/openai` | Alındı — `pollinations-1` (son yedek; 1.500 token çıktı tavanı) |
| 5 | **Cohere (trial anahtar)** | 20 RPM/model + **1.000 çağrı/ay** | **Aylık** | **Yok** (e-posta; trial anahtar her hesapla gelir) | `https://api.cohere.ai/compatibility/v1` | Alındı — `cohere-1` (`command-a-03-2025`); **ticari kullanıma kapalı**, kişisel asistan trafiği |

Kod tarafındaki varsayılan tavanlar (`app/core/config.py`):

| Sağlayıcı | `*_RPM_PER_SLOT` | `*_DAILY_PER_SLOT` | Çıktı tavanı | Gerekçe |
|---|---|---|---|---|
| Z.ai | 8 | 0 | 16.384 | Eşzamanlılık ~1 → dakikalık tavan düşük; günlük sayı yayımlanmadı |
| Requesty | 15 | 180 | 4.096 | 20 RPM belgeli; 180 = 200 hesabına %10 pay |
| Cohere | 12 | 30 | 4.096 | 20 RPM/model; 1.000/ay ≈ 33/gün → 30 |
| Kilo | 15 | 0 | 4.096 | 200/saat sayacı IP'de; günlük tavan yayımlanmadı |
| Pollinations | 1 | 90 | **1.536** | 45 sn aralık = 1,3/dk; 100/gün → 90 |

**Karta/kimliğe dayandırılamayacak satırlar** (kodda yer almadı): NVIDIA NIM
telefon doğrulaması isteyebiliyor, Cloudflare hesap + Zone gerektirir (mevcut
anahtarlar zaten alındığı için filoda kalıyor).

---

## 2. Elenenler ve nedenleri (ölü / filtreye uymayan rotalar)

| Aday | Durum (kaynak tarihi) | Neden elendi |
|---|---|---|
| **GitHub Models** | Hizmet **30 Tem 2026'da tamamen emekli** edildi (playground, katalog, inference API, BYOK) | Rota yok |
| **Hugging Face Inference Providers** | **7 Eki 2026'dan beri ücretsiz katman yok**; ücretsiz hesap `402`; PRO 9 $/ay = 2 $ kredi | Filtre 1 ve 3 |
| **Mistral "Free mode"** | Ekim 2026 sayfaları "kartsız anahtar" diyor; **20 Kas 2026** dokümanı "Free mode API erişimi içermez, anahtar `402` verir" | Filtre 1 (riskli çelişki) |
| **Cerebras** | **21 Tem 2026**'da açık ücretsiz katman bitti; 5 $ **deneme kredisi** için doğrulanmış **kart** şart | Filtre 2 ve 3 |
| **Hetzner Inference (ücretsiz deney)** | Deney **8 Ara 2026**'da bitti; anahtarlar `401`; Qwen modelleri kalktı, ürün ücretli | Filtre 1 |
| **OVHcloud AI Endpoints** | Doküman "anonim 2 RPM" diyor; **9 Ara 2026** canlı denetim adres başına **1 istek/yıl** ölçtü (`x-ratelimit-limit-year: 1`) | Kullanılamaz; anahtar almak da **ödeme yöntemi** gerektiriyor |
| **Chutes.ai** | 200 istek/gün hakkı **Şub–Mar 2026**'da kaldırıldı; "şu an ücretsiz katman yok" | Filtre 1 |
| **dahl-inference / Cerebellum / Token Harbor** | 100M token / 0,20 $ **tek seferlik** hediye; aylık/günlük yenileme yok; kayıt tarayıcı-zorunlu (script `403`) | Filtre 3 |
| **SambaNova Cloud** | Rate-limit sayfası ücretsiz katmanı "ödeme yöntemi bağlı değil" diye tanımlıyor (20 RPM / **20 RPD** / 200K TPD), fakat 2026-08 canlı denetiminde yeni hesap her çağrıda `402 PAYMENT_METHOD_REQUIRED` aldı; plan sayfası da kart istiyor | **Koşullu** — 2. dalga adayı; alınır ama 20 RPD ve 402 riskiyle |
| **llm.kiwi** | Ücretsiz, kart yok, `auto` yönlendirici; **kota yayımlanmıyor**, model adı gizli | **Koşullu** — izleniyor, kalite/kota belirsiz |
| **FreeInference (Harvard MadSys)** | E-posta ile ücretsiz, kart yok; kota "cömert" ama yayımlanmamış; **Aralık 2026** durum sayfası 4 modelin tamamını DOWN gösterdi; prompt'lar araştırma için loglanıyor | **Koşullu** — izleniyor (gizlilik + kararlılık) |
| **AI Horde** | Anonim anahtar `0000000000`, kuyruk tabanlı, gönüllü GPU; **sabit kota yok** ama öncelik en düşük ve model listesi küçük/kalitesiz | Yedek bile **güvensiz**; elendi |
| **FLOPMesh** | Kayıt/kart/telefon yok, `POST /v1/free/keys` ile anahtar, 30 RPM; **testnet** kapasitesi, katalog değişken | **Koşullu** — 2. dalga (testnet uyarısı ile) |
| **Vercel AI Gateway / OpenAI veri paylaşımı** | 5 $/ay kredi; OpenAI'ın ücretsiz tokenları **pozitif bakiye** ve veri paylaşımı şartına bağlı | Filtre 1 ve 2 |

---

## 3. Anahtar alma kılavuzu (kullanıcı için, adım adım)

Hiçbir adimde kart istenmez. Yalnız **Z.ai ve Cohere** için e-posta + şifre ile
hesap açılır; **Kilo** ve **Pollinations** anahtarsız da çalışabilir. Anahtarları
Render → Environment'daki adlarla birebir eşleştir.

### 3.1 Z.ai (Zhipu GLM) → `ZAI_API_KEY`, `ZAI_API_KEY_2`
1. `https://z.ai` → **Sign up** (e-posta + şifre; telefon/kart sorulmaz).
2. Konsolda **API Keys** → **Create API Key** → bir ad ver (örn. `apiwrapper-1`).
3. Anahtarı **bir kez** gösterilir; kopyala → `ZAI_API_KEY`.
4. Kota hakkı: 2. yuva ayrı hesaptan gelmeli (aynı e-posta ile ikinci hesap
   açılamaz) → ikinci bir e-posta ile 1–3'ü tekrarla → `ZAI_API_KEY_2`.
5. Çin ana karası dışında isen uç `https://api.z.ai/api/paas/v4` (kodda bu).
   Not: eşzamanlılık model başına ~1 → aynı anda iki uzun istek gönderme.

### 3.2 Requesty → `REQUESTY_API_KEY`, `REQUESTY_API_KEY_2`
1. `https://app.requesty.ai` → **Sign up** (e-posta; kart/telefon yok).
2. Organizasyon oluştur (ad fark etmez) → sol menü **API Keys** → **Create key**.
3. Anahtar → `REQUESTY_API_KEY`; ikinci organizasyon/anahtar → `REQUESTY_API_KEY_2`.
4. **Uyarı:** 200 istek/gün **organizasyon** başınadır, anahtar başına değil. İki
   ayrı anahtar aynı organizasyondaysa kota bölünür, katlanmaz. Gerçek kazanç için
   ikinci bir **organizasyon** gerekir.
5. Ücretsiz model kimleri `GET https://router.requesty.ai/v1/models` içinde `0`
   fiyatlı olanlardır; kodda `google/gemma-4-31b-it` ve
   `nvidia/nemotron-3.5-lightning-30b-a3b` seçildi.

### 3.3 Kilo AI Gateway → `KILO_API_KEY` (opsiyonel)
1. **Anahtarsız deneme:** hiçbir şey yapmana gerek yok —
   `FLEET_ALLOW_ANONYMOUS_SLOTS=true` yeter (200 istek/saat, IP başına; anonim
   istekler yalnız `:free` modelleri alabilir).
2. Daha istikrarlı kimlik için: `https://app.kilo.ai/profile` →
   **Personal access tokens** → **New token** (kart istenmez) → `KILO_API_KEY`.
   Alanların doğrusu:
   - **Name:** `apiwrapper` (fark etmez).
   - **Expiration:** 1–365 gün, varsayılan 90 → **365 gün** seç; süre dolan
     anahtar sessizce 401 üretir.
   - **Context:** **Personal account**. Organizasyon seçilirse token yalnız
     `X-KiloCode-OrganizationId` başlığıyla gelen isteklerde geçerli faturalanır;
     bu servis o başlığı **göndermiyor**, personal bağlam doğru seçimdir.
   - **Scopes:** `kilo-gateway:inference` (varsayılan, yeterli). Sandbox
     (`cloud-agent-next:sandboxes.*`) kapsamı **gereksiz**.
   - Token `kilo_pat_...` ile başlar ve **yalnız bir kez** gösterilir.
3. **Kullanma:** **Support** kartındaki **Legacy API key** (30 günlük JWT) eski
   istemciler için tutuluyor; yeni entegrasyon PAT ister. Paneldeki
   **Reset API Token** tüm PAT'leri ve oturumları birlikte iptal eder — tek anahtar
   döndürme yolu değildir. Organizasyon için tek tip anahtar gerekir ise
   `app.kilo.ai/organizations/<org-id>/service-accounts` → **Mint Bot Key**
   (`kilo_bot_...`, yalnız inference).
4. Base URL doğrulaması: dokümanın güncel ucu `https://ai-gateway.kilo.ai/api/v1`
   (kodda bu); pazarlama sayfasındaki `https://api.kilo.ai/api/gateway` eski adres.
   Ücretsiz katalog auth istemez: `GET https://ai-gateway.kilo.ai/api/v1/models`.
4. **Gizlilik:** Kilo'nun `kilo-auto/free` ve NVIDIA uçları prompt'ları
   kaydedebildiğini kendisi söylüyor; kişisel/gizli metni bu yuvaya gönderme.

### 3.4 Pollinations (Classic) → anahtar yok
1. Yalnız `FLEET_ALLOW_ANONYMOUS_SLOTS=true` gerekir; hesap/kart yok.
2. Sınırlar: IP başına **45 sn'de bir** istek, günde **100** yanıt, prompt
   ≤ 16.000 karakter, yanıt ≤ 1.500 token; aşımında `402` + `Retry-After`.
3. Kod bu yüzden yuvayı `POLLINATIONS_RPM_PER_SLOT=1` ve
   `POLLINATIONS_DAILY_PER_SLOT=90` ile kendisi sınırlar.
4. İstersen `https://enter.pollinations.ai` hesabınla `sk_` anahtar ver
   (`POLLINATIONS_API_KEY`), ama bu **kredi (Pollen)** harcayan katmana geçer —
   bedava filtreremiz bozulur; bu yüzden varsayılan olarak anahtarsız bırakıldı.

### 3.5 Cohere → `COHERE_API_KEY`
1. `https://dashboard.cohere.com` → **Sign up** (iş/e-posta + şifre; kart
   istenmez).
2. **API Keys** → hesabınla birlikte gelen **Trial** anahtarı hazır gelir;
   istersen **Generate** ile yenisini üret → `COHERE_API_KEY`.
3. Anahtar türü **Trial** olmalı: 1.000 çağrı/ay, model başına 20 RPM.
   Üretim/ticari kullanım trial'da yasaktır → kişisel Telegram asistanı için uygun.
4. Trial anahtarı aylık yenilenir; ay ortasında biterse yuva `429` alır ve router
   sıradakine geçer (kod `COHERE_DAILY_PER_SLOT=30` ile erken davranır).

### 3.6 İkinci dalga adayları (istersen)
- **SambaNova** (`https://api.sambanova.ai/v1`): 20 RPD — günde 20 istek, ama
  `402` riski var; denemeden `PROVIDER_ORDER`a ekleme.
- **FLOPMesh** (`https://api.flopmesh.com/v1`): `POST /v1/free/keys` ile
  kayıtsız anahtar (30 RPM, 4 eşzamanlı) — testnet kapasitesi, model listesi dar.
- **llm.kiwi** (`https://api.llm.kiwi/v1`): `auto` yönlendirici, kota yayımlanmamış.

---

## 4. Kota planlaması: yeni yuvalar ne kazandırır?

Mevcut çekirdek (Groq 2 yuva, NVIDIA 2, Cloudflare 2, Gemini 2) + OpenRouter 2.
Yeni eklenen **5 sağlayıcı / 7 yuva** ile kaba günlük tavan:

| Katman | Günlük istek (kabaca) | Açıklama |
|---|---|---|
| Çekirdek (Groq+NVIDIA+Cloudflare+Gemini) | ~1.000 (Groq) + ~500 (Gemini) + sınırsız-işaretli NIM/CF | NIM/CF'de asıl kısıt TPM/neuron |
| OpenRouter `:free` | 50 | kredisiiz hesap |
| Z.ai | yayımlanmadı | eşzamanlılık 1 → pratikte ~100–300 |
| Requesty | 200 | organizasyon başına |
| Cohere | ~33 | 1.000/ay |
| Kilo | ~400 (200/saat tavanıyla) | IP başına |
| Pollinations | 100 | IP başına |

Kartsız katkının toplamı günde **~700–900 ek istek** civarıdır; paylaşımlı IP'de
(Kilo/Pollinations) bu sayı diğer kullanıcılarla bölünür. Bu yüzden yeni yuvalar
**kuyruğun arkasında** durur (`_TASK_PREFERRED_ORDER`), ana filo tükenince devreye
girer.

---

## 5. Bilinen riskler ve kabuller

1. **Paylaşımlı IP:** Kilo ve Pollinations IP'ye sayar. Render'da çıkış IP'n
   paylaşılıyorsa kota senden önce dolabilir → `429`/`402` → yuva cooldown'a
   girer, istek sıradakine geçer (mevcut davranış).
2. **Veri politikası:** Ücretsiz uçların bir kısmı prompt kaydediyor (Kilo/NVIDIA,
   Pollinations, Z.ai). Telegram trafiğin kişisel ise bunu bil; gizli veri
   gönderme. `Requesty` panelinde veri toplama ayarını kontrol et.
3. **Rotasyon:** `:free` model kimleri ve sağlayıcı katalogları sık değişiyor
   (Z.ai son değişiklik 14 Ağu 2026). Katalogdaki her ad `--catalog` ile
   doğrulanmalı; ölü ad §4'teki gibi **koddan** temizlenir.
4. **Tek tip hata sinyali:** hiçbir sağlayıcı "kota bitti"yi ayrı kodla vermiyor;
   hepsi `429`. Ayrımı yerel günlük sayaç yapıyor (`DailyQuotaLedger`).
5. **Ticari kullanım:** Cohere trial ve NVIDIA ücretsiz uçları üretim/ticari
   kullanıma kapalı. Kişisel asistan için sorun yok; ürünlereşirse bu iki yuva
   çıkarılmalı.

---

## 6. Doğrulama planı (sıra önemli)

Anahtarları girdikten sonra, **deploy edilmiş** ortamda:

```bash
# 1) Her yuvayı kendi varsayılan modeliyle dene (PROVIDER_ORDER'a bakmadan)
python scripts/verify_fleet.py --all

# 2) Her yuvada katalogdaki TÜM model kimliklerini dene (404/410 avı)
python scripts/verify_fleet.py --all --catalog

# 3) Görsel girdiyi yalnız doğrulanmış multimodal yuvalarda dene
python scripts/verify_fleet.py --vision

# 4) Yönlendirme yolunu (router.stream) ayrıca doğrula
python scripts/verify_fleet.py --route

# Kota harcamadan bakış
python scripts/verify_fleet.py --status
```

Telegram üzerinden: `/testapi` (tüm yuvalar) ve `/testapi <slot>` (tek yuva).

**Kabul ölçütü:** her yeni yuva `OK` vermeli; `404/410` → o model kimliği katalogdan
çıkartılır ya da `app/core/config.py`de yeni adla değiştirilir; `402` → sağlayıcı
ücretsiz katmanı kapatmıştır, yuva `PROVIDER_ORDER`dan düşürülür; `429` → kota,
tavanı `*_DAILY_PER_SLOT` ile küçült.

Başarılı görsel denemesinden sonra ilgili yuva
`app/providers/catalog.py: VISION_SLOTS`a eklenir (görsel trafik **yalnız** oradaki
yuvalara gider).

---

## 7. Hızlı bağlantılar (anahtar alma sayfaları)

| Sağlayıcı | Kayıt | **API anahtarı sayfası** | Base URL | Env adı |
|---|---|---|---|---|
| Z.ai (GLM) | `https://z.ai/model-api` | `https://z.ai/manage-apikey/apikey-list` (+ kota durumu: `https://z.ai/manage-apikey/rate-limits`) | `https://api.z.ai/api/paas/v4` | `ZAI_API_KEY`, `ZAI_API_KEY_2` |
| Requesty | `https://app.requesty.ai` | `https://app.requesty.ai/api-keys` | `https://router.requesty.ai/v1` | `REQUESTY_API_KEY`, `REQUESTY_API_KEY_2` |
| Cohere (trial) | `https://dashboard.cohere.com/welcome/login` | `https://dashboard.cohere.com/api-keys` (**New Trial Key**) | `https://api.cohere.ai/compatibility/v1` | `COHERE_API_KEY` |
| Kilo AI Gateway | `https://kilo.ai/gateway` | `https://app.kilo.ai` → profil → API key (kişisel hesap, organizasyon değil) | `https://ai-gateway.kilo.ai/api/v1` | `KILO_API_KEY` (boş bırakılabilir) |
| Pollinations Classic | hesap gerekmez | `https://enter.pollinations.ai/keys` (**önerilmez**: Pollen kredisi harcar) | `https://text.pollinations.ai/openai` | yalnız `FLEET_ALLOW_ANONYMOUS_SLOTS=true` |
| Groq (mevcut) | `https://console.groq.com` | `https://console.groq.com/keys` | `https://api.groq.com/openai/v1` | `GROQ_API_KEY`, `GROQ_API_KEY_2` |
| NVIDIA NIM (mevcut) | `https://build.nvidia.com` | `https://org.ngc.nvidia.com/setup/api-keys` → **Generate Personal Key** | `https://integrate.api.nvidia.com/v1` | `NVIDIA_API_KEY`, `NVIDIA_API_KEY_2` |
| Google Gemini (mevcut) | `https://aistudio.google.com` | `https://aistudio.google.com/apikey` | `https://generativelanguage.googleapis.com/v1beta/openai` | `GEMINI_API_KEY`, `GEMINI_API_KEY_2` |
| Cloudflare (mevcut) | `https://dash.cloudflare.com` | profil menüsü → **My Profile → API Tokens** + hesap kimliği URL'de | `https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1` | `CLOUDFLARE_API_KEY` + `CLOUDFLARE_ACCOUNT_ID` (×2) |
| OpenRouter (mevcut) | `https://openrouter.ai` | `https://openrouter.ai/settings/keys` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY`, `OPENROUTER_API_KEY_2` |
| Exa (arama, mevcut) | `https://exa.ai` | `https://dashboard.exa.ai/api-keys` | — | `EXA_API_KEY`, `EXA_API_KEY_2` |
| **2. dalga:** SambaNova | `https://cloud.sambanova.ai` | `https://cloud.sambanova.ai/apis` | `https://api.sambanova.ai/v1` | (kodda yok; `402` riski) |
| **2. dalga:** FLOPMesh | yok | `POST https://api.flopmesh.com/v1/free/keys` | `https://api.flopmesh.com/v1` | (kodda yok) |
| **2. dalga:** llm.kiwi | `https://llm.kiwi/login` | `https://llm.kiwi` → dashboard → key (`sk_kiwi_`) | `https://api.llm.kiwi/v1` | (kodda yok) |

Canlı model kimliği kontrolü (anahtarsız çalışabilenler):
`GET https://ai-gateway.kilo.ai/api/v1/models` · `GET https://router.requesty.ai/v1/models` ·
`GET https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/models` (OVH, kota için değil katalog için).

---

## 8. Canlı doğrulama sonucu (2027-01-01, merge sonrası) ve Z.ai `1305`

Deploy edilmiş sürümde `/testapi`: **13/14 yuva cevap verdi** (GROQ-1/2, NVIDIA-1/2,
CLOUDFLARE-1/2, GEMINI-1/2, REQUESTY-1, COHERE-1, KILO-1, EXA-1/2). `GEMINI-2`
düzeltmesi çalıştı (`gemini-3.5-flash-lite`, 0,5 sn). Tek hata:

```text
ZAI-1 · glm-4.7-flash · HTTP 429 ·
{"error":{"code":"1305","message":"The service may be temporarily overloaded, please try again later"}}
```

**Kök neden (kod değil, uç):** `1305` Z.ai'nin **platform yükü** yanıtıdır; resmi
doküman "该模型当前访问量过大" der ve "平台服务过载, 与单一账户的调用行为无直接关系"
notunu düşer — yani bizim eşzamanlılığımızı düşürmek 1305'i çözmez
(`docs.bigmodel.cn/cn/faq/api-code`, `docs.bigmodel.cn/cn/api/rate-limit`).
Hesabımızın limiti **`1302`**, dönemsel tavan **`1308`**tir; ikisi de farklı
davranır. Ek saha gözlemleri: bedava flash modeller **model başına ~1 eşzamanlı**
istek alıyor (`shahriarlabs.com` Z.ai notları), ve Aralık 2026 raporlarında
`glm-4.7-flash` ile `glm-4.6v-flash` ısrarla 1305 verirken `glm-4.5-flash`
yanıtlıyordu; `User-Agent` göndermeyen istekler de 1305 alabiliyor.

Koda işlenen sonuç (bu commit):

1. `zai-1` varsayılanı `glm-4.5-flash`; `glm-4.7-flash` katalog kartı olarak denenir.
2. Sağlayıcının iş kodu artık hatanın üstünde (`ProviderError.upstream_code`) ve
   `is_busy_error()` ile sınıflandırılıyor → 1305 yuvayı 60 sn dövmek yerine yalnız
   **O modeli** 15 sn çekiyor, kardeş modeller/ yuvalar denenmeye devam ediyor.
3. `FLEET_BUSY_RETRY=1` ile aynı yuvada tek ek deneme; 1302/1308 eski davranışta.
4. `FLEET_SLOT_CONCURRENCY=zai-1=1,zai-2=1` ile Z.ai'ye eşzamanlılık 1.
5. Z.ai dahil tüm OpenAI-uyumlu istekler düzgün `User-Agent` taşıyor.
6. `/testapi` ve `scripts/verify_fleet.py` artık `upstream_code` +
   `transient/upstream_busy` alanlarını yazıyor → panel "ölü API"demiyor.

Listede **olmayan** yuvalar: `zai-2`, `requesty-2` (ikinci anahtar/organizasyon yok)
ve `pollinations-1` (`FLEET_ALLOW_ANONYMOUS_SLOTS=false`). Panelde görünmeleri için
ikinci anahtarlar + o bayrak yeterli; sıra `PROVIDER_ORDER` kod varsayılanında hazır.

---

## 9. Kaynaklar

- Z.ai fiyat/eşzamanlılık: `https://docs.z.ai/guides/overview/pricing` ·
  `https://api.z.ai/api/paas/v4` (OpenAI uyumlu uç)
- Z.ai/BigModel hata kodları: `https://docs.z.ai/api-reference/api-code` (1305 = 429,
  1302 = hesap limiti, 1308 = dönemsel tavan) · `https://docs.bigmodel.cn/cn/faq/api-code` ·
  eşzamanlılık birimi ve 1305'in "tek hesapla ilgisi yok" notu:
  `https://docs.bigmodel.cn/cn/api/rate-limit`
- Z.ai 1305 saha raporları (Aralık 2026): `https://shahriarlabs.com/.../zai/` ·
  `glm-ai.chat/docs/glm-api-rate-limits/` · `github.com/zai-org/feedback/issues/1630`
- Requesty free plan: `https://www.requesty.ai/free-models` ·
  `https://docs.requesty.ai/features/free-models` · limits 200/gün + 20 RPM
- Kilo AI Gateway: `https://kilo.ai/docs/gateway/models-and-providers` ·
  `https://kilo.ai/docs/gateway/usage-and-billing` (200 istek/saat, anonim+girişli)
- Pollinations: `https://gen.pollinations.ai/docs/tag/quick-start` (Classic: anahtarsız,
  45 sn, 100/gün, 1.500 token, 16.000 karakter)
- Cohere rate limits: `https://docs.cohere.com/docs/rate-limits` (trial: 20 RPM/model,
  1.000 çağrı/ay) · OpenAI uyumu: `https://api.cohere.ai/compatibility/v1`
- Ölü rotalar: GitHub Models emeklilik duyurusu (30 Tem 2026) ·
  HF Inference Providers ücretsiz katman kaldırılması (7 Eki 2026) ·
  Mistral Free mode API kapsamı (20 Kas 2026) · Cerebras (21 Tem 2026) ·
  Hetzner deney sonu (8 Ara 2026) · OVH anonim kota gözlemi (9 Ara 2026) ·
  Chutes (Şub–Mar 2026)
- Karşılaştırma dizinleri (günlük kontrol için): `https://free-llm.com` ·
  `https://freellmapihub.com` · `https://freellmapi.co` ·
  `https://github.com/nejib1/Free-LLM` · `https://github.com/mnfst/awesome-free-llm-apis`
