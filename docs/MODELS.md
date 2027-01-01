# Model listesi ve sınırları

Her yapılandırılmış yuva tek model kullanır. Filo on sağlayıcıdan oluşur: dört
**ana** yuvada ikişer yuva (Groq, NVIDIA, Cloudflare, Gemini), ikişer yuva
OpenRouter / Z.ai / Requesty ve tek yuva Cohere / Kilo / Pollinations. Yuvaların
tek tanımı `app/providers/__init__.py: FLEET_SLOTS`tur — panel, probe ve
`/readyz` aynı tabloyu okur.

Model kimliklerinin **tek kaynağı koddur**: `app/core/config.py` içindeki
`*_model` / `*_model_2` alanları (`PROVIDER_SLOTS` kaç yuva olduğunu söyler). Aynı
adlı ortam değişkenleri (`NVIDIA_MODEL`, `GEMINI_MODEL`, …) okunmaz; tanımlıysa
açılışta yalnız adları `model_env_ignored` uyarısıyla loglanır.

| Yuva | Sağlayıcı | 1. Yuva Modeli (`*_model`) | 2. Yuva Modeli (`*_model_2`, boşsa 1. ile aynı) | Rol |
|---|---|---|---|---|
| `groq-1/2` | Groq | `qwen/qwen3.8-27b` | `openai/gpt-oss-20b` | Güçlü birinci yuva + hızlı ikinci yuva (model başına `10 RPM · 100 RPD · 8K TPM · 200K TPD`) |
| `nvidia-1/2` | NVIDIA NIM | `nvidia/nemotron-3.5-super-vl-120b-a12b` | `nvidia/nemotron-3-ultra-550b-a55b` | Güçlü genel model + ikinci güçlü model; Super VL görsel de alır |
| `cloudflare-1/2` | Cloudflare Workers AI | `@cf/zai-org/glm-4.7-flash` | `@cf/meta/llama-3.3-70b-instruct-fp8-fast` | Kota verimli (`10.000 neuron/gün/hesap`, 131K / 24K bağlam) |
| `gemini-1/2` | Google Gemini | `gemini-helium` | `gemini-3.5-flash-lite` | En güçlü model + **aynı anahtarla doğrulanmış** hızlı yedek (Hydrogen TimeoutError verdiği için varsayılan değil; 2027-01-01'de katalogdan da çıkarıldı) |
| `openrouter-1/2` *(opsiyonel)* | OpenRouter `:free` | `nvidia/nemotron-3.5-super-vl:free` | `nvidia/nemotron-3-ultra-550b-a55b:free` | Kartsız ek yedek (50 RPD/anahtar, 20 RPM) |
| `zai-1/2` *(2027-01)* | Z.ai / Zhipu | `glm-4.5-flash` | `glm-4.6v-flash` | Kartsız kayıt, flash modeller `0$`; 2. yuva görsel girdi için. `glm-4.7-flash` canlıda 1305 (uç yükü) verdiği için varsayılan değil, katalog kartı olarak deneniyor |
| `requesty-1/2` *(2027-01)* | Requesty | `google/gemma-4-31b-it` | `nvidia/nemotron-3.5-lightning-30b-a3b` | Kartsız 200 istek/gün + 20 RPM; 1. yuva görsel |
| `cohere-1` *(2027-01)* | Cohere trial | `command-a-03-2025` | — | Aylık yenilenen 1.000 çağrı hakki (ticari kullanıma kapalı) |
| `kilo-1` *(2027-01, anahtarsız olabilir)* | Kilo AI Gateway | `nvidia/nemotron-3.5-super-vl:free` | — | 200 istek/saat, IP başına; OpenRouter `:free` aynası |
| `pollinations-1` *(2027-01, anahtarsız)* | Pollinations Classic | `openai` | — | Kimlik/kart istemeyen son yedek: 45 sn aralık, 100 yanıt/gün |
| `web` *(sanal model)* | Exa + Tavily + Serper | Arama sonucu → `fleet` özeti | `EXA_API_KEY_2`, `TAVILY_API_KEY_2` | Canlı haber / güncel durum araması (`/web`, `/takip`) |
| `fast` / `deep` / `code` / `vision` | Görev profilleri | En uygun yuva sırası seçilir | Otomatik failover korunur | Hız, derin analiz, kod ve görsel (`image_url`) işleri |

> Kodda `*_model_2` boş bırakılırsa 2. yuva 1. yuvanın modelini paylaşır.

## 1. Token sınırları (resmî doküman)

| Model | Bağlam (giriş) | En fazla çıkış | Giriş türleri | Öne çıkan yetenekler |
|---|---|---|---|---|
| `qwen/qwen3.8-27b` (Groq) | 131.072 | 16.384 (bu serviste **4.096**, §2) | metin, görsel (bu serviste metin) | reasoning, JSON, tool use, ~450 tok/sn, Preview |
| `openai/gpt-oss-120b` (Groq) | 131.072 | 65.536 (bu serviste **4.096**, §2) | metin | reasoning (dahili), JSON mode, function calling, ~500 tok/sn |
| `nvidia/nemotron-3.5-super-vl-120b-a12b` / `nvidia/nemotron-3-ultra-550b-a55b` | NVIDIA kataloğu | **4.096** (muhafazakâr) | metin (Super VL görsel de alır) | Ultra'yı kullanıcı kendi anahtarıyla doğruladı; Super VL deploy sonrası `/testapi` ile kontrol edilecek |
| `@cf/zai-org/glm-4.7-flash` | 131.072 | 131.072 (üst sınır = bağlam; pratikte `max_completion_tokens` ile) | metin | reasoning, multi-turn tool calling, JSON şema, 100+ dil, zero data retention |
| `gemini-helium` / `gemini-3.5-flash-lite` | Güncel model/project dokümanı esas alınır | Kod tavanı 65.536 | metin, görsel | Düşünme kapatılamaz ve çıktı tavanından yer; Helium 2027-01-01 `/testapi` çıktısında 4,8 sn, flash-lite aynı yuvada daha önce başarılıydı |
| `glm-4.5-flash` / `glm-4.7-flash` / `glm-4.6v-flash` (Z.ai) | 128K–200K | 16.384 (kod tavanı) | metin / görsel (`4.6v`) | Ücretsiz flash ailesi; **model başına ~1 eşzamanlı istek** → `ZAI_RPM_PER_SLOT=8`, `FLEET_SLOT_CONCURRENCY=zai-1=1,zai-2=1`. 2027-01-01 canlıda `4.7` ilk istekte 429/**1305** (uç yükü) verdi, `4.5` yanıtladı |
| `google/gemma-4-31b-it`, `nvidia/nemotron-3.5-lightning-30b-a3b` (Requesty) | 262K / 1M | 4.096 | metin, görsel (Gemma, Nano Omni) | 200 istek/gün **tüm ücretsiz modellerde ortak** → tek günlük tavan |
| `command-a-03-2025` (Cohere) | 256K | 4.096 | metin | Trial anahtarı: 20 RPM/model + **1.000 çağrı/ay**; üretim/ticari kullanım yasak |
| `nvidia/nemotron-3.5-super-vl:free` (Kilo) | 1M | 4.096 | metin, görsel | Anonim kullanılabilir (200 istek/saat/IP); NVIDIA uçları prompt kaydedebilir |
| `openai` (Pollinations Classic) | 16.000 karakter prompt | **1.500** | metin | Anahtarsız; 45 sn aralık, 100 yanıt/gün/IP, 402 + `Retry-After` |

Kaynaklar (yeni modeller 2026-12-23, diğerleri 2026-12-01):

- Groq model tablosu: <https://console.groq.com/docs/models> — `openai/gpt-oss-120b`
  satırı: 131.072 bağlam / 65.536 tamamlama, 250K TPM / 1K RPM (Developer plan).
- Groq hız sınırları: <https://console.groq.com/docs/rate-limits> — ücretsiz katmanda
  gpt-oss-120b, gpt-oss-20b ve qwen3.8-27b için **model başına** 10 RPM, 100 RPD,
  8.000 TPM, 200.000 TPD (14 Aralık'ta 30 RPM / 1.000 RPD'den düştü).
- Groq Qwen: <https://console.groq.com/docs/model/qwen/qwen3.8-27b> ve
  <https://console.groq.com/docs/reasoning> — Preview model; Groq kaldırabilir.
- Gemini Helium / 4 Hydrogen: <https://aistudio.google.com/docs/models> ve
  <https://ai.google.dev/gemini-api/docs/pricing> — ikisi de ücretsiz katmanda.
- Nemotron 3.5 Super VL: NVIDIA `/v1/models` listesinde
  `nvidia/nemotron-3.5-super-vl-120b-a12b`; OpenRouter'da
  <https://openrouter.ai/nvidia/nemotron-3.5-super-vl:free>.
- NVIDIA NIM referansı: <https://docs.api.nvidia.com/nim/reference/meta-llama-3_3-70b-instruct-infer>
  — `max_tokens`: **1..4096**, varsayılan 1024.
- NVIDIA NIM model kataloğu: <https://build.nvidia.com/> — kullanıcı, `nvidia/nemotron-3-ultra-550b-a55b` ve `nvidia/nemotron-3.5-lightning-30b-a3b` kimliklerini kendi API anahtarıyla denediğini ve çalıştığını bildirdi; bu uygulamanın Render yuvalarında ayrıca `/testapi` gerekir.
- Cloudflare model sayfası: <https://developers.cloudflare.com/workers-ai/models/glm-4.7-flash/>
  — 131.072 bağlam; function calling, reasoning, zero data retention; 1M giriş
  0,0605 $ / 1M çıkış 0,40 $.
- Gemini model kataloğu: <https://ai.google.dev/gemini-api/docs/models> — kullanılabilirlik ve kota proje/model bazında değişir; `gemini-3.5-flash-lite` başarıyla görülen Gemini-2 canlı `/testapi` sonucuna dayanır.
- Gemini hız sınırları: <https://aistudio.google.com/docs/rate-limits> — limitler
  proje bazındadır ve **model bazında AI Studio'da** görünür; RPD gece yarısı
  Pasifik'te sıfırlanır.

## 2. Bu servisin uyguladığı zarf

Kod, istemci ne isterse istesin isteği şu zarfa sokar:

| Kural | Değer | Nerede |
|---|---|---|
| Ortak çıktı zarfı | `FLEET_MAX_OUTPUT_TOKENS=8192` | `app/core/config.py:90` |
| Sağlayıcı tavanı | çıktı = **min(ortak zarf, sağlayıcı tavanı)** | `app/providers/__init__.py: output_cap()` |
| Groq | **4.096** | ücretsiz katmanın 8.000 token/dk sınırı; aşağıdaki nota bakın |
| NVIDIA | **4.096** | sağlayıcı tavanı ortak zarftan küçük |
| Cloudflare | 8.192 | tavan 131.072 |
| Gemini | 8.192 | tavan 65.536 |
| Z.ai | 8.192 | tavan 16.384 |
| Requesty / Kilo | 4.096 | üst akış NIM tavanı |
| Cohere | 4.096 | Command A çıktı tavanı |
| Pollinations | **1.536** | uç 1.500 token yanıt verir; üstü 413 |
| Prompt zarfı | 240.000 karakter | `app/core/config.py` (prompt envelope) |
| Görünen model kimliği | `fleet` (+ `max`, `max-auto`, `free` takma adları) | `config/models.yaml` |

**2026-12-01 düzeltmesi:** Bu dosya yazılırken NVIDIA NIM'in `max_tokens` üst
sınırının 4.096 olduğu doğrulandı. Önce kod her yuvaya 8.192 gönderiyordu; NVIDIA
yuvası bu isteği `422` ile reddederdi (yani `nvidia-1/2` fiilen ölü yuvaydı ve
failover'ı boşa harcatırdı). Artık çıktı tavanı sağlayıcı başına hesaplanıyor;
`/v1/admin/providers` yanıtında `output_cap` alanı gerçek değeri gösterir.

**Groq 8.000 token/dk ve `max_tokens`:** Groq bu sınıra prompt ile *istenen*
çıktıyı birlikte sayar ve toplam 8.000'i aşan isteği HTTP 413 ile reddeder. İstemci
`max_tokens` vermezse kod 8.192 yazıyordu; bu tek başına sınırı aşar. Bu yüzden
bütün Groq modellerinde tavan 4.096'dır. Yaklaşık 3.900 token'dan uzun prompt yine
413 alır ve istek sıradaki yuvaya geçer. Qwen'e ayrıca `reasoning_effort=low` ve
`reasoning_format=hidden` gönderilir: düşünme de çıktıdan yer ve varsayılan biçimde
metne `<think>` olarak karışabilir.

## 3. Ücretsiz katman gerçekleri (planlama için)

| Sağlayıcı | Ücretsiz sınır | Pratik anlamı |
|---|---|---|
| Groq | Model başına 10 RPM · 100 istek/gün · **8.000 token/dk** · 200.000 token/gün | 8K TPM en bağlayıcı olan: ~24.000 karakterlik prompt tek başına dakikalık kotayı doldurur. Uzun promptlar burada 413 alır → failover devreye girer. |
| NVIDIA | Yayımlanmamış rate limit; **günlük tavan yok** | Kredi paneli 2025-09'da kaldırıldı. Topluluk gözlemi ~40 RPM; ToS yalnız prototip/test için. |
| Cloudflare | **10.000 neuron/gün** (00:00 UTC) | GLM-4.7-Flash 1M giriş = 5.500 neuron, 1M çıkış = 36.400 neuron; günde ~1,8M giriş token karşılığı. Kota biterse 429 / Cloudflare kodu 3036. |
| Gemini | Proje bazlı; AI Studio'da görünür | Aynı projedeki iki anahtar bağımsız kota **değildir**. |

## 4. Kararlar ve açık noktalar

1. **Seçim (2026-12-23):** Öncelik güçtür; hız `groq-2`'de tutulur. Yeni birinci
   yuva modelleri belgelerden seçildi, bu servisin anahtarlarıyla canlı denenmedi:
   deploy sonrası `/testapi` şarttır. Model değiştirmek için `app/core/config.py`
   düzenlenir; panel değeri etkisizdir.
2. **Önceki test geçmişi:** Kullanıcının `/testapi` çıktısında `meta/llama-3.3-70b-instruct` ve `deepseek-ai/deepseek-v4-flash` HTTP 410, `gemini-2.5-flash` HTTP 404 verdi. Gemini için `gemini-3.5-flash-lite` seçildi; aynı botun Gemini-2 yuvasında bu model başarılıydı. NVIDIA için kullanıcının kendi anahtarıyla çalıştığını belirttiği `nvidia/nemotron-3-ultra-550b-a55b` ve `nvidia/nemotron-3.5-lightning-30b-a3b` seçildi; servis ortamındaki yuvalarda son doğrulama deploy sonrası `/testapi` ile yapılmalıdır. 2026-12-23'te aynı iki kapalı ad `/testapi` çıktısında yeniden görüldü; bu adlar kod varsayılanı değildi. Bu yüzden model adları artık ortamdan okunmaz.
3. **NVIDIA çıktısı 4.096:** Uzun yanıt isteyen istemci bu yuvada 4K'da kesilir;
   kesme olmaması için sıralamada Groq/Gemini önde (mevcut varsayılan sıra böyle).
4. **Yeniden doğrulama:** Model kimlikleri sağlayıcı panelinde kayabilir. Kontrol:
   `python scripts/verify_fleet.py` (Render Shell) ya da
   `curl -H "Authorization: Bearer …" $BASE/v1/admin/providers`.

## 5. Sağlayıcı limitleri ve kod varsayılanları

Bu tablo **2026-12-12** tarihinde, Groq satırı **2026-12-23** tarihinde sağlayıcı
belgelerinden okunmuştur. Groq ve Gemini Flash için kod varsayılanı gerçek sınırdan
yüksektir; aşım 429 ile fark edilir ve istek sıradaki yuvaya geçer. Sayılar
sözleşme değil gözlemdir: sağlayıcı değiştirirse env ile güncellenir.

| Sağlayıcı | Dakikalık (ücretsiz) | Günlük (ücretsiz) | Hesap/anahtar | Kod varsayılanı |
|---|---|---|---|---|
| Groq | 10 RPM · 8K TPM (model başına) | 100 RPD · 200K TPD (model başına) | **Organizasyon** (anahtar çoğaltmak kotayı çoğaltmaz) | `GROQ_RPM_PER_SLOT=20` · `GROQ_DAILY_PER_SLOT=1000` |
| NVIDIA NIM | ~40 RPM (yayımlanmamış) | tavan yok | Hesap | `NVIDIA_RPM_PER_SLOT=20` · `NVIDIA_DAILY_PER_SLOT=0` |
| Cloudflare Workers AI | istek sayısı değil **neuron** | 10.000 neuron/gün | Hesap | `CLOUDFLARE_RPM_PER_SLOT=10` · `CLOUDFLARE_DAILY_PER_SLOT=0` |
| Gemini (flash-lite) | 15 RPM · 250K TPM | 500 RPD | **Proje** (Pasifik gece yarısı sıfırlanır) | `GEMINI_RPM_PER_SLOT=10` · `GEMINI_DAILY_PER_SLOT=500` |
| Gemini (3.x flash / preview) | 5 RPM | **20 RPD** | Proje | aynı env, yuva bazlı istisna yok → küçük tavanı olan yuvayı ayrı anahtar/projeye koyun |
| OpenRouter (`:free`) | 20 RPM | 50 RPD (ömür boyu ≥$10 kredide 1.000) | Hesap, UTC sıfırlama | `OPENROUTER_RPM_PER_SLOT=15` · `OPENROUTER_DAILY_PER_SLOT=50` |
| Z.ai (GLM flash) | yayımlanmadı; **model başına ~1 eşzamanlı** | yayımlanmadı | Hesap (kartsız kayıt) | `ZAI_RPM_PER_SLOT=8` · `ZAI_DAILY_PER_SLOT=0` |
| Requesty (free) | 20 RPM | 200 RPD (tüm ücretsiz modellerde ortak) | Organizasyon | `REQUESTY_RPM_PER_SLOT=15` · `REQUESTY_DAILY_PER_SLOT=180` |
| Cohere (trial) | 20 RPM / model | — (aylık) | Hesap; **1.000 çağrı/ay** | `COHERE_RPM_PER_SLOT=12` · `COHERE_DAILY_PER_SLOT=30` |
| Kilo AI Gateway | 200 istek/**saat** (IP) | saatlik pencere | IP (anonim) / hesap | `KILO_RPM_PER_SLOT=15` · `KILO_DAILY_PER_SLOT=0` |
| Pollinations Classic | 1 istek / 45 sn (IP) | 100 yanıt/gün (00:00 UTC) | IP | `POLLINATIONS_RPM_PER_SLOT=1` · `POLLINATIONS_DAILY_PER_SLOT=90` |

> **2027-01-01:** Satırlar sağlayıcı belgelerinden ve 2026-11/12 tarihli canlı
> denetimlerden okundu; kaynağı ve şüphe derecesi
> `docs/FREE_FLEET_ARASTIRMA_2027_01_01.md` dosyasında. Kilo ve Pollinations
> anahtarsız çalışabildiği için `FLEET_ALLOW_ANONYMOUS_SLOTS` ile açılır.

**Neden kod varsayılanı belgeden düşük?** Aynı anahtar iki yuvada
kullanılabildiği ve iki yuva aynı süreçte koştuğu için toplam hız
`2 × RPM_PER_SLOT` olur. Belgedeki tavana dayanmak yerine ~%30 pay bırakılır;
böylece iki yuva birlikte çalışırken de sağlayıcı limitine çarpılmaz.

**Günlük tavan kime uygulanır?** Yuva adına değil **anahtar parmak izine**
(SHA-256 ilk 12 karakter). İki yuva aynı anahtarı paylaşıyorsa tek tavan geçerli
olur — sağlayıcı da öyle sayar. Defter `STATE_DIR/fleet_quota.json` dosyasına
atomik yazılır; Render free planı uyuduğu için bu kalıcılık **zorunludur**,
aksi yoksa her uyanışta sayaç sıfırlanır.

**Neden Cloudflare günlük tavanı 0?** Cloudflare istek değil *neuron* sayar;
istek sayacı ile neuron bütçesi arasında model ve token uzunluğuna bağlı bir
dönüşüm vardır (~1K giriş + 300 çıkış ≈ 191 gpt-oss-120b isteği). Yanlış bir
istek tavanı yazmak ya kotayı erken keser ya da hiç korumaz. Neuron tüketimi
`last_error`/`429` üzerinden görülür ve yuva cooldown'a alınır.

**Hiçbir sağlayıcı "günlük kota bitti" durumunu ayrı kodla bildirmiyor.**
Hepsi `429` döner. Günlük/dakikalık ayrımı yerel sayaçla yapılır: tüm yuvalar
günlük tavanda ise istemciye `429` + `retry-after: <UTC gece yarısına kalan
saniye>` döner (502 değil). Dakikalık tavan aşımında `retry-after` sağlayıcıdan
gelir, yoksa kısa bir bekleme uygulanır.

**Kaynaklar.** `console.groq.com/docs/rate-limits` ·
`openrouter.ai/docs/api-reference/limits` · `ai.google.dev/gemini-api/docs/rate-limits`
· `developers.cloudflare.com/workers-ai/platform/pricing` · `build.nvidia.com`.

## 6. Değişiklik geçmişi

| Tarih | Değişiklik |
|---|---|
| 2027-01-01 (3) | **Sessiz ayar hataları:** `FLEET_MAX_ATTEMPTS_PER_REQUEST=0` artık gerçekten sınırsız; `PROVIDER_ORDER` çıplak/eski adları (`groq`→`groq-1`) normalize ediyor, boş değer kod varsayılanına düşüyor, mükerrer adlar tek sayılıyor, eşleşmeyen adlar loglanıp `/v1/admin/config`te görünüyor; `/v1/models?code=true|false` filtresi eklendi. Kaynak: `docs/CODE_REVIEW_2027_01_01.md` §4. |
| 2027-01-01 (2) | **Z.ai 1305 düzeltmesi:** 13/14 yuva canlı doğrulandı; tek hata `ZAI-1 · glm-4.7-flash · 429 · 1305`. 1305 = Z.ai platform yükü (hesabın limiti **1302**), bedava flash = model başına ~1 eşzamanlı → slot varsayılanı `glm-4.5-flash`'a alındı, `FLEET_SLOT_CONCURRENCY` ile zai yuvalarına eşzamanlılık 1, `FLEET_BUSY_RETRY=1` ile geçici yükte aynı yuvada tek ek deneme, 1305 artık yuvayı değil yalnız modeli 15 sn çekiyor (yuva cooldown'u yok, kardeş modeller deneniyor); Z.ai isteklerine düzgün `User-Agent`. Ölü `gemini-4-hydrogen` katalog kartı silindi. Kaynak: docs.z.ai/api-reference/api-code, docs.bigmodel.cn/cn/faq/api-code. |
| 2027-01-01 | **Arızalı yuva düzeltmesi:** `gemini-2` varsayılanı `gemini-4-hydrogen` → `gemini-3.5-flash-lite` (2027-01-01 `/testapi`: TimeoutError). **Filo genişlemesi:** Z.ai (`zai-1/2`), Requesty (`requesty-1/2`), Cohere (`cohere-1`), Kilo (`kilo-1`), Pollinations (`pollinations-1`) eklendi; hepsi kartsız ve kotası yenilenen katmanlar. Yuvalar tek tabloya (`FLEET_SLOTS`) taşındı; `/v1/models` `tier`/`vision`/`code` alanları + `?tier=&vision=&provider=` filtreleri; `verify_fleet.py` artık `--catalog`, `--vision`, `--all` bayraklarıyla **model bazlı** doğrulama yapıyor. Anahtarsız yuvalar `FLEET_ALLOW_ANONYMOUS_SLOTS=false` varsayılanıyla kapalı. Kaynak: `docs/FREE_FLEET_ARASTIRMA_2027_01_01.md`. |
| 2026-12-23 | Model adlarının tek kaynağı kod oldu; `*_MODEL` ortam değişkenleri okunmuyor. Yeni varsayılanlar: groq-1 Qwen 3.8 27B, nvidia-1 Nemotron 3.5 Super VL, nvidia-2 Nemotron 3 Ultra, gemini-1 Helium, gemini-2 4 Hydrogen, openrouter-1 Super VL, openrouter-2 Ultra. `groq-2` ve Cloudflare modelleri değişmedi. Groq çıktı tavanı 4.096 oldu. `/testapi` ve `verify_fleet.py` 1.024 token ister. |
| 2026-12-12 | §5 eklendi: sağlayıcı limitleri belgeden okundu, `*_RPM_PER_SLOT` ve `*_DAILY_PER_SLOT` varsayılanları buna göre kalibre edildi; günlük tavan anahtar parmak izine bağlandı. NVIDIA kredi satırı güncellendi. |
| 2026-12-08 | Gemini ikinci yuvası için kullanıcı tarafından iki anahtarda test edilen `gemini-3-flash-preview` seçildi. NVIDIA Ultra ve Lightning doğrulanan güçlü/hızlı adaylar olarak korundu. |
| 2026-12-02 | `*_MODEL_2` ile 2. yuva model ayrımı, opsiyonel `openrouter-1/2` (`:free`) desteği ve Exa/Tavily/Serper tabanlı `model="web"` eklendi |
| 2026-12-07 | İlk NVIDIA adayının (`llama-3.3-nemotron-super-49b-v1`) de HTTP 410 verdiği canlı rapor sonrası, kullanıcı tarafından kendi anahtarıyla doğrulanmış `nemotron-3-ultra-550b-a55b` ve `nemotron-3.5-lightning-30b-a3b` NVIDIA yuvalarına atandı. |
| 2026-12-01 | Dosya açıldı; dört modelin bağlam/çıktı sınırları resmî dokümandan doğrulandı, NVIDIA 4.096 tavanı koda işlendi, Gemini kimliği `gemini-3.8-flash` olarak kaydedildi |
| 2026-11-30 | Filo ilk kez dört sağlayıcı + ikişer hesap olarak kuruldu (`FREE_FLEET_ARASTIRMA_2026_11_30.md`) |
