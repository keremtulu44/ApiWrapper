# Ücretsiz filo — 30 Kasım 2026 doğrulama kaydı

Bu kayıt anahtar/model seçmeden önceki resmî kaynak denetimidir. Limitler dinamik
olduğu için uygulama model kimliğini hard-code etmez; operatör panelde gerçekten
görünen modeli env'e yazar ve `scripts/verify_fleet.py` ile sınar.

## Groq

- Resmî cookbook: https://github.com/groq/groq-api-cookbook
  (denetlenen commit `b760ed85c2cdda698c03c57b9885e1e19cd1069b`).
- Key oluşturma: https://console.groq.com/keys
- OpenAI uyumlu base: `https://api.groq.com/openai/v1`.
- Ücretsiz plan limitleri modele göre değişir ve konsol rate-limit sayfasında
  hesaba özgü gösterilir; doğrulanmamış sabit sayı/model belgeye yazılmadı.
- Gerekli env: `GROQ_API_KEY`, `GROQ_MODEL`; ikinci hesap için
  `GROQ_API_KEY_2`.

## NVIDIA API Catalog

- Resmî örnekler: https://github.com/NVIDIA/GenerativeAIExamples
  (denetlenen commit `203b0de48d1142124842d56d4b40f3733888f5ee`).
- Katalog ve Get API Key: https://build.nvidia.com/
- OpenAI uyumlu base: `https://integrate.api.nvidia.com/v1`; key biçimi
  resmî örneklerde `nvapi-...`.
- Model erişimi ve ücretsiz kredi/limit katalog hesabına göre değişebilir; bu
  yüzden model panelden kopyalanır ve canlı probe zorunludur.
- Env: `NVIDIA_API_KEY`, `NVIDIA_MODEL`, ikinci hesap için
  `NVIDIA_API_KEY_2`.

## Cloudflare Workers AI

- Resmî docs kaynağı: https://github.com/cloudflare/cloudflare-docs
  (denetlenen commit `d7b3c7eb4e3ab034a05a5da79c769423f3fcb1bd`).
- REST kurulum:
  https://developers.cloudflare.com/workers-ai/get-started/rest-api/
- OpenAI uyumluluk:
  https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/
- Fiyat/kota: https://developers.cloudflare.com/workers-ai/platform/pricing/
- Limitler: https://developers.cloudflare.com/workers-ai/platform/limits/
- Hatalar: https://developers.cloudflare.com/workers-ai/platform/errors/
- Doğrulanan free allocation: günde 10.000 neuron, 00:00 UTC sıfırlama.
  Varsayılan text-generation sınırı, ücret gerektiren istisna modeller dışında
  300 req/min. Kota bitişi HTTP 429 / Cloudflare code 3036.
- Base: `https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1`.
  Token Workers AI Read+Edit ve aynı hesabın Account ID'si gerekir.
- Env: `CLOUDFLARE_API_KEY`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_MODEL`;
  ikinci hesap için `_2` key ve account ID.

## Google Gemini Developer API

- API key oluşturma: https://aistudio.google.com/app/apikey
- OpenAI uyumluluk belgesi:
  https://ai.google.dev/gemini-api/docs/openai
- OpenAI uyumlu base: `https://generativelanguage.googleapis.com/v1beta/openai`.
- Ücretsiz katmandaki model erişimi ve RPM/TPM/RPD sınırları model ve Google
  Cloud projesine göre değişebilir; AI Studio'daki aktif proje limitleri esas
  alınır. Aynı projede oluşturulan iki API key bağımsız kota sayılmaz.
- Env: `GEMINI_API_KEY`, `GEMINI_MODEL`; ikinci bağımsız hesap/proje için
  `GEMINI_API_KEY_2`.
- Ücretsiz katmanın veri kullanımı şartları, hassas veri gönderilmeden önce Google
  AI Studio koşullarından ayrıca değerlendirilmelidir.

## Dengeli model seçimi

| Sağlayıcı | Seçim | Rol | Ortak uyumluluk |
|---|---|---|---|
| Groq | `openai/gpt-oss-120b` | Güçlü reasoning ve çok hızlı çıkarım | OpenAI chat/SSE, yaklaşık 128K sınıfı bağlam |
| NVIDIA | `meta/llama-3.3-70b-instruct` | Kararlı genel sohbet, talimat ve kod | OpenAI chat/SSE, reasoning-özel parametre gerektirmez |
| Cloudflare | `@cf/zai-org/glm-4.7-flash` | Kota verimli çok dilli hızlı model | 131.072 bağlam, streaming ve tool calling |
| Gemini | `gemini-2.5-flash` | Uzun bağlam ve güçlü genel/multimodal aile | OpenAI uyumlu chat; bu servis metin yolunu kullanır |

Cloudflare'ın 30 Kasım 2026 resmî model kataloğu GLM-4.7-Flash için 131.072
bağlam, 100+ dil, multi-turn tool calling ve fiyat tablosunda milyon input başına
5.500, output başına 36.400 neuron bildiriyor. Bu, 10.000 neuron/gün ücretsiz
havuzunda Llama 3.3 70B fast'ten (26.668 / 204.805 neuron) belirgin şekilde daha
verimli olduğu için Cloudflare seçimi olarak GLM kullanıldı.

Model erişimi hesap panelinde değişebileceğinden deploy öncesi tam kimlik panelde
aranmalı; `model_not_found` alınırsa sağlayıcının güncel eşdeğeri seçilmelidir.
Dört sağlayıcının kesişim kümesini güvenli tutmak için çıktı 8.192 token ile
sınırlandı. Yerel RPM tavanları sırasıyla Groq 10, NVIDIA 5, Cloudflare 10,
Gemini 5'tir; bunlar resmî kota iddiası değil, canlı hesaba özel panel limiti
ölçülene kadar koruyucu başlangıç değerleridir.

## 2026-12-07 canlı `/testapi` düzeltmesi

Bu tarihli bot çıktısında NVIDIA `meta/llama-3.3-70b-instruct` ve
`deepseek-ai/deepseek-v4-flash` HTTP 410, Gemini `gemini-2.5-flash` HTTP 404
verdi. Bu nedenle kod/env örneklerinin güncel seçimleri NVIDIA'da
`nvidia/llama-3.3-nemotron-super-49b-v1`, Gemini'de
`gemini-3.5-flash-lite` oldu. Gemini-2 yuvasındaki canlı başarı bu Gemini
kimliğini destekliyor. NVIDIA kimliği resmi NVIDIA örneklerinde bulunuyor ancak
kullanıcının NVIDIA anahtarıyla erişim bu checkout'tan doğrulanamadı; botta
deploy sonrası `/testapi` ile mutlaka sınanmalı. Bu bölüm, yukarıdaki 30 Kasım
araştırma tablosunun tarihsel snapshot niteliğini değiştirmez.

## Kod kararları

- Dört sağlayıcının her birinden iki hesap/proje anahtarıyla sekiz bağımsız yuva.
- Provider panel limitleri eşit veya sabit varsayılmadı; varsayılan yerel sınır
  yuva başına 20 RPM'dir (`FLEET_RPM_PER_SLOT`). Bu, kesin sağlayıcı kotası
  iddiası değil güvenlik payıdır.
- 429 `Retry-After`, auth cooldown, pre-output failover ve UTC günlük sayaç kodda
  uygulanır. Cloudflare 10.000 neuron harcaması response'lardan güvenilir şekilde
  hesaplanamadığı için uydurma neuron sayacı tutulmaz; 429 ve panel esas alınır.
- Üçüncü taraf provider veya paylaşılmış proxy eklenmedi; anahtarların her biri
  kullanıcının kendi resmî hesabına aittir.
