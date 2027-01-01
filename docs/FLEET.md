# Ücretsiz Sağlayıcı Filosu

Normal OpenAI API, `/v1/ask` ve Telegram yalnız ücretsiz API filosuna gider.
Hedef web-site oturumu, cURL ve reCAPTCHA yolu bu sürümde **tamamen kaldırıldı**;
ikinci bir yedek yol yoktur.

## Sıra ve yuvalar

Varsayılan sıra:

```env
PROVIDER_ORDER=groq-1,nvidia-1,cloudflare-1,gemini-1,groq-2,nvidia-2,cloudflare-2,gemini-2,zai-1,requesty-1,zai-2,cohere-1,requesty-2,kilo-1,pollinations-1
```

Bu liste `app/core/config.py` içindeki `DEFAULT_PROVIDER_ORDER` ile birebir aynıdır ve
**boş bırakılırsa** zaten bu varsayılan kullanılır (`PROVIDER_ORDER=` boş = "ayarlanmamış",
"hiç yuva istemiyorum" değil; trafiği kapatmanın doğru yolu `FLEET_ENABLED=false`).

Panelde 2026-12 öncesinden kalma çıplak adlar (`PROVIDER_ORDER=groq,nvidia`) durabilir:
bunlar artık otomatik olarak birinci yuvaya çevrilir (`groq` → `groq-1`, `groq 2` →
`groq-2`). Karşılığı olmayan ad **sessizce elenmez**: `fleet_provider_order_ignored`
uyarısı loglanır, `/v1/admin/config` içinde `provider_order_ignored` olarak görünür ve
tüm yuvalar düşüyorsa `/readyz` `fleet_provider_order_excludes_all` der. Mükerrer adlar
tek kez sayılır (önceden aynı yuva round-robin'de iki ağırlıklıydı).

Her yuva ayrı hesap/API anahtarıdır. İstek başlangıcı yuvalar arasında round-robin
döner. `401/403` 300 saniye, diğer geçici hata en az 30 saniye; `429` varsa
`Retry-After` kadar cooldown uygular (uç yükü `1305` hariç — aşağıdaki 429 tablosu).
Failover yalnız istemciye ilk görünür metin gitmeden yapılır; kısmi iki yanıt asla
birleştirilmez. Tüm yuvalar beklemedeyse 503 ve en erken tekrar süresi döner.
`FLEET_MAX_ATTEMPTS_PER_REQUEST=0` **sınırsız** demektir; sıfır "hiç deneme" olarak
yorumlanmıyordu, o değeri giren bir kurulumda her istek 503 alırdı.

`FLEET_RPM_PER_SLOT=20`, sağlayıcıların modele ve hesap türüne göre değişen canlı
limitleri panelden doğrulanana dek muhafazakâr süreç-içi sınırdır. Günlük sayaçlar
00:00 UTC'de sıfırlanır. `/v1/admin/providers`, Telegram `/saglayicilar` ve
metrikler yuva durumunu gösterir. Sayaç/cooldown bellektedir; tek Uvicorn worker
kullanılması bu nedenle kasıtlıdır.

## Ortam değişkenleri

```env
FLEET_ENABLED=true
GROQ_API_KEY=...
GROQ_API_KEY_2=...
NVIDIA_API_KEY=...
NVIDIA_API_KEY_2=...
CLOUDFLARE_API_KEY=...
CLOUDFLARE_ACCOUNT_ID=...
CLOUDFLARE_API_KEY_2=...
CLOUDFLARE_ACCOUNT_ID_2=...
GEMINI_API_KEY=...
GEMINI_API_KEY_2=...
# 2027-01 genişlemesi (hepsi kartsız alınabilir):
ZAI_API_KEY=...
ZAI_API_KEY_2=...
REQUESTY_API_KEY=...
REQUESTY_API_KEY_2=...
COHERE_API_KEY=...
# Anahtarsız da çalışan yuvalar (200 istek/saat, IP başına):
KILO_API_KEY=
POLLINATIONS_API_KEY=
FLEET_ALLOW_ANONYMOUS_SLOTS=false
# Geçici uç yükü (Z.ai 1305) davranışı — bkz. "429 iki ayrı şeydir" bölümü:
FLEET_BUSY_RETRY=1
FLEET_SLOT_CONCURRENCY=zai-1=1,zai-2=1
```

Model adları ortam değişkeni **değildir**; tek kaynak `app/core/config.py`:

| Sağlayıcı | 1. yuva | 2. yuva |
|---|---|---|
| Groq | `qwen/qwen3.8-27b` | `openai/gpt-oss-20b` |
| NVIDIA | `nvidia/nemotron-3.5-super-vl-120b-a12b` | `nvidia/nemotron-3-ultra-550b-a55b` |
| Cloudflare | `@cf/zai-org/glm-4.7-flash` | `@cf/meta/llama-3.3-70b-instruct-fp8-fast` |
| Gemini | `gemini-helium` | `gemini-3.5-flash-lite` |
| OpenRouter (opsiyonel) | `nvidia/nemotron-3.5-super-vl:free` | `nvidia/nemotron-3-ultra-550b-a55b:free` |
| Z.ai (2027-01) | `glm-4.5-flash` | `glm-4.6v-flash` (görsel) |
| Requesty (2027-01) | `google/gemma-4-31b-it` (görsel) | `nvidia/nemotron-3.5-lightning-30b-a3b` |
| Cohere (2027-01, tek yuva) | `command-a-03-2025` | — |
| Kilo (2027-01, anahtarsız olabilir) | `nvidia/nemotron-3.5-super-vl:free` | — |
| Pollinations (2027-01, anahtarsız) | `openai` | — |

Panelde kalmış bir `*_MODEL` / `*_MODEL_2` değeri okunmaz; açılışta adı
`model_env_ignored` uyarısıyla loglanır ve silinebilir. Seçim gerekçeleri, sınırlar
ve canlı doğrulama durumu: [`MODELS.md`](MODELS.md).

`PROVIDER_ORDER` hâlâ ortamdan okunur ve kod varsayılanını ezer; o bir **izin
listesidir**: listelenmeyen yuva normal trafiğe katılmaz (istisna `auto_attach`
bayraklı OpenRouter yuvaları). `POST /v1/admin/providers/test` ve
`scripts/verify_fleet.py --all` bundan bağımsız olarak **tüm** yuvaları dener.
Sıra katı ana/yedek değil, round-robin ve görev profillerine göre tercih sırasıdır.

Yuvaların tek kaynağı `app/providers/__init__.py: FLEET_SLOTS`; `PROVIDER_SLOTS`
kaç yuva olduğunu, `VISION_SLOTS` hangi yuvaların **canlı doğrulanmış** görsel
trafik aldığını söyler. Yeni sağlayıcı eklemek = `Settings`a alanlar + bir satır.

Canlı haber/durum araması (`model="web"` ve Telegram `/web <soru>`):

```env
EXA_API_KEY=...
EXA_API_KEY_2=...
TAVILY_API_KEY=...
TAVILY_API_KEY_2=...
SERPER_API_KEY=...
```

Dış sistem `/v1/ask` kota/karakter koruması (varsayılan `0` = kapalı):

```env
ASK_DAILY_LIMIT=15
ASK_MAX_PROMPT_CHARS=7500
ASK_MAX_OUTPUT_TOKENS=1500
```

Ek yetenekler:
- Görev-bazlı sanal modeller (`config/models.yaml`): `fleet` (dengeli), `web` (canlı arama), `fast` (`/hizli`), `deep` (`/derin`), `code` (`/kod`), `vision` (multimodal `image_url` / Telegram fotoğraf analizi).
- `POST /v1/audio/transcriptions`: Groq Whisper (`whisper-large-v3-turbo`, `groq-1` → `groq-2` failover); Telegram sesli notları otomatik yazıya dökülüp özetlenir.
- Telegram komuta merkezi: `/depo` canlı komuta kartı (inline butonlar), son 6 tur kayan sohbet hafızası (`/yeni` ile sıfırlama), `/kisalt`, `/cevir`, `/hizli`, `/derin`, `/kod`, `/oku <url>`, `/not`, `/takip`, `/web`, `/kullanim`, fotoğraf ve `.txt/.log/.md/.csv` analizi.
- Kalıcılık: `/v1/ask` günlük kotası (`ask_budget.json`), `/takip` (`briefings.json`), `/not` (`notes.json`) ve sağlayıcı günlük kotası (`fleet_quota.json`) `STATE_DIR` altına yazılır. `STATE_DIR` boş bırakılırsa `/tmp/apiwrapper-state` kullanılır — o da süreçle birlikte gider, gerçek kalıcılık için Render'da disk bağlayın.

Ortak 8.192 çıktı-token ve 240.000 karakter prompt zarfı, model sınırı
farklarının failover sırasında 400 üretmesini önler. Sağlayıcı kendi tavanını
daha düşük tutuyorsa (NVIDIA NIM: `max_tokens` 1..4096) gerçek tavan ikisinin
küçüğüdür — `output_cap()`. Model kimlikleri, bağlam/çıktı sınırları ve ücretsiz
katman kotaları: [`MODELS.md`](MODELS.md) §5.

## Kapasite, kota ve eşzamanlılık

Filo yalnız "hangi sağlayıcı ayakta" sorusunu değil, "kota kaldı mı" sorusunu da
yanıtlar. Üç ayrı fren vardır ve üçü de env ile ayarlanır:

| Ayar | Ne yapar | Varsayılan |
|---|---|---|
| `<SAĞLAYICI>_RPM_PER_SLOT` | Yuva başına **dakikalık** istek tavanı (kayan 60 sn pencere) | Groq 20 · NVIDIA 20 · Cloudflare 10 · Gemini 10 · OpenRouter 15 |
| `<SAĞLAYICI>_DAILY_PER_SLOT` | **Anahtar** başına günlük istek tavanı (0 = tavan yok) | Groq 1000 · NVIDIA 0 · Cloudflare 0 · Gemini 500 · OpenRouter 50 |
| `FLEET_CONCURRENCY_PER_SLOT` | Aynı yuvaya eşzamanlı akış tavanı (0 = sınırsız) | 3 |
| `FLEET_MAX_ATTEMPTS_PER_REQUEST` | Tek istemci isteği için en fazla sağlayıcı/model denemesi | 6 |

Dakikalık tavan aşılınca yuva kısa süre cooldown'a girer ve sıradaki yuva denenir.
Günlük tavan dolduğunda yuva **gün bitene kadar** atlanır. Tüm yuvalar günlük
tavandaysa API `502` değil **`429`** döner ve `retry-after` başlığı UTC gece
yarısına kalan saniyeyi verir — istemci "birazdan tekrar dene" diye boşuna
dönmez.

Sayılar anahtar başına tutulur, yuva adına göre değil: iki yuva aynı API
anahtarını paylaşıyorsa sağlayıcı da tek kota uygular. Bu yüzden defter anahtarın
SHA-256 parmak izini (`k_1a2b3c4d5e6f`) kullanır; **dosyada ham anahtar yoktur**.
Defter `STATE_DIR/fleet_quota.json` dosyasına atomik yazılır. `STATE_DIR` boşsa
kod `/tmp/apiwrapper-state` kullanır: Render free planı uyuduğunda `/tmp` de
gider, yani **gerçek** kalıcılık için disk bağlı bir yol gerekir; `/tmp` en azından
uyanış/uyku döngüsü içindeki restart'larda sayacı korur.

**Deneme bütçesi neden gerekli?** Katalog 26 model içeriyor. Bütçe olmadan,
tüm yuvalar bozukken **tek** istemci isteği 26 upstream çağrısı yapıyordu (canlı
denemede ölçüldü): dakikalık kota tek istekte tükeniyor, istemci yine cevap
alamıyordu. Artık istek en fazla `FLEET_MAX_ATTEMPTS_PER_REQUEST` deneme yapar.
Aynı denemede **boş akış** (HTTP 200 + görünür metin yok) dönen yuva bugünkü
sayacına yazar; `3` boş akıştan sonra o yuva gün içinde bir daha denenmez
(`quarantined` alanı panelde görünür). Reasoning modeli `max_tokens` ile
kesildiğinde tipik olan bu durum, aksi hâlde her istekte tekrar tekrar
deneniyordu.

**Hata kodu seçimi:** hiçbir yuva cevap veremediğinde dönen kod, hatanın
türüne bağlıdır. Sağlayıcılar bizi **reddettiyse** (401/403/404/429 — hepsi
cooldown'da veya günlük tavanda) cevap `429` + `retry-after` olur: istemci ne
zaman tekrar deneyeceğini bilir. Altyapı gerçekten arızalıysa (5xx veya ağ
hatası) `502` döner. Böylece "kota dolu" ile "sağlayıcı çöktü" ayrılır.

Bağlantı yönetimi: tüm yuvalar tek `httpx.AsyncClient` havuzunu paylaşır
(`FLEET_MAX_CONNECTIONS=32`, `FLEET_MAX_KEEPALIVE_CONNECTIONS=16`). Zaman aşımı
istek başına verildiği için yuvalar farklı `timeout` ile aynı havuzu kullanabilir;
havuzu kapanışta router kapatır.

Panelde görünenler: `GET /v1/admin/providers` yanıtındaki her yuva için
`daily_used`, `daily_cap`, `daily_remaining`, `daily_exhausted`,
`daily_reset_in_seconds`, `concurrency_limit` alanları; ayrıca `/metrics`
üzerinde `apiwrapper_fleet_daily_attempts` ve `apiwrapper_fleet_daily_cap`
göstergeleri. Telegram `/kullanim` ve `/saglayicilar` bu alanları gösterir.

Anahtar veya model boşsa ilgili yuva kurulmaz. Cloudflare'da key ve Account ID
aynı hesaba ait olmalıdır. Gemini kotası API key'den çok Google Cloud projesi ve
model bazında uygulanabildiğinden ikinci key bağımsız projeye ait değilse ek kota
sağlamayabilir. Hiç yuva yoksa readiness ve istek 503 verir; hedefe
düşmez.

## 429 iki ayrı şeydir: hesap kotası mı, uç yükü mü?

Her `429` bizim kotamızın bittiği anlamına gelmiyor. Sağlayıcının gövdesindeki
**iş kodu** ayrımı veriyor (Z.ai için `docs.z.ai/api-reference/api-code`):

| Kod | Anlam | Filonun tepkisi |
|---|---|---|
| `1305` | **Modelin genel yükü** — hesabımızla ilgisi yok | Aynı yuvada 1 ek deneme (`FLEET_BUSY_RETRY`); yalnız **O model** 15 sn çekilir, yuva cooldown'a girmez, kardeş modeller denenmeye devam eder. İstek gerçek olduğu için günlük sayaç tabii ki artar — ama kota **bitmiş** sayılmaz |
| `1302` | Hesabımızın eşzamanlılık/istek limiti | Yuva 60 sn cooldown (`Retry-After` varsa o), sonraki yuvaya geçilir |
| `1308` | Dönemsel kullanım tavanı (`reset` zamanı yanıtta) | Yuva cooldown + kardeş yuvaya geçiş |
| `401/403` | Anahtar/bakiye sorunu | 300 sn cooldown; tekrar denenmez, panelde görünür |

Z.ai ücretsiz flash modeli **model başına ~1 eşzamanlı** istek aldığı için
`FLEET_SLOT_CONCURRENCY=zai-1=1,zai-2=1` varsayılanı bu tavanı bizden önce uygular;
üç istek aynı anda göndermek 1305 üretiyordu. Z.ai'ye gönderilen her istek
`USER_AGENT` (apiwrapper `app/providers/openai_compat.py`) ile gider — rapora göre
istemci kimliği olmayan istekler de 1305 alabiliyor.

`/testapi` çıktıları artık `upstream_code`, `error_type: upstream_busy` ve
`retryable` alanlarını taşır; ısrarlı bir `1305` "API bozuk" değil "uç meşgul,
anahtar sağlam" olarak görünür.

## Hata matrisi

- Sağlayıcıdan gelen `400/404/410/422` dahil HTTP hataları: görünür metinden
  önce diğer yuva denenir; aynı isteğin diğer sağlayıcılarda kota tüketmesi mümkündür.
- `401/403`: anahtar/izin hatası, yuva cooldown'a alınır ve sonraki yuva denenir.
- `408/409/425/429`, `5xx`, bağlantı/okuma/yazma/protokol hatası: sonraki yuva.
- `429` + sağlayıcı iş kodu `1305`/`overloaded` (ya da mesajda "temporarily
  overloaded"): **kota değil**. Aynı (yuva, model) bir kez daha denenir, yuva
  cooldown'a girmeden kardeş modele geçilir; panelde `error_type: upstream_busy`,
  `retryable: true` ve `upstream_code` görünür. Yukarıdaki 429 tablosuna bak.
- Bozuk JSON/SSE veya metinsiz bitiş: ilk metinden önceyse sonraki yuva.
- İlk metinden sonraki timeout/bozuk stream: failover yok; karışık cevap önlenir.
- Tüm yuvalar kapalı/eksik: açık 503; hedef-site fallback'i hiçbir koşulda yok.

## Canlı doğrulama

Telegram botunda deploy edilmiş sürümden, tüm yapılandırılmış LLM ve web arama
yuvalarını sırayla küçük gerçek isteklerle sınayın:

```text
/testapi          # tüm LLM + web yuvaları
/testapi llm      # tüm LLM yuvaları (iki key/slot dahil)
/testapi web      # tüm web arama yuvaları
/testapi groq-1   # tek yuva
/testapi groq 2   # aynı şekilde ikinci yuva
/testapi exa-2    # tek web arama yuvası
```

Her yuva doğrudan sınanır; başka bir sağlayıcının failover ile cevap vermesi
başarılı test gibi gösterilmez. LLM testinde yapılandırılmış tüm key yuvaları,
`PROVIDER_ORDER` dışında kalsalar bile yoklanır; `aktif filoda değil` etiketi bu
yuvanın normal trafiğe dahil olmadığını belirtir. Her yapılandırılmış LLM yuvası
için küçük bir chat çağrısı, her web yuvası için bir arama isteği gönderilir ve
ilgili kota kullanılır. LLM yoklaması reasoning modellerin görünür yanıt üretebilmesi için
128 token sınırındadır. HTTP 200 gelip metin yoksa API erişimi ile yanıt üretimi
ayrı gösterilir (⚠️); bu durum tek başına model yuvasının kapalı olduğu anlamına
gelmez. API anahtarları yalnızca mevcut environment ayarlarından okunur;
Telegram'a anahtar gönderilmez. Komut `/v1/admin/providers/test` yönetim ucunu
kullandığından Telegram'ın kullandığı `WRAPPER_API_KEY` yetkisi gerekir.

Satır anlamları (2027-01-01 sonrası):

| İşaret | Alan | Anlamı |
|---|---|---|
| ✅ | `ok: true` | Görünür metin üretildi |
| ⚠️ | `reachable: true`, `error_type: empty_response` | HTTP 200 ama metin yok (çoğunlukla düşünme token tavanı) |
| 🕐 | `error_type: upstream_busy`, `upstream_code`, `retryable: true` | Sağlayıcının **geçici yükü** (Z.ai `1305`); anahtar sağlam |
| ❌ | `probe_timeout` / `HTTP 4xx-5xx` | Gerçek arıza: geç cevap, kimlik hatası veya ölü model kimliği |
| ⏭️ | `probed: false`, `skipped` sayacı | Yuva **hiç denenmedi**: anahtar yok ya `FLEET_ALLOW_ANONYMOUS_SLOTS=false`. Önceki davranış satırı sessizce düşürüyordu; artık gerekçesi yazılıyor |

Örnek: 14 satırlık bir çıktıda `zai-2`/`requesty-2` yoksa `ZAI_API_KEY_2` ve
`REQUESTY_API_KEY_2` boş, `pollinations-1` yoksa anahtarsız trafik kapalıdır —
`kilo-1` geliyorsa `KILO_API_KEY` doldurulmuştur (ya da bayrak açıktır, o durumda
`pollinations-1` de listelenirdi).

Shell'de doğrulama gerekiyorsa:

```bash
python scripts/verify_fleet.py            # tüm yuvaları gerçek istekle dene
python scripts/verify_fleet.py --status   # ağa çıkmadan cooldown + günlük kota
python scripts/verify_fleet.py --json     # makine okunur çıktı (CI)
python scripts/verify_fleet.py --name groq-1 --route
python scripts/verify_fleet.py --all      # PROVIDER_ORDER'da olmayan yuvaları da dene
python scripts/verify_fleet.py --catalog  # her yuvada katalogdaki TÜM model kimlikleri
python scripts/verify_fleet.py --vision   # doğrulanmış multimodal yuvalarda görsel girdi
python scripts/test_client.py             # uçtan uca duman testi
```

`--status` hiç istek atmaz: hangi yuva hazır, cooldown ne kadar, günlük tavan ne
durumda. `--route` ayrıca `model=fleet` yolunu dener — yuvalar sağlamken
yönlendirme bozuk olabileceği için ikisi ayrı ölçülür.

**Yeni sağlayıcı kabul döngüsü:** anahtar girildikten sonra
`--all --catalog` çalıştırılır; 404/410 veren model kimliği katalogdan çıkarılır
veya düzeltilir, sonra `--vision` ile görsel yuvalar teyit edilir ve başarılı
yuvalar `VISION_SLOTS`a eklenir. Doğrulanmadan yuva varsayılan sıraya alınmaz. Çıkış kodu `0` sağlıklı,
`1` en az bir yuva hatalı, `2` hiç yuva yapılandırılmamış.

Yönetim ucuyla kota harcamadan yapılandırma bakışı:

```bash
curl -X POST -H "Authorization: Bearer $WRAPPER_API_KEY" \
  "$BASE/v1/admin/providers/test?dry_run=true"
```

`dry_run=true` yalnız hangi yuvanın hangi modelle ve hangi günlük tavanla
planlandığını döner; ağa çıkmaz.

## Seçilebilir metin kataloğu

Kullanıcının metin testinde yanıt aldığını bildirdiği genel amaçlı modeller
`app/providers/catalog.py` içindedir. Yalnız aktif `PROVIDER_ORDER` içindeki,
anahtarı yapılandırılmış sağlayıcıların katalog modelleri `/v1/models` listesinde
görünür. Kimlikler sağlayıcı öneklidir; örneğin `groq/openai/gpt-oss-120b` ve
`cloudflare/@cf/openai/gpt-oss-120b` farklı seçimlerdir. API isteği örneği:

```json
{"model":"groq/openai/gpt-oss-120b","messages":[{"role":"user","content":"Merhaba"}]}
```

Seçilen model önce aktif hesaplarında, sonra yaklaşık aynı sınıftaki (`strong`
veya `fast`), ardından diğer katalog modellerinde denenir. Sınıflar yalnızca
planlama amaçlıdır, kalite veya hız garantisi değildir. Katalog dışı, güvenlik,
ses veya yalnız reasoning çıktısı gözlenen özel amaçlı modeller otomatik sohbet
yedeği değildir. Modellerin hepsi her hesapta veya OpenAI uyumlu streaming
üzerinden ayrıca doğrulanmış değildir; hatalar yedeklemeye yol açabilir.

Yedekleme sağlayıcı değiştirebilir; dolayısıyla istek metni farklı bir sağlayıcıya
gönderilebilir. İstemci bunu dikkate almalıdır. Normal (stream olmayan) yanıtta
`model` yanıtı gerçekten veren katalog kimliğidir. Stream'de ilk boş rol parçası
istek kimliğini, içerik ve sonraki parçalar gerçekten yanıt veren kimliği taşır.
Görünür metinden sonra hata olursa başka yanıtla birleştirilmez. Görsel girdiler
katalogdaki metin testiyle doğrulanmadığından mevcut vision yuvalarını kullanır;
katalogdan seçilmiş modelin görsel çalışması garanti edilmez.

Hesap başına yerel RPM sınırı ve cooldown ortak tutulur; model bazlı hatalar aynı
hesabın diğer modellerini kapatmaz. Tüm uygun modeller çalışmazsa, sınıra veya
istek süresine takılırsa hata dönebilir: kesin yanıt garantisi yoktur. `fleet`, `fast`, `deep`, `code` ve `web` metin istekleri önce yapılandırılmış
yuvaları kendi rotasyonlarında, tümü başarısız olursa katalogdaki modelleri
sınıf sırasıyla dener. `vision` ve görsel içeren istekler bu metin kataloğunu
kullanmaz. `PROVIDER_ORDER` dışında kalan hesaplar yedek olarak da kullanılmaz.
Dağıtımdan sonra hem model listesi hem gerçek chat/stream akışı doğrulanmalıdır.


## Dış istemci anahtarları ve sınırlar

`API_KEYS` sohbet, model listesi, ses, ask ve admin uçlarında geçerlidir.
Bu anahtar yönetici yetkisi de taşır; yalnız güvendiğiniz istemcilerde kullanın ve
sızarsa değiştirin. `ASK_API_KEYS` ayrıca tanımlanırsa yalnız `/v1/ask` ve
`/ask` için geçerlidir. Mevcut istemciler için yeni bir chat anahtarı gerekmez.

İstek sınırları `MAX_BODY_BYTES` (tüm HTTP gövdesi) ve `MAX_PROMPT_CHARS` ile
uygulanır. Ses dosyasının gerçek üst sınırı multipart ek yükü için
`min(20 MiB, MAX_BODY_BYTES - 64 KiB)` değeridir; varsayılan toplam gövde 4 MiB.
`ASK_*` kotaları yalnız ask uçlarını sınırlar ve 0 değeri kapalı demektir.
Tool/function çağrıları filo yolunda henüz desteklenmez; 400 ile açıkça
reddedilir. `response_format` fallback sırasında sessizce silinmez.

`FLEET_TIMEOUT_SECONDS` varsayılanı 60 saniyedir: HTTP okuma/bağlantı
hareketsizliği sınırıdır, toplam yanıt süresi değil. `ASK_REQUEST_TIMEOUT_SECONDS`
varsayılan 180 saniyelik toplam sınırdır; uzun model veya çok sayıda yedekte
zaman aşımı halen mümkündür. Render'daki mevcut env değerleri kod varsayılanını
ezer. Rate limit ve filo durumları tek süreçte tutulur, restart'ta sıfırlanır.
