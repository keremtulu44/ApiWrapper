# Sabit model listesi ve sınırları (2026-12-01 doğrulandı)

Bu dosya **kilitli listedir**: filo dört sağlayıcıdan birer hesap kullanır ve her
hesapta tek bir model sabittir. Model kimlikleri Render panelindeki env
değerlerinden gelir; burada yazan değerler o env'lerin **beklenen** içeriğidir.

| Yuva | Sağlayıcı | 1. Yuva Modeli (`*_MODEL`) | 2. Yuva Modeli (`*_MODEL_2`, boşsa 1. ile aynı) | Rol |
|---|---|---|---|---|
| `groq-1/2` | Groq | `openai/gpt-oss-120b` | `openai/gpt-oss-20b` | Hızlı ve güçlü reasoning; günlük ana taşıyıcı (`30 RPM · 1.000 RPD · 8K TPM · 200K TPD`/hesap) |
| `nvidia-1/2` | NVIDIA NIM | `meta/llama-3.3-70b-instruct` | `deepseek-ai/deepseek-v4-flash` | Kararlı sohbet, kod & 1M bağlam MoE (`4096` çıkış tavanı) |
| `cloudflare-1/2` | Cloudflare Workers AI | `@cf/zai-org/glm-4.7-flash` | `@cf/meta/llama-3.3-70b-instruct-fp8-fast` | Kota verimli (`10.000 neuron/gün/hesap`, 131K / 24K bağlam) |
| `gemini-1/2` | Google Gemini | `gemini-3.8-flash` | `gemini-3.5-flash-lite` | Uzun bağlam (1M) + multimodal (`text/image/audio`) — proje bazlı ücretsiz kota |
| `openrouter-1/2` *(opsiyonel)* | OpenRouter `:free` | `nvidia/nemotron-3-ultra-550b-a55b:free` | `google/gemma-4-31b-it:free` | Kartsız ek yedek (50 RPD/anahtar, 20 RPM) |
| `web` *(sanal model)* | Exa + Tavily + Serper | Arama sonucu → `fleet` özeti | `EXA_API_KEY_2`, `TAVILY_API_KEY_2` | Canlı haber / güncel durum araması (`/web`, `/takip`) |
| `fast` / `deep` / `code` / `vision` | Görev profilleri | En uygun yuva sırası seçilir | Otomatik failover korunur | Hız, derin analiz, kod ve görsel (`image_url`) işleri |

> `*_MODEL_2` boş bırakılırsa 2. yuva otomatik olarak 1. yuvanın modelini
> paylaşır; iki hesap arasında model çeşitliliği veya kota bölüşümü istendiğinde
> `*_MODEL_2` ile ayrı model atanabilir.

## 1. Token sınırları (resmî doküman)

| Model | Bağlam (giriş) | En fazla çıkış | Giriş türleri | Öne çıkan yetenekler |
|---|---|---|---|---|
| `openai/gpt-oss-120b` | 131.072 | **65.536** | metin | reasoning (dahili), JSON mode, function calling, ~500 tok/sn |
| `meta/llama-3.3-70b-instruct` | 131.072 (NIM kartı) / 128K (Meta) | **4.096** (`max_tokens` 1..4096, varsayılan 1024) | metin | function calling; **structured output yok**, reasoning yok |
| `@cf/zai-org/glm-4.7-flash` | 131.072 | 131.072 (üst sınır = bağlam; pratikte `max_completion_tokens` ile) | metin | reasoning, multi-turn tool calling, JSON şema, 100+ dil, zero data retention |
| `gemini-3.8-flash` | 1.048.576 | **65.536** | metin, görsel, video, ses, PDF | thinking, function calling, structured output, code execution, context caching |

Kaynaklar (son doğrulama 2026-12-01):

- Groq model tablosu: <https://console.groq.com/docs/models> — `openai/gpt-oss-120b`
  satırı: 131.072 bağlam / 65.536 tamamlama, 250K TPM / 1K RPM (Developer plan).
- Groq hız sınırları: <https://console.groq.com/docs/rate-limits> — ücretsiz katman
  `openai/gpt-oss-120b`: **30 RPM, 1.000 RPD, 8.000 TPM, 200.000 TPD**.
- NVIDIA NIM referansı: <https://docs.api.nvidia.com/nim/reference/meta-llama-3_3-70b-instruct-infer>
  — `max_tokens`: **1..4096**, varsayılan 1024.
- NVIDIA model kartı: <https://build.nvidia.com/meta/llama-3_3-70b-instruct>
  — 131K bağlam, metin→metin, function calling var, structured output yok.
- Cloudflare model sayfası: <https://developers.cloudflare.com/workers-ai/models/glm-4.7-flash/>
  — 131.072 bağlam; function calling, reasoning, zero data retention; 1M giriş
  0,0605 $ / 1M çıkış 0,40 $.
- Gemini 3.8 Flash: <https://aistudio.google.com/docs/models/gemini-3.8-flash>
  — 1.048.576 giriş / 65.536 çıkış; ücretsiz katman **var** (veri ürün geliştirmede
  kullanılır).
- Gemini hız sınırları: <https://aistudio.google.com/docs/rate-limits> — limitler
  proje bazındadır ve **model bazında AI Studio'da** görünür; RPD gece yarısı
  Pasifik'te sıfırlanır.

## 2. Bu servisin uyguladığı zarf

Kod, istemci ne isterse istesin isteği şu zarfa sokar:

| Kural | Değer | Nerede |
|---|---|---|
| Ortak çıktı zarfı | `FLEET_MAX_OUTPUT_TOKENS=8192` | `app/core/config.py:90` |
| Sağlayıcı tavanı | çıktı = **min(ortak zarf, sağlayıcı tavanı)** | `app/providers/__init__.py: output_cap()` |
| Groq | 8.192 | sağlayıcı tavanı 65.536, bağlayıcı olan ortak zarf |
| NVIDIA | **4.096** | sağlayıcı tavanı ortak zarftan küçük |
| Cloudflare | 8.192 | tavan 131.072 |
| Gemini | 8.192 | tavan 65.536 |
| Prompt zarfı | 240.000 karakter | `app/core/config.py` (prompt envelope) |
| Görünen model kimliği | `fleet` (+ `max`, `max-auto`, `free`, `auto`, `default` takma adları) ve görev profilleri `web`/`fast`/`deep`/`code`/`vision` | `config/models.yaml` |
| Gerçek filo modelleri | `EXPOSE_FLEET_MODELS=true` (varsayılan) iken vitrinde ve çözümlemede | `app/main.py: register_fleet_models` |

**2026-12-01 düzeltmesi:** Bu dosya yazılırken NVIDIA NIM'in `max_tokens` üst
sınırının 4.096 olduğu doğrulandı. Önce kod her yuvaya 8.192 gönderiyordu; NVIDIA
yuvası bu isteği `422` ile reddederdi (yani `nvidia-1/2` fiilen ölü yuvaydı ve
failover'ı boşa harcatırdı). Artık çıktı tavanı sağlayıcı başına hesaplanıyor;
`/v1/admin/providers` yanıtında `output_cap` alanı gerçek değeri gösterir.

### 2.1 İstemcinin yazdığı `model` nasıl çözülür (2026-12-02)

Depo bir **yönlendiricidir**: istemcinin model adını bilmemesi isteğin
cevapsız kalması demek değildir. Çözümleme sırası
(`app/services/model_registry.py::resolve_lenient`):

| # | Kural | Örnek | Sonuç |
|---|---|---|---|
| 1 | Tam eşleşme / takma ad | `fleet`, `max`, `free`, `web`, `deep` | o profil |
| 2 | Gerçek filo modeli (vitrin kaydı) | `meta/llama-3.3-70b-instruct` | **o model**, yuvalarına sabitlenir |
| 3 | Sağlayıcı öneki soyulur | `openai/fleet`, `groq/fast-model`, `@cf/meta/llama-…` | öneksiz adla yeniden deneme |
| 4 | Aile adı | `groq`, `nvidia`, `cloudflare`, `gemini` | o ailenin tüm hesaplarında dengelenir |
| 5 | Görev anahtar kelimesi | `gpt-4o-mini` → `fast`, `deepseek-r1` → `deep`, `claude-3-5-sonnet-web-search` → `web`, `some-coder-model` → `code`, `gpt-4-vision` → `vision` | ilgili görev profili |
| 6 | Varsayılan | `gpt-4o`, `tamamen-uydurma-bir-ad`, `""` | `fleet` |

Anahtar kelimelerde uzunluk kuralı vardır: dört harften uzun anahtarlar alt dizi
olarak da eşleşir, daha kısa olanlar (`o1`, `r1`) yalnız **tam parça** olarak
eşleşir — böylece `video1-generator` yanlışlıkla `deep`'e düşmez.

**Karar istemciden gizlenmez.** Yanıt şu başlıkları taşır:

```
x-apiwrapper-model: fleet            # gerçekte kullanılan profil/model
x-apiwrapper-model-requested: gpt-4o # istemcinin yazdığı
x-apiwrapper-model-strategy: default_profile
```

Sunucu tarafında `model_fallback_applied` loglanır. `CORS_EXPOSE_HEADERS` bu
başlıkları içerir, dolayısıyla tarayıcıdaki istemciler de okuyabilir.

**İnce ayar kuralları:**

- Sabitlenen (`pin`) yuva görsel girdiyi kabul etmiyorsa pin **gevşetilir** ve çok
  modlu yuvalara geçilir: cevabın gelmesi pine sadakatten önce gelir.
- Aynı model iki hesapta tanımlıysa (`groq-1` + `groq-2`) istekler iki hesap
  arasında döner; kota tek hesapta birikmez.
- Vitrinde listelenmeyen bir ad bile istekleri cevaplar (6. kural). Yani
  `GET /v1/models` çıktısı bir *izin listesi* değil, *öneri listesidir*.
- `GET /v1/models/{id}` katıdır: vitrinde olmayan ad `404`.
- Katı davranış isteyen işletici `UNKNOWN_MODEL_POLICY=error` der: o zaman 6.
  kural çalışmaz, `404 model_not_found` döner (akışlı yolda bu ret SSE başlıkları
  gönderilmeden **önce** üretilir; istemci `200 + boş gövde` görmez).

Kayıt ve ölçümler: [`SORUN_TESPIT_2026_12_02.md`](SORUN_TESPIT_2026_12_02.md),
kilit testler: `tests/test_model_resolution.py` (55 vaka).

## 3. Ücretsiz katman gerçekleri (planlama için)

| Sağlayıcı | Ücretsiz sınır | Pratik anlamı |
|---|---|---|
| Groq | 30 RPM · 1.000 istek/gün · **8.000 token/dk** · 200.000 token/gün | 8K TPM en bağlayıcı olan: ~24.000 karakterlik prompt tek başına dakikalık kotayı doldurur. Uzun promptlar burada 429 alır → failover devreye girer. |
| NVIDIA | build.nvidia.com hesabı, kredi paneli | Panelde kalan kredi görünür; sabit RPM iddiası yok. Yerel varsayılan 5 RPM. |
| Cloudflare | **10.000 neuron/gün** (00:00 UTC) | GLM-4.7-Flash 1M giriş = 5.500 neuron, 1M çıkış = 36.400 neuron; günde ~1,8M giriş token karşılığı. Kota biterse 429 / Cloudflare kodu 3036. |
| Gemini | Proje bazlı; AI Studio'da görünür | Aynı projedeki iki anahtar bağımsız kota **değildir**. |

## 4. Kararlar ve açık noktalar

1. **Sabit liste, ama seçilebilir:** Yukarıdaki kimlikler dışında filo modeli
   eklenmez; varsayılan sunum `fleet` adı altındadır. **2026-12-02 düzeltmesi:**
   "istemci sağlayıcı seçmez" ifadesi artık tam doğru değil — istemci isterse
   gerçek bir modeli (`meta/llama-3.3-70b-instruct`) ya da bir aileyi (`groq`)
   yazarak sabitleyebilir (bkz. §2.1). Sağlayıcı seçimi *zorunlu* değildir,
   *mümkündür*: ad bilmeyen istemci `fleet` ile aynı kalitede cevap alır.
2. **Gemini kimliği güncellendi:** Eski kayıt `gemini-2.5-flash` idi. Google 2.5
   ailesine erişimi "daha önce kullanan hesaplar" ile sınırlandırdığı için yeni
   hesapta `model_not_found` riski var; yerine ücretsiz katmanı açık olan
   `gemini-3.8-flash` yazıldı. Panelde eski değer duruyorsa Render → Environment →
   `GEMINI_MODEL` güncellenmeli (değişiklik **restart** demektir).
3. **NVIDIA çıktısı 4.096:** Uzun yanıt isteyen istemci bu yuvada 4K'da kesilir;
   kesme olmaması için sıralamada Groq/Gemini önde (mevcut varsayılan sıra böyle).
4. **Yeniden doğrulama:** Model kimlikleri sağlayıcı panelinde kayabilir. Kontrol:
   `python scripts/verify_fleet.py` (Render Shell) ya da
   `curl -H "Authorization: Bearer …" $BASE/v1/admin/providers`.

## 5. Değişiklik geçmişi

| Tarih | Değişiklik |
|---|---|
| 2026-12-02 (2) | **Hoşgörülü model çözümlemesi (§2.1):** tanımadığımız ad artık isteği düşürmüyor, varsayılan profile yönlendiriliyor; gerçek filo modelleri ve aile adları vitrine/çözümlemeye eklendi (`EXPOSE_FLEET_MODELS`); karar `x-apiwrapper-model*` başlıklarıyla bildiriliyor; katı kip `UNKNOWN_MODEL_POLICY=error` ile korunuyor. Bozuk örnekleme parametreleri (`temperature`, `n`, `stop`, `response_format` …) kırpılarak cevaplanıyor. Kayıt: `SORUN_TESPIT_2026_12_02.md` (S-01, S-02, S-04) |
| 2026-12-02 | `*_MODEL_2` ile 2. yuva model ayrımı, opsiyonel `openrouter-1/2` (`:free`) desteği ve Exa/Tavily/Serper tabanlı `model="web"` eklendi |
| 2026-12-01 | Dosya açıldı; dört modelin bağlam/çıktı sınırları resmî dokümandan doğrulandı, NVIDIA 4.096 tavanı koda işlendi, Gemini kimliği `gemini-3.8-flash` olarak kaydedildi |
| 2026-11-30 | Filo ilk kez dört sağlayıcı + ikişer hesap olarak kuruldu (`FREE_FLEET_ARASTIRMA_2026_11_30.md`) |
