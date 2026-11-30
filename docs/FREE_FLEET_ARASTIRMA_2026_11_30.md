# Bedava Provider Filosu — Araştırma + Plan (30 Kasım 2026)

> **Tek cümle:** Hedef sitenin sohbet yükü, tek OpenAI-uyumlu kapının arkasında
> birleşmiş **bedava API filosuna** taşınıyor. Hedef site yalnız **Agent** trafiğine
> kalıyor. Bu belge: 21 web taramasıyla doğrulanmış provider envanteri, kota
> matematiği, 2. hesap stratejisi ve yeni oturumda uygulanacak faz planıdır.
> Kod bu oturumda yazılmadı; uygulama yeni oturumda.

## 0. Terminoloji ve kararlar (kilitli)

| # | Karar | Kaynak |
|---|---|---|
| 1 | Siteye **"Arena" denmez**, **"hedef site"** denir | Operatör, 30 Kas 2026 |
| 2 | Hedef site **birincil olmaktan çıkıyor** (günde ~2 cURL, ~16 saat ayakta — yetmiyor) | Operatör, 30 Kas 2026 |
| 3 | Hedef site yalnız **Agent** trafiğine kalıyor (otonom); sohbet (`/v1/chat`, `/v1/ask`) filoya geçiyor | Operatör, 30 Kas 2026 |
| 4 | En güçlü provider'larda **2. hesaplar, farklı IP'den** açılacak | Operatör, 30 Kas 2026 |
| 5 | Dış kapı değişmiyor: tek istek (`/v1/chat/completions`) | Mimari karar |

## 1. Yöntem ve güven notu

- 21 hedefli web taraması (30 Kas 2026), sayfa yaşları denetlendi (Eki-Kas 2026
  ağırlıklı). Provider'lar **hızla değişiyor**: Mistral bedava API 5 Kas 2026'da
  öldü, HuggingFace free Eki 2026'da kalktı. **Her signup'da paneldeki güncel
  rakamı §8 checklist'ine işleyin.**
- "Doğrula" işareti = kaynaklar çelişiyor, hesap açarken panele bakılacak.
- Hız birimleri: RPM (istek/dk), RPD (istek/gün), TPM (token/dk), TPD (token/gün).
  "Model başına" notu kritik: Groq/SambaNova'da limitler model başına uygulanır,
  trafiği bölmek kotayı katlar.

## 2. A-liste: yinelenen (sürekli) bedava katmanlar — filonun belkemiği

| # | Provider | Hesap başına limit | Uyumluluk | Kayıt | Not |
|---|---|---|---|---|---|
| 1 | **Groq** | 30 RPM · **1.000 RPD · 8K TPM · 200K TPD, MODEL BAŞINA** (gpt-oss-120b/20b, Qwen3.x) | OpenAI ✅ | e-posta, kart yok | En hızlı. Limit **org-seviyesi**: aynı org'da ek anahtar işe yaramaz, **2. hesap (yeni org) işe yarar**. Llama'lar Enterprise'a taşınmış |
| 2 | **Gemini API (AI Studio)** | Google rakam yayınlamıyor; Eyl/Eki 2026 okumaları: Flash ~5 RPM/20 RPD, Flash-Lite ~15 RPM/500 RPD, Gemma 4 ~14.400; **proje başına**, garantisiz | Kısmi (ayrı adaptör; OpenAI-uyumlu uç iddiası doğrulanacak) | Google hesabı, kart yok | En güçlü bedava model. Free verisi **eğitime gider**. Kota **projeye** ait → aynı hesapta 2. proje denenebilir (§5) |
| 3 | **NVIDIA NIM** | ~40 RPM, **günlük tavan yayınlanmıyor** (pratikte en geniş havuz) | OpenAI ✅ (çoğu model) | Telefon no gerekli, kart yok | Büyük açık modeller büfesi. Lisans: prototip |
| 4 | **OpenRouter (`:free`)** | 20 RPM · **50 RPD** (tek seferlik $10 yüklemeyle 1.000 RPD) | OpenAI ✅ | e-posta, kart yok | Tek anahtar ~14-20 bedava model. İddia: "limitler global, **ek hesap işe yaramaz**" → doğrula |
| 5 | **Cloudflare Workers AI** | **10K nöron/gün** ≈ ~200-550K token/gün (modele göre: 120b ~200K, 20b ~550K) | OpenAI ✅ (`/ai/v1`) | e-posta, kart yok | 40 bedava model (gpt-oss, Llama 3.3 70B, Qwen). Hesap başına → 2. hesap katlar |
| 6 | **GitHub Models** | ~10-15 RPM · **~50 RPD** (yüksek katman modellerde) | OpenAI ✅ (`models.github.ai`) | GitHub + PAT (`models:read`) | GPT-4o/Claude/DeepSeek erişimi. Küçük ama **kaliteli cep**. Çoklu GH hesabı ToS-gri |
| 7 | **SambaNova** | 20 RPM · **20 RPD · 200K TPD, MODEL BAŞINA** (DeepSeek-V3, Llama-3.3-70B, gpt-oss-120b, gemma-4) | OpenAI ✅ | e-posta, kart yok | Günde 20 istek küçük ama **model başına** ve kaliteli |
| 8 | **Cohere Trial** | 20 RPM · **1.000 çağrı/AY** (~33/gün) | Kısmi (ayrı adaptör) | e-posta, kart yok | **Ticari olmayan**, prod dışı. RAG/embed/rerank bonusu |
| 9 | **Puter** | Free: **30 istek/10sn · 3 eşzamanlı**; günlük tavan yayınlanmıyor | OpenAI ✅ (`api.puter.com`, dashboard token) | Puter hesabı | **400+ model** (Claude/GPT/GLM/Llama/Qwen). User-Pays modeli; günlük davranış signup'da izlenecek |
| 10 | **Pollinations (legacy)** | Yayınlanmıyor; **anahtarsız** `text.pollinations.ai/openai`, gpt-oss-20b | OpenAI ✅ | **Yok** | SLA yok, model listesi oynak. **Son çare basamağı** |
| 11 | **Vercel AI Gateway** | **$5/ay yenilenen kredi**, alt model kümesi | OpenAI ✅ | Vercel hesabı (operatörde bağlantı var) | **İlk kredi alımında bedava kalıcı biter** — asla kart bağlanmayacak hesapla kullanılacak |

## 3. B-liste: tek-seferlik krediler / deneme havuzları (biter, ama toplanır)

| # | Provider | Havuz | Geçerlilik | Uyumluluk | Not |
|---|---|---|---|---|---|
| 1 | **Zhipu BigModel** | **20M token** yeni kullanıcı | 3 ay | OpenAI ✅ | **En büyük tek havuz.** Sunucular Çin'de (veri notu). ZCode 3M token/gün iddiası ayrıca doğrulanacak |
| 2 | **Qwen DashScope Intl (Singapur)** | 1M in + 1M out token, 90 gün **VEYA** $5/30 gün (kaynaklar çelişiyor → doğrula) | 90/30 gün | OpenAI ✅ | **ABD (Virginia) uçta free YOK** — Singapur ucu kullanılacak. 60 RPM iddiası |
| 3 | **Together AI** | **~$25** yeni hesap, kartsız iddiası (3'e 1 çoğunluk, en taze 13 Kas 26) | — | OpenAI ✅ | Tek muhalif "deneme yok, $15 min" diyor → **signup'da doğrula**. 68 bedava model iddiası |
| 4 | **MiniMax** | **¥15** deneme | — | OpenAI ✅ | M2.7 kodlamada güçlü. Kalıcı free yok |
| 5 | **SiliconFlow** | **$1-5** (kaynaklar çelişiyor) + bazı küçük modeller "sürekli bedava" iddiası (Qwen2.5-7B → doğrula) | — | OpenAI ✅ | Yeni hesap 1.000 RPM/40K TPM katmanı |
| 6 | **Moonshot CN** (`platform.moonshot.cn`) | **¥15** tek-seferlik iddiası | — | OpenAI ✅ | **Intl (`platform.kimi.ai`) free YOK.** CN kayıt engeli çıkabilir |
| 7 | **Cerebras** | $5 / 30 gün | 30 gün | OpenAI ✅ | **Kart doğrulaması istiyor** — engelse atla. Eskiden 1M token/gün yinelenendi, artık değil |
| 8 | **Fireworks** | $1 tek-seferlik (+600 RPM free iddiası, çelişkili → doğrula) | — | OpenAI ✅ | Mikro havuz |
| 9 | **Novita** | $0.50-1 | — | OpenAI ✅ | Mikro havuz, 60 RPM |
| 10 | **Alibaba Bailian** | Model başına 1M token iddiası (düzinelerce model) | 90 gün iddiası | OpenAI ✅ | CN kayıt/kimlik engeli olabilir. Düşük öncelik |
| 11 | **Tencent Cloud** | Detaysız, "1 yıl en uzun" iddiası | 1 yıl iddiası | ? | En son bakılacak |
| 12 | **Anthropic** | ~$5 yeni hesap (telefon doğrulamalı, kartsız) | — | **Ayrı adaptör** (Anthropic şeması) | Bölgesel değişir → doğrula. Frontier cep |

## 4. C-liste: elenenler (nedeniyle)

| Provider | Neden | Kanıt tazeliği |
|---|---|---|
| **HuggingFace Inference** | Free Eki/Kas 2026'da kalktı (free: $0, PRO $2 ile $9/ay) | 3 kaynak, Kas 26 |
| **Mistral API** | **5 Kas 2026'dan beri Free planda API yok** (Vibe/Studio yalnız; API=faturalı) | 3 kaynak + GitHub issue, Kas 26 |
| **xAI/Grok** | Free kredi yok, ön ödemeli | 2 kaynak, Kas 26 |
| **Chutes** | Free Şub 2026'da öldü | 2 kaynak |
| **Meta Llama API** | Yalnız ABD, davetli önizleme (TR erişemez) | Meta + 3. parti |
| **Kimi Intl** | Free yok ($1 min top-up) | Eyl 26 |
| **DeepInfra** | Kalıcı free yok | Eki 26 |
| **DeepSeek API** | Free yok (uygulama bedava, API ücretli) | Bilinen durum |
| **OpenAI API** | Yeni hesaplara otomatik kredi **yok** ($5 min ön ödeme). Eski $5/$15 rehberleri bayat | 2 kaynak, Eyl+Kas 26 |

## 5. Kota matematiği — "ortalama sınır" ne?

**Tipik provider profili:** ~20-30 RPM · ~50-1.000 RPD · ~200K TPD (yayınlayanlarda).

**Günlük yinelenen havuz (1'er hesap, ölçülebilenler):**

| Kaynak | İstek/gün | Token/gün |
|---|---|---|
| Groq (3 model × 1.000 RPD / 200K TPD) | ~3.000 | ~600K |
| Gemini (Flash 20 + Lite 500 RPD) | ~520 | ~500K-1M (istek boyuna bağlı) |
| NVIDIA NIM (40 RPM, tavansız) | ~2.000+ (muhafazakâr) | ~1M+ (tahmini) |
| OpenRouter :free | 50 | ~100K |
| Cloudflare (10K nöron) | ~300-500 | ~200-550K |
| GitHub Models | ~50 | ~100K |
| SambaNova (2 model × 20) | ~40 | ~400K |
| Cohere (1.000/ay) | ~33 | ~60K |
| Puter (30/10sn, tavansız) | ~1.000+ (tahmini) | ~500K+ (tahmini) |
| Pollinations (tavansız) | ? | ? |
| Vercel ($5/ay) | ~100/gün eşdeğeri | ~50K/gün eşdeğeri |
| **TOPLAM (tahmini)** | **~7.000+ istek/gün** | **~3.5-4M token/gün** |

**Tek-seferlik havuz (birikimli):** Zhipu 20M + Qwen 2M + Together ~$25 (~5-10M token eşdeğeri)
+ MiniMax ¥15 (~2-3M) + SiliconFlow ~$1-5 + diğerleri ≈ **30M+ token** (aylara yayılır).

**2. hesaplarla (Groq + NVIDIA + CF + Gemini-2.proje):** yinelenen havuz kabaca **×1.5-2**
→ ~10-14K istek/gün, ~6-8M token/gün.

**Yorum:** Hedef sitenin "~16 saat ayakta, kotasız-ama-ölümlü" profiline karşı filo
"kotalı-ama-ölümsüz". Normal-sohbet yükü için fazlasıyla yeter; ağır yükte kota
matematiği izlenecek (§7 metrikler).

## 6. 2. hesap + farklı IP stratejisi

**Nerede İŞE YARAR (öncelik sırası):**
1. **Groq** — limit org-seviyesi → yeni hesap (yeni org) = tam yeni kota. **En değerli 2. hesap.**
2. **NVIDIA NIM** — hesap başına (telefon no gerekir).
3. **Cloudflare** — hesap başına (yalnız e-posta).
4. **Gemini** — kota **projeye** ait → aynı Google hesabında 2. proje denenir (hesap açmaktan kolay); olmazsa 2. Google hesabı.

**Nerede YARAMAZ / GEREKSİZ:** OpenRouter (limitler global iddiası), Pollinations
(anonim), Vercel (ekip başına $5), GitHub (çoklu hesap ToS-gri), tek-seferlikler
(2. hesap = ToS riski, değmez).

**Farklı IP'nin gerçek anlamı (dürüst not):** Kullanım trafiği hep Render IP'sinden
çıkacağı için farklı IP **kotayı katlamaz**; yalnız **kayıt/aktivite aşamasındaki**
toplu-ban riskini azaltır. Pratik: 1. hesaplar ev IP'si, 2. hesaplar mobil veri
(hotspot) ile açılır; sonrasında anahtarlar Render env'inde durur.

**Riskler:** Telefon doğrulama (NVIDIA, Anthropic, bazıları Google), ToS "kota
çevrimi" maddeleri (ban = anahtar ölümü; filo bunu tolere eder — ölü provider
sıradan düşer), kart isteyenler (Cerebras — atlanabilir).

## 7. Mimari plan (yeni oturumda uygulanacak)

**Değişmezler:** Dış kapı (`/v1/chat/completions`, `/v1/ask`) aynı kalır. Hedef site
kodu yalnız açık Agent trafiği için durur; normal API, `/v1/ask`, Telegram,
otopilot Max ve keepalive filosunda provider veya fallback değildir. Sıra, devre
kesici, metrik ve Telegram altyapısı yeniden kullanılır.

- **Faz 0 — Anahtar avı (kodsuz):** A-listesi hesapları + §6'daki 2. hesaplar
  açılır; paneldeki **gerçek limitler** bu belgenin §2 tablosuna işlenir; §8
  checklist'i kapatılır.
- **Faz 1 — Filo iskeleti (1 oturum):** `app/providers/` paketi:
  `BaseProvider` (`chat()`, `stream()`, hata eşleme) +
  `OpenAICompatProvider` (base_url+key+model — Groq/NVIDIA/CF/OR/SambaNova/GitHub/
  Puter/Pollinations/Vercel/Together/SiliconFlow/Qwen/MiniMax hepsi bu sınıfla!) +
  `GeminiProvider` (ayrı adaptör; OpenAI-uyumlu uç doğrulanırsa o da compat olur) +
  `FleetRouter` (sıralı failover: 429/401/5xx → sıradaki provider) +
  `PROVIDER_ORDER` env; hedef-site fallback yok. MockTransport'lı testler. Deploy.
  **Çıktı: ilk kez "ölümsüz" sistem.**
- **Faz 2 — Kota farkındalığı (1-2 oturum):** Provider başına günlük sayaç +
  RPM sınırlayıcı + `Retry-After`'a uyma; model eşleme (`model=fleet` → en iyi
  müsait; `model=groq/...` açık seçim); `/v1/models` sanal modelleri; provider
  metrikleri; Telegram `/saglayicilar`.
- **Faz 3 — Otonom geçiş:** Otonom Max → filo (`MaxBridge` provider anahtarlı);
  hedef site **yalnız Agent** trafiği alır → hacim düşer → cURL ömrü uzar
  (beklenti: günlük yenileme tarih olur). Hedef site slot'ları yedekte durur.

## 8. Signup-doğrulama checklist'i (Faz 0'da kapatılacak)

- [ ] Together $25 gerçekten var mı? (muhalif kaynak var)
- [ ] SiliconFlow $1 mi $5 mi? Küçük modeller sürekli bedava mı?
- [ ] Qwen: $5/30g mü 2M-token/90g mü? (Singapur ucu!)
- [ ] Gemini: AI Studio'da proje kotası ekranı (Flash / Lite / Gemma rakamları)
- [ ] OpenRouter: "ek hesap işe yaramaz" iddiası doğru mu?
- [ ] Puter: günlük pratik tavan kaç istek? (yayınlanmıyor)
- [ ] Fireworks 600 RPM free gerçek mi? MiniMax ¥15? Anthropic $5 TR'de var mı?
- [ ] Moonshot CN ¥15 + kayıt engeli? Alibaba/Tencent düşük öncelikle bakıldı mı?
- [ ] Vercel: $5 kredinin model alt kümesi hangileri?

## 9. Kararlar (30 Kas 2026, ask ile alındı — bağlayıcı)

1. **Hedef site rolü → yalnız Agent.** Sohbet yükü tamamen filoya; hedef sitede otonom Max bile yok.
2. **2. hesaplar → güç üçlüsü: Groq + NVIDIA + Cloudflare.** Farklı IP'den (ev + mobil veri) açılacak; Gemini 2. proje bu etapta yok.
3. **Sıralama önceliği → kota dengesi.** Güvenilirlik/kalite değil; gün içine yayılım, hiçbiri erken bitmeyecek.
4. **Faz 1 seti → çekirdek 3: Groq + NVIDIA + Cloudflare.** Hepsi OpenAI-uyumlu, tek adaptör. OpenRouter/GitHub/SambaNova/Puter/Vercel/Pollinations Faz 1 dışında, genişleme adayı.

## 10. Kaynakça (tümü 30 Kas 2026'da tarandı)

**Karşılaştırmalar:** [openrouter.ai/blog](https://openrouter.ai/blog/tutorials/free-llm-apis-compared/) (24 Eyl 26) ·
[dev.to/unicodefawn](https://dev.to/unicodefawn/free-llm-api-tiers-in-2026-the-actual-rate-limits-and-why-they-keep-changing-32d6) (10 Eki 26) ·
[agentpedia.codes](https://agentpedia.codes/blog/best-free-llm-apis-2026) (28 Kas 26) ·
[costbench.com](https://costbench.com/best/best-llm-api-with-free-tier/) (16 Ağu 26) ·
[free-llm.com](https://free-llm.com/guides/best-free-llm-apis-2026) (23 Kas 26) ·
[iadecider.com](https://iadecider.com/articles/free-ai-api-tiers-index-2026) (8 Eki 26)

**Gemini:** [aifreeapi.com free-tier](https://www.aifreeapi.com/en/posts/google-gemini-api-free-tier) (11 Kas 26) ·
[aifreeapi.com rate-limits](https://www.aifreeapi.com/en/posts/gemini-api-rate-limits-per-tier) (15 Kas 26) ·
[tokenmix.ai](https://tokenmix.ai/blog/gemini-api-free-tier-limits) (29 Nis 26, bayat rakamlar içerir) ·
[publicapis.io](https://publicapis.io/blog/is-gemini-api-free-lwle) (6 Kas 26) ·
[precisionaiacademy.com](https://precisionaiacademy.com/blog/news-2026-04-13-5) (13 Nis 26, OAuth/anahtar ayrımı)

**Groq:** [benchlm.ai](https://benchlm.ai/free-tier/groq) (23 Kas 26) ·
[byoklist.com](https://byoklist.com/guides/groq-api-key) (29 Eki 26) ·
[tokenmix.ai](https://tokenmix.ai/blog/groq-api-pricing) (29 Nis 26, kısmen bayat) ·
[layer3labs.io](https://www.layer3labs.io/guides/groq-pricing) (10 Eki 26)

**GitHub Models:** [getfreeai.net](https://getfreeai.net/en/services/api/github-models/) (28 Oca 26) ·
[zenvanriel.com](https://zenvanriel.com/ai-engineer-blog/how-to-use-github-models-free-ai-prototyping-guide/) ·
[freeaiapi.org](https://freeaiapi.org/articles/github-models-api-key-guide) (22 Tem 26)

**Mistral (ÖLÜ):** [agentdeals.dev/vendor](https://agentdeals.dev/vendor/mistral-ai) (23 Kas 26) ·
[agentdeals.dev/pricing](https://agentdeals.dev/mistral-api-pricing-2026) ·
[GitHub issue #104](https://github.com/SnarfNL/HA_MistralAI/issues/104) (22 Kas 26).
Bayat "Experiment 1B" rehberleri: [getaitools.dev](https://getaitools.dev/service/mistral-api) ·
[free-model.com](https://www.free-model.com/providers/mistral-ai/)

**HuggingFace (ÖLÜ):** [klymentiev.com](https://klymentiev.com/blog/huggingface-inference-api) (27 Kas 26) ·
[freeapihub.com](https://freeapihub.com/blog/hugging-face-api-tutorial-free-ai-models) (11 Kas 26) ·
[picassoia.com](https://blog.picassoia.com/hugging-face-inference-api-free-tier-limits-and-pricing) (8 Eki 26)

**Pollinations:** [mvalentsev.github.io](https://mvalentsev.github.io/awesome-free-ai-coding/providers/pollinations/) (16 Kas 26) ·
[github.com/pollinations](https://github.com/pollinations/pollinations) (18 Kas 26)

**Vercel:** [costbench.com](https://costbench.com/software/llm-api-providers/vercel-ai-gateway/) (27 Eyl 26) ·
[continuumcode.ai](https://continuumcode.ai/guides/vercel-ai-gateway/) (19 Ağu 26)

**SambaNova:** [xyzs996.github.io](https://xyzs996.github.io/free-llm-api/provider/sambanova.html) (22 Ağu 26) ·
[freeaidevtools.com](https://freeaidevtools.com/free/llm-apis/sambanova) (29 Eki 26) ·
[beri.net](https://www.beri.net/tools/sambanova)

**Zhipu:** [avenchat.com](https://avenchat.com/blog/glm-5.2-pricing) (22 Haz 26) ·
[theawesomeprogrammer.com](https://www.theawesomeprogrammer.com/2026/06/china-just-dropped-20m-free-ai-tokens.html) ·
[aifreeplan.com](https://aifreeplan.com/en/guides/free-ai-api-tokens-2026)

**SiliconFlow:** [yangmao.ai/providers](https://yangmao.ai/en/providers/siliconflow/) ·
[dev.to/gretavolkov](https://dev.to/gretavolkov/siliconflow-api-review-2026-setup-models-and-real-pricing-1gdo) (7 Eki 26) ·
[yangmao.ai/deals](https://yangmao.ai/en/deals/siliconflow-new-user-5-usd-credits-2026-06-06/)

**Cloudflare:** [itsfree.ai](https://itsfree.ai/provider/cloudflare-workers-ai/) ·
[agentdeals.dev](https://agentdeals.dev/vendor/cloudflare-workers-ai) (20 Kas 26) ·
[getfreeai.net](https://getfreeai.net/en/services/api/cloudflare-workers-ai/) (28 Oca 26)

**Puter:** [developer.puter.com](https://developer.puter.com/tutorials/free-unlimited-ai-api/) (23 Kas 26) ·
[docs.puter.com](https://docs.puter.com/rate-limits-and-quotas/) ·
[developer.puter.com/claude](https://developer.puter.com/tutorials/access-claude-using-openai-compatible-api/) (11 Haz 26)

**Llama API (TR-dışı):** [ai.meta.com](https://ai.meta.com/blog/llamacon-llama-news/) ·
[developers.meta.com](https://developers.meta.com/ai/)

**Qwen:** [wavespeed.ai](https://wavespeed.ai/blog/posts/qwen3-5-omni-api-pricing-2026/) (2 Nis 26) ·
[aiscopehub.com](https://aiscopehub.com/insights/qwen-international-guide-2026) (17 Haz 26) ·
[free-llm.com/provider](https://free-llm.com/provider/qwen-alibaba)

**MiniMax:** [apidog.com](https://apidog.com/blog/how-to-use-minimax-m2-7-free/) (19 Mar 26) ·
[yangmao.ai](https://yangmao.ai/en/providers/minimax/free-api/) (24 Haz 26) ·
[skywork.ai](https://skywork.ai/skypage/en/minimax-pricing-cost-guide/2061779657734148096)

**Chutes (ÖLÜ):** [tokenmix.ai](https://tokenmix.ai/blog/chutes-ai-api-keys-access-pricing-2026) (29 Nis 26) ·
[abittensorjourney.com](https://www.abittensorjourney.com/p/the-anti-chatgpt-stack) (21 May 26) ·
[ownyourmind.ai](https://ownyourmind.ai/tokenomics/chutes-bittensor-revenue-machine/) (17 Ağu 26)

**Anthropic/OpenAI kredileri:** [getaiperks.com/anthropic](https://www.getaiperks.com/en/ai/free-anthropic-api-key) (26 Nis 26) ·
[getaiperks.com/blogs](https://www.getaiperks.com/en/blogs/27-ai-api-free-tier-credits-2026) (19 Şub 26) ·
[freeainews.com](https://freeainews.com/news/openai-free-tier-developers-2026/) (22 Ağu 26) ·
[respan.ai](https://www.respan.ai/articles/openai-api-credits) (18 Kas 26) ·
[klymentiev.com/openai](https://klymentiev.com/blog/openai-free-credits) (11 Eyl 26)

**Moonshot:** [morphllm.com](https://www.morphllm.com/kimi-api) (28 Eyl 26) ·
[theindependentai.com](https://theindependentai.com/news/2026-11-27/kimi-free-api-credits-research) (27 Kas 26) ·
[bybit.com](https://www.bybit.com/en/wiki/article/kimi-api-pricing-2026-plans-cost-guide/)

**Together:** [getaiperks.com](https://www.getaiperks.com/en/ai/together-ai-free-credits-2026) (8 May 26) ·
[pricepertoken.com](https://pricepertoken.com/endpoints/together/free) (muhalif) ·
[cloudzero.com](https://www.cloudzero.com/blog/together-ai-pricing/) (13 Kas 26)

**Fireworks/Novita:** [blog.technoa5bar.com](https://blog.technoa5bar.com/2026/10/11-cheapest-ai-api-platforms.html) (4 Eki 26) ·
[yangmao.ai/compare](https://yangmao.ai/en/compare/fireworks-vs-novita/) ·
[dev.to/sh20raj](https://dev.to/sh20raj/the-2026-founders-guide-to-free-aiapi-credits-1kaf) (27 May 26)

**xAI (ÖLÜ):** [aitoolsrecap.com](https://aitoolsrecap.com/Blog/how-to-get-free-grok-api-key-2026-step-by-step) (22 Nis 26, bayat) ·
[aifreeapi.com](https://www.aifreeapi.com/en/posts/xai-grok-api-pricing) (14 Kas 26) ·
[freakyjolly.com](https://freakyjolly.com/how-to-get-grok-api-key/) (16 Kas 26)
