# Telegram Botu — Geliştirme Süreci

**Bu belge kimin için:** bot'a komut, mod veya davranış ekleyecek / değiştirecek herkes.
**Ne zaman okunur:** `app/telegram/` altında tek satır değiştirmeden **önce**.
**İlgili kayıt:** 2 Aralık 2026 taramasının Telegram bulgusu (S-06) ve düzeltmesi —
[`SORUN_TESPIT_2026_12_02.md §3.S-06`](SORUN_TESPIT_2026_12_02.md).

> **Tek cümlelik kural:** bot bir **istemcidir**, servis değil. Depoya
> (`/v1/chat/completions`, `/v1/ask`) HTTP ile bağlanır; kendi model çalıştırmaz.
> Bu yüzden bot'ta yapılan her değişiklik iki sözleşmeye birden uymak zorundadır:
> **Telegram Bot API** sözleşmesi ve **deponun API** sözleşmesi.

---

## 1. Mimari — tek bakışta

```
Telegram ──long polling (getUpdates)──▶ TelegramBot ──HTTP──▶ ApiWrapper (/v1/…)
   ▲                                        │                      │
   └──sendMessage / editMessageText─────────┘                      │
                                                                    ▼
                                                          FleetRouter → groq·nvidia
                                                                       cloudflare·gemini
```

| Dosya | Satır | İçerik |
|---|---|---|
| `app/telegram/bot.py` | 3875 | Bot'un tamamı: ayarlar, komut dağıtıcısı, polling döngüsü, otopilot köprüsü |
| `app/telegram/briefing.py` | 208 | `/takip` — otomatik sabah/akşam web brifingleri (`BriefingStore`) |
| `app/telegram/notes.py` | 157 | `/not` — kişisel not kasası (`NoteStore`) |
| `app/main.py` | 74–112 | **Gömülü mod:** bot bir `asyncio.Task` olarak uygulama içinde koşar |
| `Dockerfile.telegram` | — | **Ayrı worker modu:** `python -m app.telegram.bot` |

### 1.1 `bot.py` satır haritası

| Satır | Ne |
|---|---|
| 86 | `_HELP` — `/help` ve `/start` kartının metni |
| 125 | `_ROTATION_RULES` — hesap rotasyon kurallarının insan dili açıklaması |
| 266 | `_CMD_PREFIX_RE` — komut öneki ayracı (`/komut@botad` biçimini de tanır) |
| 468–505 | `_MENU_COMMANDS` — yan menüde görünen komut + açıklama listesi |
| 511–528 | `_menu_command_payload()` / `_TELEGRAM_COMMAND_MENU` — `setMyCommands` gövdesi |
| 531 | `_ChatAutopilotSession` — sohbet başına geçici cURL/proje durumu |
| 579 | `TelegramSettings` — bot'un **kendi** ayar sınıfı (uygulamanın `Settings`'i değil!) |
| 638 | `missing_secrets()` — eksik env adlarını döner |
| 647 | `split_telegram_text()` — 4096 karakter sınırına göre güvenli bölme |
| 708 | `TelegramPollRejected` — tipli polling hatası (durum kodu + `retry_after`) |
| 781 | `sync_command_menu()` — menüyü kaydeder; başarısızlığı bot'u durdurmaz |
| 1052 | `_chat_allowed()` — allowlist kapısı |
| 1056 | `handle_callback_query()` — buton (inline keyboard) dağıtıcısı |
| 1308 | `handle_message()` — **ana komut dağıtıcısı** |
| 3355 | `ask_wrapper()` — depoya giden tek yol (`stream:false`) |
| 3416 | `_handle_read_url_command()` — `/oku` |
| 3643 | `maybe_run_due_briefings()` — zamanı gelen brifingler |
| 3655 | `configure_polling()` — `deleteWebhook` + `setMyCommands` |
| 3684 | `poll_once()` — bir `getUpdates` turu |
| 3738 | `_retry_delay()` — geri çekilme hesabı |
| 3751 | `_start_polling()` — başlangıç yapılandırması (geri çekilmeli) |
| 3784 | `run()` — ana döngü |
| 3842 | `run_from_settings()` — iki `httpx.AsyncClient` kurup `run()`'ı çağırır |

### 1.2 Yaşam döngüsü

```
run_from_settings()
 └─ run()
     ├─ _start_polling()
     │   └─ configure_polling(): deleteWebhook(drop_pending_updates=False)
     │                            + setMyCommands(_TELEGRAM_COMMAND_MENU)
     │      └─ hata → _retry_delay(attempt) kadar bekle, yeniden dene (asla vazgeçme)
     ├─ log: telegram_bot_started
     ├─ sync_command_menu()          # menü yardımcıdır; başarısızlığı ölümcül değil
     └─ while True:
         ├─ offset = poll_once(offset)
         │    ├─ getUpdates → 4xx/5xx → TelegramPollRejected(status, retry_after)
         │    ├─ her güncelleme için handle_message() / handle_callback_query()
         │    │    └─ tek mesajın hatası döngüyü öldürmez: telegram_message_failed
         │    └─ offset = son update_id + 1
         ├─ maybe_run_due_briefings()
         ├─ hata → log + _retry_delay(attempt) kadar bekle → continue
         └─ başarı → attempt = 0 (+ ilk kurtarmada telegram_poll_recovered)
```

---

## 2. Dayanıklılık sözleşmesi (2 Aralık 2026'dan beri)

Bot'un döngüsü **asla kendiliğinden ölmez**. Ölürse mesajlar birikir ve kullanıcı
"bot sustu" der; bu, depoya duyulan güveni doğrudan kırar.

### 2.1 Geri çekilme

| Parametre | Değer | Neden |
|---|---|---|
| `_POLL_BASE_DELAY` | 2 sn | İlk hatada hızlı toparlanma |
| `_POLL_MAX_DELAY` | 120 sn | Uzun kesintide Telegram'ı dövme |
| `_POLL_MIN_DELAY` | 1 sn | **Zemin:** full jitter ~0 üretebilir; kalıcı hatada sıkı döngüye dönüşmesin |
| `_POLL_RETRY_AFTER_MAX` | 300 sn | Telegram'ın istediği süre bağlayıcı ama sınırsız değil |
| Strateji | `full_jitter_delay(attempt, base, max)` | `app/utils/backoff.py` — depoda zaten kullanılan yardımcı; birden çok kopya aynı anda uyanmasın |

**Öncelik:** Telegram'ın `429` gövdesinde gönderdiği `parameters.retry_after`
**her zaman** jitter'dan önce gelir. O değer "tam da bu kadar bekle" talebidir.

### 2.2 Kalıcı / geçici hata ayrımı

| Durum kodu | Sınıf | Log seviyesi | Operatörün yapacağı |
|---|---|---|---|
| `401`, `403` | **kalıcı** (`permanent=True`) | `error` | `TELEGRAM_BOT_TOKEN` iptal/yenilenmiş — yeniden deneme düzeltmez |
| `404` | **kalıcı** | `error` | Bot silinmiş veya API adresi yanlış |
| `429` | geçici | `warning` | Bekle; `retry_after` zaten uygulanıyor |
| `5xx`, ağ hatası | geçici | `warning` | Bekle; sayaç ilk başarıda sıfırlanır |

### 2.3 Log olayları (bot döngüsü)

| Olay | Seviye | Ne anlatır |
|---|---|---|
| `telegram_bot_started` | info | Döngü başladı (model, allowlist var mı, transport) |
| `telegram_command_menu_configured` | info | Yan menü kaydedildi |
| `telegram_command_menu_rejected` | warning | Menü kaydı reddedildi — bot çalışmaya devam eder |
| `telegram_configuration_retry` | warning | Başlangıç yapılandırması yeniden deneniyor (`attempt`, `retry_in_seconds`) |
| `telegram_configuration_rejected` | **error** | Başlangıç kalıcı reddedildi (token) |
| `telegram_configuration_recovered` | info | Başlangıç kaç denemede düzeldi |
| `telegram_poll_rejected` | warning/**error** | `getUpdates` reddedildi; `status_code`, `permanent`, `attempt`, `retry_in_seconds` |
| `telegram_poll_failed` | warning | Ağ/çözümleme hatası; **yalnız `error_type`** (httpx metni token içeren URL'yi taşıyabilir) |
| `telegram_poll_api_error` | warning | `200` ama `{"ok": false}` |
| `telegram_poll_recovered` | info | Kaç başarısız turdan sonra düzeldi |
| `telegram_message_failed` | warning | Tek bir mesaj işlenemedi; döngü sürer |
| `telegram_callback_failed` | warning | Tek bir buton tıklaması işlenemedi; döngü sürer |
| `telegram_send_failed` | warning | Yanıt kullanıcıya iletilemedi |
| `telegram_bot_stopped` | info | Süreç durduruldu |

**Kural:** yeni bir hata yolu eklerken **yeni bir olay adı** ekle ve tabloya yaz.
Hata metnine asla token, anahtar veya ham httpx `repr`'ı koyma — yalnız
`error_type=type(exc).__name__`.

---

## 3. Güvenlik kuralları (pazarlıksız)

1. **Allowlist.** `TELEGRAM_ALLOWED_CHAT_IDS` boş değilse `_chat_allowed()` kapısı
   her mesaj ve her callback için çalışır. Yeni komut bu kapının **arkasında**
   kalmalı; kapıyı atlayan bir yol açma.
2. **Token asla loglanmaz.** `telegram_api_url` token'ı içerir; bu yüzden hata
   loglarında URL değil `error_type` yazılır. Yeni log satırı eklerken
   `self.telegram_api_url`'yi hiçbir alana koyma.
3. **Depo anahtarı istemcide durur.** `wrapper_api_key` yalnız
   `Authorization: Bearer …` başlığına gider; kullanıcıya gönderilen hiçbir mesaja
   yazılmaz.
4. **Kaynak başlığı.** Depoya giden istekler `SOURCE_HEADER` (`x-apiwrapper-source`)
   taşır; böylece loglarda Telegram trafiği ayırt edilir. Bu başlık **yetki vermez**,
   yalnız izlenebilirlik sağlar.
5. **Uzunluk sınırları.** `split_telegram_text()` (satır 647) Telegram'ın 4096
   karakter sınırını ve `TELEGRAM_MAX_REPLY_CHARS` (varsayılan 12000) değerini
   uygular. Yeni bir yanıt yolu ham metni değil bu yardımcıyı kullansın.
6. **Sohbet geçmişi sınırlı.** `_MAX_CHAT_HISTORY_MESSAGES = 12`,
   `_MAX_CHAT_HISTORY_CHARS = 10_000` — sınırsız bağlam hem kotayı hem gizliliği
   zorlar.
7. **Gömülü modda env temizliği.** `TARGET_AGENT_ONLY=true` iken `app/main.py`
   hedef-site env'lerini sıfırlar; bot bu modda yalnız filoyu kullanır.

---

## 4. Geliştirme süreci — adım adım

### Faz 0 — Ortam

```bash
cd /home/user/ApiWrapper
python3 -m venv .venv
.venv/bin/pip install -e ".[dev,tokens]"      # = `make install`
# Sık kullanılan kapılar:
.venv/bin/ruff check app tests scripts
.venv/bin/mypy app
.venv/bin/python -m pytest -q --no-header -p no:cacheprovider      # ~81 sn
.venv/bin/python -m pytest tests/test_telegram_bot.py tests/test_telegram_resilience.py -q
```

> ⚠️ **Sistem Python'u ile test koşma.** `.venv` dışında `respx` gibi test
> bağımlılıkları yoktur; `ModuleNotFoundError` alır ve yanlış teşhis koyarsın.

### Faz 1 — Yeni komut ekleme reçetesi

Sıra önemlidir; atlarsan menü ile davranış ayrışır.

1. **`_MENU_COMMANDS`** (satır 468): `("komut", "Türkçe kısa açıklama")` ekle.
   Açıklama 256 karakteri aşarsa `_menu_command_payload()` zaten kırpıyor, ama
   kullanıcı yan menüde ne gördüğünü anlamalı. Aynı adı iki kez yazma — yine de
   `seen` kümesi tekilleştiriyor.
2. **`_HELP`** (satır 86): kartı güncelle. Menüde olup `/help`'te olmayan komut
   kullanıcı için yoktur.
3. **Dağıtıcı** (`handle_message`, satır 1308): komut eşleşmesini ekle.
   `_CMD_PREFIX_RE` `/komut@botad` biçimini zaten soyar; ham metni kendin
   ayrıştırmaya kalkma.
4. **Komut bir "mod" mu?** (`/kisalt`, `/cevir`, `/hizli`, `/derin`, `/kod` gibi
   yalnız sistem istemi değiştirenler) → yeni handler yazma, **`_PROMPT_MODES`**
   sözlüğüne ekle. Böyle komutlar tek satırla biter ve tutarlı kalır.
5. **Durum gerekiyorsa** `_ChatAutopilotSession` (satır 531) örneğine bak: sohbet
   başına durum `dataclass(slots=True)` içinde tutulur, `clear_pending()` ile
   sıfırlanır. Global değişken kullanma.
6. **Depoya gidiş** yalnız `ask_wrapper()` (satır 3355) üzerinden. Kendi
   `httpx.post`'unu yazma: zaman aşımı, hata zarfı okuma, `stream:false` ve
   kaynak başlığı orada zaten doğru.
7. **Buton da gerekiyorsa** `handle_callback_query()` (satır 1056) + aynı allowlist
   kapısı.
8. **Test** (Faz 2).
9. **Belge:** bu dosyadaki komut envanterini (§6) ve gerekiyorsa
   `docs/TROUBLESHOOTING.md`'yi güncelle.

### Faz 2 — Test yazma kuralları

Bot testleri **ağa çıkmaz**; `httpx.MockTransport` ile sahte Telegram ve sahte depo
kurulur. Kalıp `tests/test_telegram_bot.py`'dedir:

```python
from app.telegram.bot import TelegramBot, TelegramSettings   # ← uygulamanın Settings'i DEĞİL

def make_settings(**overrides) -> TelegramSettings:
    values = {
        "telegram_bot_token": "test-bot-token",
        "wrapper_api_key": "test-wrapper-key",
        "wrapper_base_url": "https://wrapper.test",
        "telegram_allowed_chat_ids": "42",
    }
    values.update(overrides)
    return TelegramSettings(_env_file=None, **values)

def ok_telegram(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": True})
```

Zorunlu kurallar:

| Kural | Neden |
|---|---|
| **`TelegramSettings` kullan, `tests.conftest.make_settings` değil** | İkincisi uygulamanın `Settings`'ini döner; `telegram_poll_timeout` gibi alanları yoktur → `AttributeError`. Bu hata 2 Aralık turunda yaşandı |
| **`_env_file=None`** | Geliştiricinin gerçek token'ı ile ağa çıkılmasın |
| **`asyncio.sleep` yamalıyorsan bir tavan koy** (`_MAX_SLEEPS`) | Sonsuz döngü test paketi **600 sn'de asılı kaldı**; hata hızlı başarısızlıkla bildirilmeli, kilitlemeyle değil |
| **İstemciyi kapat:** `await client.aclose()` (async test) / `asyncio.run(client.aclose())` (senkron test) | Kapatılmazsa `RuntimeWarning: coroutine … never awaited` |
| **`raise_server_exceptions=False`** — HTTP ucu testlerinde | Uygulama hatası teste fırlatılınca 5xx gövdeleri görünmez |
| **Türkçe metin iddiasında dikkat** | Depo yanıtı `ensure_ascii=True` ile serileşir: `"filo cevapladı"` gövdede birebir bulunmaz. Sahte yanıtı ASCII yaz ya da `json.loads(...)["choices"]…` üzerinden karşılaştır |
| **`run()`'ı test ederken çıkış yolu kur** | Döngü sonsuzdur: ya `maybe_run_due_briefings`'i yamala ya `asyncio.CancelledError` fırlat |

Yeni davranış için en az şu üç katman test edilsin:
**(a)** birim (yardımcı fonksiyon / sınır değer), **(b)** `poll_once`/handler
seviyesi (sahte Telegram gövdesiyle), **(c)** döngü seviyesi (hata → bekleme →
kurtarma). `tests/test_telegram_resilience.py` (c) katmanının örneğidir.

### Faz 3 — Log olayı ekleme

1. Ad `telegram_<ne_oldu>` biçiminde, snake_case, geçmiş zaman değil durum bildirir.
2. Seviye: kullanıcı etkisi **kalıcı ve operatör müdahalesi şart** ise `error`;
   kendi kendine düzelebiliyorsa `warning`; normal akış `info`.
3. Alanlar: `error_type`, `status_code`, `attempt`, `retry_in_seconds`, `chat_id`
   (gerekirse). **Asla** token, anahtar, ham URL, ham gövde.
4. Bu belgedeki §2.3 tablosuna satır ekle.

### Faz 4 — Yerel çalıştırma

**Ayrı worker:**

```bash
TELEGRAM_BOT_TOKEN=… WRAPPER_API_KEY=… WRAPPER_BASE_URL=http://127.0.0.1:8000 \
TELEGRAM_ALLOWED_CHAT_IDS=<kendi chat id'n> \
.venv/bin/python -m app.telegram.bot
```

Beklenen ilk loglar: `telegram_bot_started` → `telegram_command_menu_configured`.
Eksik env varsa süreç `SystemExit("Eksik Telegram env: …")` ile **hemen** durur —
sessizce çalışmaya devam etmez.

**Gömülü mod:** `TELEGRAM_BOT_TOKEN` doluysa `app/main.py` bot'u
`telegram-bot` adlı bir `asyncio.Task` olarak başlatır; uygulama kapanırken
`telegram_task.cancel()` ile durdurulur. Gömülü modda
`WRAPPER_BASE_URL`/`WRAPPER_API_KEY` verilmezse uygulamanın kendi değerlerinden
türetilir (`_embedded_telegram_settings`, satır 74).

> **Aynı anda iki bot çalıştırma.** Aynı token'la iki polling istemcisi
> `409 Conflict` üretir: Telegram bir güncellemeyi yalnız bir alıcıya verir.
> Yerel deneme yaparken canlı worker'ı durdur.

### Faz 5 — Kapılar

```bash
.venv/bin/ruff check app tests scripts     # satır 100; I001 (import sırası) otomatik düzelir
.venv/bin/mypy app                         # bot.py dahil 90 dosya temiz olmalı
.venv/bin/python -m pytest -q              # 1189 passed, 8 skipped
```

CI (`.github/workflows/ci.yml`) aynı üç kapıyı Python 3.10/3.11/3.12'de koşar ve
ayrıca üretim imajını derleyip testleri **imajın içinde** yeniden koşar. Yerelde
yeşil olmayan dal CI'da da yeşil olmaz.

### Faz 6 — Canlıya alma ve doğrulama

1. Deploy sonrası logda `telegram_bot_started` ara.
2. `/ping` → wrapper sağlığı (depo'yu **denemez**, yalnız süreci doğrular).
3. `/saglayicilar` → filo durumu: yuva adları, model, cooldown.
4. Düz bir soru yaz → gerçek tamamlama gelir mi? (Bu, uçtan uca tek kanıttır.)
5. `/depo` ve `/kullanim` kartlarını kontrol et.
6. Log'da `telegram_poll_rejected permanent=true` görürsen: **token sorunu**,
   yeniden deneme düzeltmez. `TELEGRAM_BOT_TOKEN`'ı yenile ve restart et.
7. `telegram_poll_recovered` görüyorsan: geçici bir kesinti kendi kendine
   düzelmiş demektir, aksiyon gerekmez (kaç tur sürdüğüne bak).

### Faz 7 — Geri alma

Bot değişikliği depodan bağımsızdır; geri almak için ilgili commit'i `git revert`
et ve yeniden deploy et. **Dikkat:** env değişikliği = restart = oturum kaybı
(`docs/LESSONS_2026_11_14.md §16`). Düzeltmeleri biriktir, tek restart'ta geç.

---

## 5. Sık yapılan hatalar (ölçülmüş)

| Hata | Belirti | Doğrusu |
|---|---|---|
| `tests.conftest.make_settings` ile bot kurmak | `AttributeError: 'Settings' object has no attribute 'telegram_poll_timeout'` | `TelegramSettings(_env_file=None, …)` |
| `asyncio.sleep` yamasına tavan koymamak | Test paketi asılı kalır, zaman aşımında ölür | `_MAX_SLEEPS` sınırında `CancelledError` |
| `client.aclose()`'u beklememek | `RuntimeWarning: coroutine … never awaited` | `await` / `asyncio.run(...)` |
| `poll_once`'tan düz `RuntimeError` beklemek | 2 Aralık'tan beri `TelegramPollRejected` fırlar | `pytest.raises(TelegramPollRejected)` + `status_code`/`retry_after` |
| Sabit bekleme geri getirmek | `await asyncio.sleep(5)` | `await asyncio.sleep(self._retry_delay(attempt, retry_after))` |
| Yanıtı ham göndermek | `400 message is too long` | `split_telegram_text()` |
| Hata loguna httpx metnini yazmak | Token sızar | `error_type=type(exc).__name__` |
| Yeni komutu allowlist dışında bırakmak | Yetkisiz sohbet bot'u kullanır | `_chat_allowed(chat_id)` kontrolü |
| Menüyü güncellemeyi unutmak | Komut çalışır ama kullanıcı bulamaz | `_MENU_COMMANDS` + `_HELP` birlikte |

---

## 6. Komut envanteri

`_MENU_COMMANDS` (satır 468) ile birebir; yeni komut eklerken bu tabloyu da güncelle.

### Genel
| Komut | Ne yapar |
|---|---|
| `/start`, `/help` | Yardım ve komut kartı |
| `/ping` | Wrapper sağlığı (depo'yu denemez) |
| `/depo` | API Deposu canlı durum + tek dokunuş kartı |
| `/saglayicilar` | Ücretsiz filo sağlık, model ve cooldown durumu |
| `/kullanim` | Günlük filo ve `/v1/ask` kullanım özeti |
| `/yeni` | Sohbet hafızasını temizle |

### Sorgu ve içerik
| Komut | Ne yapar |
|---|---|
| `/web` | Canlı web aramalı sorgu (`model="web"`; Exa/Tavily/Serper) |
| `/oku` | Web sayfası veya GitHub bağlantısını oku/özetle |
| `/not` | Not kasası: ekle/liste/ara/sor/sil |
| `/takip` | Otomatik sabah/akşam web brifingi |

### Modlar (`_PROMPT_MODES`)
| Komut | Mod |
|---|---|
| `/hizli` | `fast` — kısa, doğrudan yanıt |
| `/derin` | `deep` — kapsamlı teknik analiz |
| `/kod` | `code` — kod yazma/inceleme |
| `/kisalt` | metni ≤5 maddeye özetle |
| `/cevir` | TR↔EN doğal çeviri |

### Otopilot
| Komut | Ne yapar |
|---|---|
| `/menu` | Otopilot kontrol paneli (kart + butonlar) |
| `/projeler`, `/durum` | Proje listesi / proje detayı (ilerleme, tur, hedef, kanıt) |
| `/proje` | Yeni otopilot projesi başlat |
| `/agent_curl`, `/curl`, `/bitir` | Agent Mode cURL'ünü yükle / yapıştır / birleştir-doğrula |
| `/agent_test` | Agent oturumunu canlı doğrula |
| `/tur` | Tur emniyet zarfı: `/tur oto` veya `/tur 24` |
| `/sure` | Çalışma süresi (saat): `/sure 24` |
| `/baslangic` | Planlı başlangıç: `YYYY-AA-GG SS:DD` |
| `/gece` | Yalnız 22:00–07:00 arasında çalıştır |
| `/simdi`, `/devam` | Bekleyen projeyi başlat / yarıda kalanı sürdür |
| `/rapor`, `/durdur`, `/temizle` | Rapor / durdur / kayıtları temizle |
| `/sessiz`, `/sesli`, `/bildirim` | Otopilot bildirim profili |

---

## 7. Ayarlar (`TelegramSettings`, satır 579)

| Env | Varsayılan | Not |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | `""` | Boşsa bot hiç başlamaz |
| `WRAPPER_BASE_URL` | `http://127.0.0.1:8000` | Gömülü modda uygulamadan türetilir |
| `WRAPPER_API_KEY` | `""` | Gömülü modda `API_KEYS`'ten türetilir |
| `TELEGRAM_ALLOWED_CHAT_IDS` | `""` | Boşsa allowlist kapalı (dikkat!) |
| `TELEGRAM_ALERT_CHAT_ID` | `""` | Alarm mesajlarının gideceği sohbet |
| `TELEGRAM_MODEL` | `fleet` | Bot'un kullandığı model profili |
| `TELEGRAM_POLL_TIMEOUT` | `30` (1–50) | `getUpdates` long-poll süresi |
| `TELEGRAM_REQUEST_TIMEOUT` | `180.0` | Depo isteği zaman aşımı (uzun tamamlamalar için) |
| `TELEGRAM_MAX_REPLY_CHARS` | `12000` (1000–50000) | Yanıt üst sınırı; sonrası bölünür |
| `AUTOPILOT_STATE_DIR` | `""` | Boşsa otopilot kayıtları kalıcı değildir |

`missing_secrets()` (satır 638) eksik adları döner; `main()` bunları görürse
`SystemExit` ile durur. **Sessiz yarım yapılandırma yoktur.**

---

## 8. Arıza kılavuzu

| Gördüğün | Olası neden | Çare |
|---|---|---|
| `telegram_bot_started` yok | Token boş / yapılandırma geçersiz / gömülü modda `TELEGRAM_BOT_TOKEN` verilmemiş | `missing_secrets()` çıktısına bak; env'i tamamla, restart |
| `telegram_poll_rejected status_code=401 permanent=true` | Token iptal/yanlış | BotFather'dan yeni token; restart |
| `telegram_poll_rejected status_code=409` | Aynı token'la ikinci bir polling istemcisi | Diğer istemciyi durdur |
| `telegram_poll_rejected status_code=429` | Telegram hız sınırı | Bekle — `retry_after` zaten uygulanıyor; sürekliyse `TELEGRAM_POLL_TIMEOUT`'ı büyüt |
| `telegram_poll_failed error_type=ConnectError` | Depo'ya ulaşılamıyor | `WRAPPER_BASE_URL` ve deponun `/healthz`'i |
| `telegram_wrapper_request_failed` | Depo 4xx/5xx verdi | `docs/TROUBLESHOOTING.md`; hata kodu mesajın içinde kullanıcıya da gösterilir |
| `telegram_message_failed` | Tek mesajın handler'ı patladı | `error_type`'a bak; döngü etkilenmez |
| `telegram_command_menu_rejected` | Menü kaydı reddedildi | Komutlar elle yazıldığında çalışır; 100 komut / 256 karakter sınırına bak |
| Kullanıcı "bot sustu" diyor | Allowlist dışı sohbet ya da döngü kalıcı hatada | `TELEGRAM_ALLOWED_CHAT_IDS`'i ve `permanent=true` loglarını kontrol et |
| Yanıt yarıda kesilmiş | `TELEGRAM_MAX_REPLY_CHARS` / bölme | `split_telegram_text()` sınırını gözden geçir |

---

## 9. Kontrol listeleri

**PR açmadan önce**

- [ ] `_MENU_COMMANDS` + `_HELP` güncel
- [ ] Allowlist kapısı yeni yolda da var
- [ ] Log olayı adı §2.3 kuralına uygun, tabloya eklendi; token/anahtar sızmıyor
- [ ] Yanıt `split_telegram_text()` ile bölünüyor
- [ ] Depoya gidiş `ask_wrapper()` üzerinden
- [ ] Test: birim + handler + döngü katmanı; `asyncio.sleep` yamalıysa tavan var
- [ ] `ruff` + `mypy app` + tam `pytest` yeşil
- [ ] Bu belgenin §6 envanteri ve gerekiyorsa `docs/INDEX.md` güncel

**Deploy sonrası**

- [ ] `telegram_bot_started` logda
- [ ] `telegram_command_menu_configured` logda
- [ ] `/ping` cevap verdi
- [ ] `/saglayicilar` filo yuvalarını listeliyor
- [ ] Düz bir soru gerçek tamamlama getirdi
- [ ] `permanent=true` logu yok
