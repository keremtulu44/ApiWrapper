# Başka bir projeye ApiWrapper bağlama — hazır prompt

Aşağıdaki bloğu **entegrasyonu yapacak AI'ya** olduğu gibi yapıştır. Yalnız üç
değeri doldur: `BASE_URL`, proje anahtarı, projenin tech stack'i.

> Anahtar `API_KEYS`'ten değil, mümkünse yalnız `/v1/ask` için geçerli
> `ASK_API_KEYS`'ten verilir (o anahtar `/v1/admin/*` dahil başka hiçbir ucu açmaz).
> Anahtar **asla** tarayıcıya/mobil pakete gömülmez; sunucu tarafında proxy'lenir.

```text
GÖREV: Bu projeye, sahibinin kendi ApiWrapper servisini (OpenAI-uyumlu) bağla.
Anahtar kullanıcı tarafında DEĞİL, sunucu tarafında kalacak.

SERVİS
- Base URL: <BASE_URL>            (ör. https://xxxx.onrender.com/v1)
- Kimlik: Authorization: Bearer <PROJE_ANAHTARI>   (x-api-key de kabul edilir)
- Stack: <STACK>                  (ör. Next.js 15 App Router / FastAPI / Flutter)

UÇLAR
1) POST /chat/completions  ← varsayılan yol. OpenAI Chat Completions ile uyumlu
   gövde: {model, messages:[{role,content}], stream?, max_tokens?, temperature?}
   stream=false → tek JSON (choices[0].message.content)
   stream=true  → SSE, satırlar `data: {...}` … `data: [DONE]`
2) POST /ask  ← otomasyon/alarm için. Gövde: {prompt} veya {messages}
   Yanıt SSE ve olay tabanlıdır, satırlarda yalnız `wait` | `done` | `problem` geçer:
   wait = hazırlanıyor (beklemeye devam), done = cevap tamam, problem = cevap yok
   → `problem` görünce kendi yedek akışına geç; nedenini sorma.
3) GET /models  ← model listesi (bugün: `fleet`). UI'daki model seçimini BURADAN
   doldur, listeyi koda gömme. `fleet` = ücretsiz sağlayıcı havuzu.
4) GET /health  ← durum rozeti için (upstream.circuit_breaker: CLOSED/OPEN/HALF_OPEN)
5) GET /models/{id} ← tek model kartı.

YAPILACAKLAR
A. Sunucu tarafı tek bir proxy ucu aç (ör. POST /api/ai). İstemci buraya konuşur;
   anahtar yalnız sunucu env'inden okunur (.env: AI_BASE_URL, AI_API_KEY).
   Tarayıcıdan/mobil SDK'dan doğrudan ApiWrapper'a istek ATILMAZ.
B. UI'da şu seçimleri sun ve seçilenleri isteğe yansıt:
   - Model (GET /models'ten doldur, varsayılan `fleet`)
   - Mod: "Sohbet" (/chat/completions, stream) | "Otomasyon" (/ask, wait/done/problem)
   - Sistem talimatı (opsiyonel metin)
   - Anahtar/değer gösterme: yalnız "bağlı / bağlı değil" göstergesi
C. Dayanıklılık:
   - Zaman aşımı: stream'siz 120 sn, stream'de ilk bayt için 30 sn, toplam akış 300 sn
   - 429 / 5xx: üstel geri çekilme (1s, 2s, 4s … en fazla 3 deneme) + kullanıcıya
     "yoğunluk var, tekrar deniyorum" bilgisi
   - 4xx (model_not_found, invalid_request_error): TEKRAR DENEME, hatayı göster
   - `problem` (ask): yedek akışına düş, kullanıcıya teknik kod gösterme
   - Her yanıtta `x-request-id` varsa logla (destek için tek anahtar)
D. Hata gövdesi OpenAI biçimindedir: {"error": {"message", "type", "code", "param"}}.
   `code` alanını UI'da insan diline çevir, ham gövdeyi gösterme.
E. Kabul ölçütleri (bitirmeden önce doğrula):
   1. Anahtar istemci paketinde/tarayıcıda görünmüyor (grep ile kanıtla)
   2. Model listesi çalışıyor; seçim değişince istek farklı `model` ile gidiyor
   3. Stream açıkken metin parça parça akıyor, kapanışta [DONE] işleniyor
   4. 429 senaryosu sahte yanıtla test edildi (retry + kullanıcı mesajı)
   5. /health ile durum rozeti doğru renk veriyor
   6. README'ye env değişkenleri ve örnek cURL eklendi

KURALLAR
- Servisi "OpenAI SDK" gibi kullan: base_url=<BASE_URL>, api_key=env'den.
- Modeli asla koda gömme; /models yanıtından seç.
- Anahtarı loglara, hata mesajlarına, commit'e veya ekran görüntüsüne yazma.
- /admin yollarını çağırma (bu anahtarın yetkisi olmayabilir).
- Cevap içeriğini olduğu gibi kullan; servis "model" bilgisini taklit etmez, uydurma
  başarı bilgisi üretme.
```

## Kısa kontrol listesi (sen, sahip)

| Adım | Ne yapılır |
|---|---|
| 1 | Render → Environment → `ASK_API_KEYS` (yalnız `/v1/ask`) veya `API_KEYS` (tüm uçlar) üret |
| 2 | Projeye **kendi** anahtarını ver (paylaşılan anahtar kullanma) |
| 3 | Deploy'dan sonra `curl -H "Authorization: Bearer …" <BASE_URL>/models` ile doğrula |
| 4 | Anahtar sızarsa: Render env'den değiştir → restart → projeye yeni anahtarı ver |

> Not: Anahtar değişimi Render'da bir **restart** demektir; bellek içi oturumlar
> (Agent sohbeti, otopilot koşuları) sıfırlanır, otopilot `/devam` ile sürer.
