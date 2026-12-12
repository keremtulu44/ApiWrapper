# Dış erişim ve deploy denetimi — 8 Aralık 2026

> **Düzeltme durumu:** Bu rapor ilk denetimdeki bulguları korur. Sonraki
> çalışma dalında readiness, stream ön doğrulama, prompt sınırı, tool isteğinin
> açık reddi ve geçersiz anahtar rate-limit iyileştirmeleri uygulanmıştır.
> Kullanıcı isteğiyle `API_KEYS` sohbet ve yönetim için ortak kalmıştır; bu nedenle
> aşağıdaki anahtar yetkisi riski devam eder. Canlı deploy ve gerçek ağ testi yapılmamıştır.

## Kapsam ve sınır

Bu rapor mevcut çalışma dalındaki kodu, Render Blueprint ve Dockerfile'ı inceler.
Canlı Render paneline, deploy loglarına, gerçek anahtarlara veya sağlayıcılara
ulaşılmamış; üretimdeki ayarlar ve çalışan sürüm doğrulanmamıştır. Docker bu
oturumda bulunmadığından gerçek container build'i çalıştırılmamıştır. Yerel HTTP
kontrollerinde sahte anahtar ve mock sağlayıcı kullanılmıştır.

## İstek ve dağıtım yolu

- Dış istemci `Authorization: Bearer <wrapper key>` ile `/v1/models`,
  `/v1/chat/completions` veya `/v1/ask` çağırır. `/v1` öneksiz eşleri de vardır.
  Sağlayıcı API anahtarı istemciye verilmez.
- `API_KEYS` chat, modeller, admin ve otopilot uçlarında geçerlidir;
  `ASK_API_KEYS` yalnız `/ask` ve `/v1/ask` içindir. `/ask` SSE üzerinden
  `wait`, `done`, `problem` olayları döndürür; OpenAI chat yanıtı değildir.
- Text istekleri ortamdan kurulan aktif yuvalara ve gerekirse katalog
  alternatiflerine gider. Katalog yalnız aktif sırada bulunan, anahtarı
  yapılandırılmış sağlayıcıları gösterir. Yedekleme ilk görünür içerikten önce
  yapılır ve metin farklı bir sağlayıcıya aktarılabilir.
- `render.yaml` bir Docker web servisi, `autoDeploy: true`, `/readyz` health
  check ve tek instance tanımlar. `Dockerfile` Render'ın `PORT` değerine
  `0.0.0.0` üzerinde tek worker ile bağlanır. Ancak gerçek deploy dalı ve
  paneldeki değerler Render ayarlarına bağlıdır; dosya tek başına canlıya
  uygulandıklarını kanıtlamaz.
- Bu dalda commit/push/PR yok; önceki değişikliklerin canlıda olması beklenemez.

## Öncelikli bulgular

### P1 — `/readyz` yanlışlıkla hazır gösterebilir (yerelde doğrulandı)

`app/api/v1/health.py:_deployment_issues` anahtar/model varlığına bakıyor,
`PROVIDER_ORDER` sonrası gerçekten kullanılabilir yuvaları kontrol etmiyor.
Yalnız Groq anahtarı varken sırada yalnız `nvidia-1` bulunan yerel testte
`/readyz` **200**, aktif filo yuvası sayısı **0** çıktı. Aynı yanlış pozitif,
ikinci yuva modelinin ayrı ayarlandığı veya sıra boş olduğu bazı durumlarda da
mümkün. Gerçek ağ/kota testi readiness'e eklenmemeli; bunun yerine oluşturulan
`app.state.fleet.enabled` ve etkin slotlar statik olarak kontrol edilmeli.

### P1 — Ana chat anahtarı yönetici yetkisi de veriyor (yerelde doğrulandı)

`app/api/v1/chat.py`, `models.py`, `admin.py` ve `autopilot.py` aynı
`api_key_dependency` kullanıyor. Yerel testte `API_KEYS` anahtarıyla
`/v1/admin/providers` 200 döndü. Bu anahtarı dış uygulamaya vermek admin ve
operasyon uçlarını da açar. `ASK_API_KEYS` admin'de 401 döner ama yalnız
`/ask` içindir; OpenAI chat veya model listesine erişmez. Ayrı admin ve chat
rolleri/anahtarları uygulanmadan genel amaçlı chat anahtarını güvenilmeyen
istemcilere dağıtmayın.

### P1 — Akışta geçersiz model HTTP 200 ve boş gövde verebiliyor (yerelde doğrulandı)

`app/api/v1/chat.py` stream yanıtını doğrulamadan başlatıyor;
`CompletionService.stream_completion` modeli üretici içinde çözüyor.
Bilinmeyen model ile `stream=false` 404; `stream=true` ise yerel TestClient'ta
200 ve boş gövde döndü. İstemci bunu başarılı fakat boş yanıt veya bağlantı
hatası görebilir. `registry.resolve` ve istek doğrulaması HTTP başlıklarından
önce yapılmalı; başlangıç sonrası hatalarda belgelenmiş SSE hata davranışı
korunmalı.

### P1 — Küresel prompt sınırı filo yolunda uygulanmıyor (yerelde doğrulandı)

`MAX_PROMPT_CHARS` kontrolü `app/adapters/openai_to_upstream.py` içindeki
`build_upstream_request` içinde; normal filo yolunda bu fonksiyon çağrılmıyor.
Yerel testte `MAX_PROMPT_CHARS=10` iken daha uzun chat isteği mock sağlayıcıya
ulaşıp 200 döndü. 4 MiB gövde sınırı ayrı bir koruma olsa da büyük promptlar
sağlayıcı kotasını tüketebilir. Ortak chat/ask doğrulamasına prompt uzunluğu
kontrolü eklenmeli ve test edilmeli. `/ask` için ayrı `ASK_MAX_PROMPT_CHARS`
varsayılanı 0, yani kapalıdır.

### P1 — Tool/function calling tam uygulanmıyor (kod incelemesi)

`app/providers/openai_compat.py` giden isteğe `tools` ve `tool_choice`
ekleyebilse de `_events_from_json_object` gelen `tool_calls` parçalarını
ayrıştırmıyor. Yalnız tool call dönen yanıt boş stream sayılarak başka modele
geçebilir; 400/422 durumunda minimal tekrar opsiyonel alanları da kaldırır.
Dolayısıyla genel OpenAI tool-calling uyumluluğu veya JSON şema sadakati garanti
edilemez. Dış agent istemcilerinde kullanmadan önce tool-call akışı, parçalı
argümanlar ve parametre düşürülmesi düzeltilmeli veya açıkça reddedilmeli.

### P2 — Kota ve zaman aşımı sınırları beklenen korumayı sağlamayabilir

`ASK_DAILY_LIMIT`, `ASK_MAX_PROMPT_CHARS`, `ASK_MAX_OUTPUT_TOKENS` varsayılan
0'dır; Render şablonundaki `sync: false` canlıda ayrıca ayar gerektirir. Bu
sınırlar `/ask` içindir, `/chat/completions` için günlük kota değildir.
`ASK_REQUEST_TIMEOUT_SECONDS=180` iken sağlayıcı HTTP timeout varsayılanı 300
saniyedir; ilk sağlayıcı uzun süre beklerse `/ask` diğer adaylara ulaşmadan zaman
sınırına takılabilir. Çok sayıda yedek denemesi gecikme/kota tüketimini artırır.
Uçtan uca deadline ve deneme başına timeout bütçesi tasarlanıp yük altında
ölçülmeli; güncel limitler gerçek hesaplarda ayrıca doğrulanmalı.

### P2 — Rate limit kimlik doğrulamasından önce verilen anahtara göre tutuluyor

`app/core/middleware.py` herhangi bir `Authorization` değerini bucket anahtarı
olarak kullanıyor; kimlik doğrulama sonradan yapılır. Geçersiz anahtarı her
istekte değiştiren bir istemci anahtar bazlı sınırı aşabilir ve yeni bucket'lar
oluşturabilir. IP ve doğrulanmış kimlik için ayrı, sınırlı boyutlu koruma ve
proxy/IP güven sınırı uygulanmalı. Sayacın ve filo cooldown'larının süreç içinde
olduğu, restart'ta silindiği ve birden çok instance arasında paylaşılmadığı
unutulmamalı.

### P2 — Ses yükleme limiti çelişiyor (yerelde doğrulandı)

`app/api/v1/audio.py` 20 MiB dosyaya izin verdiğini söylüyor, ancak genel
`MAX_BODY_BYTES=4 MiB` middleware'i multipart gövdeyi önce reddediyor. Yerel
4 MiB dosya, multipart ek yüküyle 413 döndü. Endpoint bazlı sınırlar ve bellek
kullanımı birlikte tasarlanmalı; varsayılanı körlemesine yükseltmeyin.

### P2 — Görsel yedekler ayrıca doğrulanmadı

Vision yönlendirmesi Gemini/OpenRouter yuvalarıyla sınırlı; katalogdaki metin
başarıları görsel giriş, streaming veya tüm tool özelliklerini doğrulamaz.
Model veya hesap görseli desteklemezse hata/failover olabilir. Gerçek resimle ve
her aktif yuva için ayrı test gerekir.

### P2 — Dağıtım ve iş akışı belirsizliği

`render.yaml` model ve anahtar değerlerini `sync: false` ile panele bırakıyor;
koddaki varsayılanlar eski canlı env değerlerini değiştirmez. Kullanıcının son
raporunda `nvidia-1` eski 410 modelinde, `gemini-1` eski 404 modelindeydi ve
ikinci yuvalar sırada değildi. Bu rapor güncel panel durumu kanıtı değildir.
`docs/RENDER.md` arşiv ve çelişkili tarihsel yönlendirmeler içeriyor; aktif
runbook olarak tek başına kullanılmamalı. Docker build/CI/Render deploy sonucu
bu denetimde gözlemlenmedi.

## Deploy öncesi kontrol sırası

1. Yukarıdaki P1 maddelerini düzeltin; güvenilmeyen bir istemciye admin yetkili
   `API_KEYS` vermeyin. Yalnız `/ask` kullanılacaksa ayrı `ASK_API_KEYS` seçin.
2. Kod testleri, tam lint/type check ve **gerçek Docker image build/CI** geçsin.
   Render'ın izlediği dalı, deploy edilen commit'i ve ayar değişikliklerini panelde
   doğrulayın; izin almadan merge/deploy yapmayın.
3. `API_KEYS`, sağlayıcı anahtarları, Cloudflare hesap ID'leri, dört model env
   değeri, `PROVIDER_ORDER`, dış `/ask` limitleri ve restart etkilerini doğrulayın.
   İkinci hesaplar sırada değilse normal trafik veya katalog yedeği alamaz.
4. `/healthz` yalnız süreç canlılığını, `/readyz` statik ayarları gösterir;
   mevcut readiness hatası düzeltilene kadar tek başına güvenmeyin. Secret
   paylaşmadan `/v1/admin/providers`, Telegram `/testapi` ve **doğrudan seçilen
   her modelin** gerçek chat/stream isteğini test edin. `/testapi` katalogdaki
   bütün modelleri değil, yuvalarda ayarlı modelleri sınar.
5. Dış istemcide yetkisiz 401, `/v1/models`, normal ve stream chat, `/v1/ask`
   SSE durumları, kontrollü başarısız model, ikinci hesap, kota/timeout,
   disconnect ve 400/404/429/5xx testleri çalıştırın. Gerçek sağlayıcı testleri
   kota tüketir; üretimde hata enjekte etmeyin.

## Yerel kanıt

- Önceki tam Python test koşusu: **1062 passed, 8 skipped**, bir bağımlılık
  uyarısı. Bu, Docker veya canlı sağlayıcı kanıtı değildir.
- Mock ile `/readyz`: 200, aktif yuva: 0; yanlış model normal chat: 404,
  stream chat: 200 ve boş; 10 karakter prompt sınırının aşılması: 200;
  4 MiB multipart ses: 413.
- Ayrı kimlik kontrolü: `API_KEYS` ile admin 200; `ASK_API_KEYS` ile admin 401;
  anahtarsız model listesi 401.
