# Model listesi ve sınırları

Her yapılandırılmış yuva tek model kullanır; dört ana sağlayıcıda ikişer yuva
ve isteğe bağlı OpenRouter yuvaları vardır. Model kimlikleri Render panelindeki env
değerlerinden gelir; burada yazan değerler o env'lerin **beklenen** içeriğidir.

| Yuva | Sağlayıcı | 1. Yuva Modeli (`*_MODEL`) | 2. Yuva Modeli (`*_MODEL_2`, boşsa 1. ile aynı) | Rol |
|---|---|---|---|---|
| `groq-1/2` | Groq | `openai/gpt-oss-120b` | `openai/gpt-oss-20b` | Hızlı ve güçlü reasoning; günlük ana taşıyıcı (`30 RPM · 1.000 RPD · 8K TPM · 200K TPD`/hesap) |
| `nvidia-1/2` | NVIDIA NIM | `nvidia/nemotron-3-ultra-550b-a55b` | `nvidia/nemotron-3.5-lightning-30b-a3b` | Kullanıcının API anahtarıyla çalışan model kataloğundan teyit ettiği güçlü genel model + hızlı yedek |
| `cloudflare-1/2` | Cloudflare Workers AI | `@cf/zai-org/glm-4.7-flash` | `@cf/meta/llama-3.3-70b-instruct-fp8-fast` | Kota verimli (`10.000 neuron/gün/hesap`, 131K / 24K bağlam) |
| `gemini-1/2` | Google Gemini | `gemini-3.5-flash-lite` | `gemini-3-flash-preview` | Kullanıcı her iki modeli iki anahtarda metin isteğiyle doğruladı; preview değişebilir. |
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
| `nvidia/nemotron-3-ultra-550b-a55b` / `nvidia/nemotron-3.5-lightning-30b-a3b` | NVIDIA kataloğu; kullanıcı bu anahtarla gördüğünü bildirdi | **4.096** (muhafazakâr) | metin | Kullanıcı API anahtarıyla çalıştıklarını bildirdi; uygulama yuvalarında deploy sonrası Telegram `/testapi` ile kontrol edilecek |
| `@cf/zai-org/glm-4.7-flash` | 131.072 | 131.072 (üst sınır = bağlam; pratikte `max_completion_tokens` ile) | metin | reasoning, multi-turn tool calling, JSON şema, 100+ dil, zero data retention |
| `gemini-3.5-flash-lite` | Güncel model/project dokümanı esas alınır | Kod tavanı 65.536 | Metin (bu servis yolunda) | Kullanıcı her iki anahtarla metin yanıtı doğruladı; uygulamada ayrıca test edilmeli |

Kaynaklar (son doğrulama 2026-12-01):

- Groq model tablosu: <https://console.groq.com/docs/models> — `openai/gpt-oss-120b`
  satırı: 131.072 bağlam / 65.536 tamamlama, 250K TPM / 1K RPM (Developer plan).
- Groq hız sınırları: <https://console.groq.com/docs/rate-limits> — ücretsiz katman
  `openai/gpt-oss-120b`: **30 RPM, 1.000 RPD, 8.000 TPM, 200.000 TPD**.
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
| Groq | 8.192 | sağlayıcı tavanı 65.536, bağlayıcı olan ortak zarf |
| NVIDIA | **4.096** | sağlayıcı tavanı ortak zarftan küçük |
| Cloudflare | 8.192 | tavan 131.072 |
| Gemini | 8.192 | tavan 65.536 |
| Prompt zarfı | 240.000 karakter | `app/core/config.py` (prompt envelope) |
| Görünen model kimliği | `fleet` (+ `max`, `max-auto`, `free` takma adları) | `config/models.yaml` |

**2026-12-01 düzeltmesi:** Bu dosya yazılırken NVIDIA NIM'in `max_tokens` üst
sınırının 4.096 olduğu doğrulandı. Önce kod her yuvaya 8.192 gönderiyordu; NVIDIA
yuvası bu isteği `422` ile reddederdi (yani `nvidia-1/2` fiilen ölü yuvaydı ve
failover'ı boşa harcatırdı). Artık çıktı tavanı sağlayıcı başına hesaplanıyor;
`/v1/admin/providers` yanıtında `output_cap` alanı gerçek değeri gösterir.

## 3. Ücretsiz katman gerçekleri (planlama için)

| Sağlayıcı | Ücretsiz sınır | Pratik anlamı |
|---|---|---|
| Groq | 30 RPM · 1.000 istek/gün · **8.000 token/dk** · 200.000 token/gün | 8K TPM en bağlayıcı olan: ~24.000 karakterlik prompt tek başına dakikalık kotayı doldurur. Uzun promptlar burada 429 alır → failover devreye girer. |
| NVIDIA | Yayımlanmamış rate limit; **günlük tavan yok** | Kredi paneli 2025-09'da kaldırıldı. Topluluk gözlemi ~40 RPM; ToS yalnız prototip/test için. |
| Cloudflare | **10.000 neuron/gün** (00:00 UTC) | GLM-4.7-Flash 1M giriş = 5.500 neuron, 1M çıkış = 36.400 neuron; günde ~1,8M giriş token karşılığı. Kota biterse 429 / Cloudflare kodu 3036. |
| Gemini | Proje bazlı; AI Studio'da görünür | Aynı projedeki iki anahtar bağımsız kota **değildir**. |

## 4. Kararlar ve açık noktalar

1. **Seçim:** Yukarıdaki modeller yuva varsayılanlarıdır; ortam değişkenleriyle değiştirilebilir. `fleet` istekleri yuvalar arasında yönlendirilir.
2. **Önceki test geçmişi:** Kullanıcının `/testapi` çıktısında `meta/llama-3.3-70b-instruct` ve `deepseek-ai/deepseek-v4-flash` HTTP 410, `gemini-2.5-flash` HTTP 404 verdi. Gemini için `gemini-3.5-flash-lite` seçildi; aynı botun Gemini-2 yuvasında bu model başarılıydı. NVIDIA için kullanıcının kendi anahtarıyla çalıştığını belirttiği `nvidia/nemotron-3-ultra-550b-a55b` ve `nvidia/nemotron-3.5-lightning-30b-a3b` seçildi; servis ortamındaki yuvalarda son doğrulama deploy sonrası `/testapi` ile yapılmalıdır. Render'da `sync: false` env override varsa kod varsayılanı onu ezmez: `NVIDIA_MODEL`, `NVIDIA_MODEL_2`, `GEMINI_MODEL` ve `GEMINI_MODEL_2` değerlerini Environment panelinde güncelleyip servisi yeniden başlatın; ardından Telegram `/testapi` ile kontrol edin.
3. **NVIDIA çıktısı 4.096:** Uzun yanıt isteyen istemci bu yuvada 4K'da kesilir;
   kesme olmaması için sıralamada Groq/Gemini önde (mevcut varsayılan sıra böyle).
4. **Yeniden doğrulama:** Model kimlikleri sağlayıcı panelinde kayabilir. Kontrol:
   `python scripts/verify_fleet.py` (Render Shell) ya da
   `curl -H "Authorization: Bearer …" $BASE/v1/admin/providers`.

## 5. Sağlayıcı limitleri ve kod varsayılanları

Bu tablo **2026-12-12** tarihinde sağlayıcı belgelerinden okunmuştur. Sayılar
sözleşme değil gözlemdir: sağlayıcı değiştirirse env ile güncellenir.

| Sağlayıcı | Dakikalık (ücretsiz) | Günlük (ücretsiz) | Hesap/anahtar | Kod varsayılanı |
|---|---|---|---|---|
| Groq | 30 RPM · 8K TPM | 1.000 RPD · 200K TPD | **Organizasyon** (anahtar çoğaltmak kotayı çoğaltmaz) | `GROQ_RPM_PER_SLOT=20` · `GROQ_DAILY_PER_SLOT=1000` |
| NVIDIA NIM | ~40 RPM (yayımlanmamış) | tavan yok | Hesap | `NVIDIA_RPM_PER_SLOT=20` · `NVIDIA_DAILY_PER_SLOT=0` |
| Cloudflare Workers AI | istek sayısı değil **neuron** | 10.000 neuron/gün | Hesap | `CLOUDFLARE_RPM_PER_SLOT=10` · `CLOUDFLARE_DAILY_PER_SLOT=0` |
| Gemini (flash-lite) | 15 RPM · 250K TPM | 500 RPD | **Proje** (Pasifik gece yarısı sıfırlanır) | `GEMINI_RPM_PER_SLOT=10` · `GEMINI_DAILY_PER_SLOT=500` |
| Gemini (3.x flash / preview) | 5 RPM | **20 RPD** | Proje | aynı env, yuva bazlı istisna yok → küçük tavanı olan yuvayı ayrı anahtar/projeye koyun |
| OpenRouter (`:free`) | 20 RPM | 50 RPD (ömür boyu ≥$10 kredide 1.000) | Hesap, UTC sıfırlama | `OPENROUTER_RPM_PER_SLOT=15` · `OPENROUTER_DAILY_PER_SLOT=50` |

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
| 2026-12-12 | §5 eklendi: sağlayıcı limitleri belgeden okundu, `*_RPM_PER_SLOT` ve `*_DAILY_PER_SLOT` varsayılanları buna göre kalibre edildi; günlük tavan anahtar parmak izine bağlandı. NVIDIA kredi satırı güncellendi. |
| 2026-12-08 | Gemini ikinci yuvası için kullanıcı tarafından iki anahtarda test edilen `gemini-3-flash-preview` seçildi. NVIDIA Ultra ve Lightning doğrulanan güçlü/hızlı adaylar olarak korundu. |
| 2026-12-02 | `*_MODEL_2` ile 2. yuva model ayrımı, opsiyonel `openrouter-1/2` (`:free`) desteği ve Exa/Tavily/Serper tabanlı `model="web"` eklendi |
| 2026-12-07 | İlk NVIDIA adayının (`llama-3.3-nemotron-super-49b-v1`) de HTTP 410 verdiği canlı rapor sonrası, kullanıcı tarafından kendi anahtarıyla doğrulanmış `nemotron-3-ultra-550b-a55b` ve `nemotron-3.5-lightning-30b-a3b` NVIDIA yuvalarına atandı. |
| 2026-12-01 | Dosya açıldı; dört modelin bağlam/çıktı sınırları resmî dokümandan doğrulandı, NVIDIA 4.096 tavanı koda işlendi, Gemini kimliği `gemini-3.8-flash` olarak kaydedildi |
| 2026-11-30 | Filo ilk kez dört sağlayıcı + ikişer hesap olarak kuruldu (`FREE_FLEET_ARASTIRMA_2026_11_30.md`) |
