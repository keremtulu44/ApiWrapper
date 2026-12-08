# Deploy denetimi — 8 Aralık 2026

## Sonuç

**Kodun yerel simülasyonu başarılı; gerçek Docker build'i, bu değişikliklerin CI
çalışması ve Render üretim deploy'u henüz doğrulanmadı.** Canlıya alma kararı
öncesi bunlar engelleyici doğrulama adımlarıdır. Bu denetimde deploy, push, merge,
Render ayarı veya üretim verisi değiştirilmemiştir.

## Hangi sürüm incelendi?

- Çalışma dalı `arena/f6658547-apiwrapper`; başlangıç commit'i `3147c258...`.
  Yeni model/yedekleme ve güvenlik değişiklikleri **commitlenmemiş dosyalardır**;
  canlı servisin bunları kullandığı varsayılamaz.
- GitHub'da bu dal için PR veya CI çalışması görünmüyor. Taban commit'inin CI
  çalışması `48062997452` başarılı: image, Python 3.10/3.11/3.12 test işleri.
  Bu sonuç **değiştirilmiş çalışma ağacını kapsamaz**.
- Gerçek Render servisinin takip ettiği dal, mevcut commit, env değerleri,
  instance durumu ve logları bu oturumda görülemedi. `render.yaml` dal seçmez.

## Yapılan teknik kontroller

1. `render.yaml`: Docker web service, `autoDeploy: true`, `/readyz`, tek instance;
   anahtarlar ve modeller `sync: false`. Paneldeki gerçek değerler teyit edilmedi.
2. `Dockerfile`: pinlenmiş Python 3.12 taban imajı, `requirements.lock`, non-root
   kullanıcı, `PORT` üzerinden `0.0.0.0`, tek Uvicorn worker, `/healthz`.
   Docker/Podman bu ortamda yok; **gerçek image build/run yapılmadı**.
3. Ayrı yerel Python 3.11 sanal ortamında `pip install -c requirements.lock
   '.[tokens]'` ve `verify_lock --subset` başarılı; 34 kurulu paket kontrol edildi,
   36 kayıtlı pin vardı. Uygulama ve `tiktoken` import başarılı. Bu sonuç,
   image'daki Python 3.12.16/OpenSSL 3.5.7 ve OS imajı doğrulaması değildir.
4. Yerel testte gerçek Uvicorn TCP soketi ve yalnız yerel sahte sağlayıcı
   kullanıldı (üretim veya gerçek sağlayıcı çağrısı yok): `/healthz` 200,
   `/readyz` 200; anahtarsız `/v1/models` 401; yetkili liste 200 ve katalog
   görünür; ilk modelin sahte 404'ünden sonra alternatifle normal chat 200;
   stream 200, içerik ve `[DONE]`; `/v1/ask` `done`; bilinmeyen stream modeli
   404. Bunlar yerel entegrasyon kanıtıdır, Render ağ/proxy veya canlı kota testi
   değildir.
5. Bu çalışma ağacında Python testleri **1068 başarılı, 8 atlandı**; ruff ve
   mypy başarılı; `git diff --check` temiz. Test ortamı Python 3.11 idi.

## Riskler ve deploy öncesi kontrol

### 1. Canlı model ve sıra override'ları

Son paylaşılan canlı `/testapi` sonucunda NVIDIA-1 eski modelle 410, GEMINI-1
eski modelle 404 dönüyordu; ikinci yuvalar aktif değildi. Bu geçmiş sonuçtur,
şu anki panel değerlerini kanıtlamaz. `sync: false` veya panelde bulunan model
ortam değişkenleri kod varsayılanını ezer. Deploy öncesi panelde şu değerleri
kontrol edin (anahtar/hesap ID'lerini paylaşmayın):

```env
NVIDIA_MODEL=nvidia/nemotron-3-ultra-550b-a55b
NVIDIA_MODEL_2=nvidia/nemotron-3.5-lightning-30b-a3b
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_MODEL_2=gemini-3-flash-preview
PROVIDER_ORDER=groq-1,nvidia-1,cloudflare-1,gemini-1,groq-2,nvidia-2,cloudflare-2,gemini-2
```

Preview model değişebilir; iki Gemini anahtarının aynı projede olması bağımsız
kota sağlamayabilir. Her aktif Cloudflare anahtarının kendi hesap ID'si gerekir.
Katalog yalnız etkin ve yapılandırılmış sağlayıcıları listeler. Seçilen ikinci
modelin çalışması için ikinci anahtar ve sıra girdisi de gereklidir.

### 2. Ortam ve sağlık kontrolü

`API_KEYS` hem chat hem admin yetkisi taşır; kullanıcı isteğiyle eski sözleşme
korunmuştur. Varsayılan `sk-local-dev-key`, boş anahtar, kapalı auth veya boş
aktif filo `/readyz` tarafından reddedilir. `ASK_API_KEYS` sadece ask içindir.
`/readyz` gerçek anahtar geçerliliğini, provider kotasını veya chat yanıtını
**test etmez**; 200 canlı cevap garantisi değildir. `FLEET_TIMEOUT_SECONDS`,
`ASK_*`, `MAX_*`, `AUTOPILOT_STATE_DIR` gibi panel override'larını ve gerekirse
Render loglarında readiness hata kodlarını kontrol edin. Gizli değerleri loglara
veya sohbete göndermeyin.

### 3. Free plan, restart ve kalıcılık

Blueprint'te `plan: free` ve tek instance yazıyor; gerçek plan ve güncel Render
limitleri panelden ayrıca teyit edilmeli. Cooldown, rate-limit ve bazı sayaçlar
bellektedir, restart ile sıfırlanır. `AUTOPILOT_STATE_DIR` ayarlamak tek başına
kalıcı disk garantilemez: dosya sisteminin gerçekten kalıcı ve yazılabilir
olması gerekir. Kullanılan plan/kota, uyku/uyanış ve yeniden başlatmalar dış
istemci gecikmesi veya bağlantı kopmasına yol açabilir.

### 4. Yanıt ve yedekleme sözleşmesi

- `/v1/models` yalnız yapılandırma/aktif sıraya göre katalog gösterir; gösterilen
  modellerin o anda gerçek API erişimi, kotası, streaming veya görsel yeteneği
  canlı doğrulama gerektirir. `/testapi` yuvalara ayarlı modelleri dener,
  katalogdaki her modeli denemez.
- `/v1/ask` SSE `wait` / `done` / `problem` sözleşmesine sahiptir; OpenAI chat
  JSON sözleşmesi değildir. İstemci bağlantı kopması, HTTP hata ve boş/eksik
  akışı da hata saymalıdır.
- `API_KEYS` ve `ASK_API_KEYS` istemci anahtarlarıdır; sağlayıcı anahtarlarını
  dış istemciye vermeyin. Fallback sırasında prompt farklı sağlayıcıya geçebilir.
- Filo timeout varsayılanı 60 saniye **HTTP hareketsizlik sınırıdır**; ask toplam
  süresi varsayılan 180 saniyedir. Çok sayıda yedek, limit ve ağ hataları nedeniyle
  cevap her koşulda garanti edilemez. Stream'de ilk görünür metinden sonra başka
  modeli birleştirmez. Tool calling şu an açıkça reddedilir.

## Kontrollü canlıya alma ve doğrulama listesi

1. Kullanıcı onayıyla mevcut çalışma ağacını inceleyin ve yalnız mevcut çalışma
   dalına commit/push yapın; istenirse PR açın. Production dalını varsaymayın.
2. Bu **tam commit için** GitHub Actions Python 3.10/3.11/3.12 ve `image` işleri
   geçsin. Özellikle Docker taban image, kilit/pip/OpenSSL kontrolü, non-root
   başlatma, `PORT` ve test artefaktlarını kontrol edin.
3. Render panelinde izlenen dalı, mevcut production commit ve env ayarlarını
   doğrulayın; değişikliklerin bir restart/deploy tetikleyip tetiklemediğini panelde
   kontrol edin. Dağıtımı yalnız kullanıcı onayıyla yapın.
4. Deploy loglarında yeni commit, build başarı ve health check'i doğrulayın.
   `/healthz`, `/readyz`; yetkisiz 401; yetkili `/v1/models` ve admin provider
   görünümünü kontrol edin. `/testapi` ile tüm ayarlı yuvaları test edin.
5. Gerçek istemciden seçilmiş model ve `fleet` için normal chat, stream ve
   `/v1/ask` deneyin. Gerçek erişim/kota harcar. Fallback'i kontrollü test
   ortamında doğrulayın; üretimde sağlayıcıları bozarak hata enjekte etmeyin.
6. Başarısızlıkta son başarılı çalışan sürüme platformun uygun rollback yöntemi
   ile dönün; kullanıcı onayı ve env değişikliklerinin geri alınması gerekliliğini
   göz önünde bulundurun. Rollback işlemi bu denetimde yapılmamıştır.
