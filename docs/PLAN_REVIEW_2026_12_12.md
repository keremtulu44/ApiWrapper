# Plan İncelemesi — A (eski sistemin sökülmesi) + B (filo iyileştirmeleri)

> İnceleme tarihi: 2026-12-12 · Kod tabanı: `f72f460` (= `arena/1kasim-test` uç noktası,
> doğrulandı: `git merge-base --is-ancestor HEAD origin/arena/1kasim-test` → evet)
> Test tabanı: **1068 passed, 8 skipped** (temiz).
>
> Bu belge planı **onaylamaz/reddetmez**; her maddeyi koda karşı doğrular, yanlışları
> düzeltir, eksikleri ekler. Hiçbir dosya bu inceleme sırasında silinmedi/değiştirilmedi.
>
> **Durum (2026-12-12, sonradan eklendi):** A bölümü `arena/853ed5d1-apiwrapper`
> dalında **uygulandı**; B bölümü de aynı dalda **uygulandı**. Bu yüzden
> aşağıdaki satır numaraları ve dosya listeleri `f72f460` anına aittir; sökülen
> dosyalar artık yoktur. Güncel mimari: [`ARCHITECTURE.md`](ARCHITECTURE.md),
> filo davranışı: [`FLEET.md`](FLEET.md).

## B uygulama durumu (2026-12-12)

| Madde | Durum | Nerede |
|---|---|---|
| B1 dakikalık kota penceresi | ✅ | `FleetRouter._prune_minute` + `rpm_limits` |
| B2 paylaşılan HTTP havuzu | ✅ | `build_shared_http_pool`, `FLEET_MAX_CONNECTIONS` / `..._KEEPALIVE_...` |
| B3 429 + `retry-after` | ✅ | `_capacity_error`, `_exhaustion_error` |
| B4 sağlayıcı limitleri env'den | ✅ | `*_RPM_PER_SLOT`, `*_DAILY_PER_SLOT` (kaynak: `MODELS.md` §5) |
| B5 yuva eşzamanlılığı | ✅ | `FLEET_CONCURRENCY_PER_SLOT`, `_guarded_stream` |
| B6 `verify_fleet` durum/JSON | ✅ | `--status`, `--json`, `--name`, `--route` |
| B7 bağlantı havuzu ömrü | ✅ | `FleetRouter.shutdown`, `attach_client`, `_owns_client` |
| B8 günlük sayaç kalıcılığı | ✅ | `app/providers/daily_quota.py`, `STATE_DIR/fleet_quota.json` |
| B9 panel alanları | ✅ | `snapshot()` + `admin.py` + `bot.py` |
| B10 metrikler | ✅ | `apiwrapper_fleet_daily_attempts`, `..._daily_cap`, `refresh_gauges` görevi |
| B11 `dry_run` | ✅ | `POST /v1/admin/providers/test?dry_run=true` |
| B12 testler | ✅ | `tests/test_fleet_providers.py` (günlük kota, kalıcılık, semafor, havuz, 401) |

**Bilinçli eklemeler (planda yoktu):** kimlik hatası almış (401/403/404) yuva
"sıra dışı son çare" olarak **tekrar denenmez**; aksi halde her istek bilinen bir
hatayı yinelerdi. `/readyz` ve `dry_run` yolları `with_pool=False` ile bağlantı
havuzu açmaz.

---

## 0. Yönetici özeti

Planın **ana tezi doğru**: hedef-site yolu canlıda ölü. Kanıt:

| Kanıt | Yer |
|---|---|
| `_is_target_traffic()` her zaman `False` döner (canlıda `TARGET_AGENT_ONLY=true`) | `app/services/completion_service.py:483-487` |
| `_disable_target_runtime()` zaten cURL/cookie/token/captcha/keepalive/queue/rotasyon alanlarını çalışma anında boşaltıyor | `app/main.py:279-323` |
| Keepalive'lar bile başlamıyor (`target_keepalives_disabled`) | `app/main.py:236-240` |
| `request_queue_enabled` canlıda `False` → sıra metrikleri ölü | `app/main.py:320`, `render.yaml` |

Yani A bölümü, **davranış değiştirmeyen bir kaldırma** işidir. Risk "yanlış şey silinir" değil,
**"filo yolunu da beraberinde sökerken `/v1/ask` sözleşmesini veya readiness'i bozmak"**tır.

Buna karşılık planın **ölçek tahmini düşük**, **6 maddesi eksik/yanlış** ve **B bölümünde
en yüksek etkili iki şey atlanmış** (kalıcı sayaç + OpenRouter kotası). Ayrıntı aşağıda.

Ölçek (ölçüldü):

| Kalem | Satır |
|---|---|
| Silinecek uygulama kodu (`app/upstream`, `app/autopilot`, `recaptcha`, 7 servis, `api/v1/autopilot.py`) | **17.136** |
| Silinecek test kodu (24 dosya) | **14.824** |
| Yeniden yazılacak: `completion_service.py` | 1.419 → ~550 |
| Yeniden yazılacak: `app/telegram/bot.py` (3.870 satırın ~1.400'ü otopilot/cURL) | ~93 otopilot referansı, 20 komut işleyicisi |
| Dokunulacak test dosyası (yukarıdaki 24'ün dışında) | 32 dosya / ~198 sıkı referans |

---

## A. Doğrulama tablosu

### A1 — Silinecek dosya/klasörler

| Plan maddesi | Durum | Not |
|---|---|---|
| `app/upstream/` (10 dosya) | ✅ doğru | `auth, breaker, browser_login, client, curl_import, curl_runtime, deployment, exceptions, headers, quota, stream_parser` |
| `app/services/recaptcha/` | ✅ doğru | |
| `app/autopilot/` | ✅ doğru, **isim yanlış** | Dosya `main.py` değil **`__main__.py`**. Ayrıca `events_parser.py` de var (planda yok) |
| `session_manager, keepalive, slot_roles, account_rotation, lanes, request_queue, account, upstream_health` | ✅ doğru | 8 dosya, hepsi yalnız hedef-site yoluna bağlı |
| `app/api/v1/autopilot.py` (870 satır, 20 uç) | ✅ doğru | |

**EK — planda olmayan ama aynı kaderi paylaşanlar:**

- `app/adapters/openai_to_upstream.py` → yalnız `build_upstream_request()` ölür; `validate_request()` kalır. A5 "hepsini koru" diyor, **bu fazla**: `build_upstream_request` sadece hedef wire gövdesini kurar (`openai_to_upstream.py:94`), filo yolunda hiç çağrılmıyor (tek kullanıcı: `tests/test_adapters.py:103-145`).
- `app/utils/backoff.py` → tek kullanıcı `app/upstream/client.py:34` + `tests/test_core.py`.
- `scripts/compare_curl.py, curl_to_env.py, put_curl2.py, live_check_autopilot.py, mock_upstream.py, audit_turn_policy.py, simulate_turn_policy.py, windows/` → hepsi cURL/otopilot araçları.
- `tests/data/` (wire capture verisi), `tests/wire_capture.py`.
- `pyproject.toml` → `browser = ["playwright..."]` extra'sı ve `requirements.lock` içindeki `playwright`, `greenlet`. **Bu madde planda yok ve CI'ı kırar**: `tests/test_requirements_lock.py` + `scripts/verify_lock.py` kilidi doğruluyor; extra'yı silip kilidi yeniden üretmezseniz CI kırmızı olur.
- `architecture.dot` / `architecture.svg` → `scripts/generate_architecture.py` silinen modülleri çiziyor; üretilmiş diyagram bayatlar.

### A2 — İçi temizlenecek dosyalar

Plan doğru ama **eksik**: `completion_service.py`'de ölü olan sadece 6 küçük yardımcı değil, **dosyanın yarısı**.

Silinecekler (hepsi hedef yolu veya hatları hedefliyor):

```
Reroute dataclass, _ROTATION_SOURCES/_rotation_source, _message_key,
Admission.{respect_hold, account_slot, used_target, scope, slot, reroutes, waited, started_at},
Turn, _sticky_key, _is_target_traffic, _uses_fleet, _records_lane_outcome,
_admit, _enter, _release, _reroute, reroute_reports, lane_of,
_prepare, _refuse_if_cooling, _target_events (~160 satır), _record_outcome,
_new_quota_scanner, _raise_for_quota, _translate (→ ~15 satıra iner),
queue/health property'leri, docstring'lerdeki hesap/sıra anlatımı
```

Kalan iskelet: `validate_client_request`, `system_fingerprint`, `_events` (yalnız filo dalı),
`stream_completion`, `create_completion`, `_prompt_preview`.

**İmza değişikliği (kırıcı, plana eklenmeli):**

```python
# önce
CompletionService(settings, upstream, registry, sessions, recaptcha,
                  accounts=None, queue=None, health=None, lanes=None,
                  fleet=None, web_search=None)
# sonra
CompletionService(settings, registry, fleet=None, web_search=None)
```

**Korunması gereken davranış (burada en çok kaza olur):**

1. `Admission.sent` → `app/api/disconnect.py:27` + `chat.py:129,169` non-stream disconnect semantiği buna bağlı. **Alan kalmalı.**
2. `_dump`, `StopSequenceTracker`, `SurrogateJoiner`, `_CLIENT_VISIBLE_EVENTS`, `_TASK_PREFERRED_ORDER`, `_MULTIMODAL_SLOTS` → filo yolu, dokunma.
3. `validate_request()` çağrısı `_events` içinde de var (`completion_service.py:948`) → hedef blok silinince bu erken doğrulama kaybolmasın; filo `_events`'in başına taşınmalı.
4. `_raise_for_quota` yolundaki kota metni taraması hedefe ait (`QuotaTextScanner`) → **filo için karşılığı yok**. Filoda kota bilgisi yalnız HTTP 429'dan geliyor; bu yeterli, ama "kota metni yakalama" özelliğinin filoda **olmadığını** bilerek silin (davranış kaybı, regresyon değil).

`app/main.py`:
- Silinecek: `_disable_target_runtime`, `_prenormalize_startup_curls`, `apply_upstream_curl`, `UpstreamClient/recaptcha/SessionManager/build_account_pool/LaneSet/Channel`, `SessionKeeper`, `slot_manager`, `target_domain` uyarısı, `app.state.{upstream,sessions,recaptcha,accounts,lanes,queue,upstream_health,rotation,slot_manager,session_keeper}`.
- `app.state.upstream_curl_model_id` (`main.py:19,152-155`) da gider — model registry'yi cURL'den güncelleyen tek yer buydu.

`app/api/deps.py` → `get_upstream/get_sessions/get_recaptcha` gider (plan doğru).

`app/api/v1/admin.py` (763 satır → ~430):

| Sil | Kal |
|---|---|
| `/accounts`, `/accounts/{slot}/reset`, `/accounts/{slot}/resume`, `/rotation` | `/providers` |
| `/sessions/clear`, `/recaptcha/invalidate`, `/breaker/reset`, `/queue`, `/auth`, `/refresh-upstream-login` | `/providers/test` |
| | `/config` (içindeki upstream/hesap alanları çıkarılır) |

Uyarı: Telegram bot `_show_accounts_status` + `_handle_rotation` + `_handle_slot_role` bu uçlara gidiyor (`bot.py:1963-2023, 2679-2780`) → o işleyiciler de `A3` kapsamında silinmeli, yoksa bot 404 yer.

`app/api/v1/health.py`:
- `_deployment_issues(settings, registry, accounts)` imzası → `accounts` parametresi düşer (`test_render_readiness.py` 18 referansla buna bağlı).
- `/health` çıktısındaki `upstream{circuit_breaker, http2, deployment_stamp}` + `sessions_cached` + `recaptcha_provider` alanları gider; `target_domain_not_configured`, `recaptcha_*` readiness kodları da.
- **Yerine ne konacak (planda yok):** filo görünürlüğü. Öneri: `/health` → `{"fleet": {"configured": n, "available": k, "cooldown": m}}`, `/readyz` → `fleet_disabled` + `fleet_provider_missing` (zaten var) yeterli.
- ⚠️ **Yayınlanmış sözleşme:** `/health` gövdesi dışarıdan okunuyor olabilir. Kontrollü bir alan küçültmesi yapın, ilk deploy'da Render healthcheck `/readyz` (dokunulmuyor).

`app/api/v1/ask.py` (655 satır) — plan "eski upstream/session bağımlılıkları sökülür" diyor, **gerçek iş çok daha büyük** ve en riskli kısım burası:

| Bağımlılık | Yer | Yapılacak |
|---|---|---|
| `Lane, LaneUnavailable` | `ask.py:77`, `_hold_line` 414-426, `_lane_lines` 427-431 | Lane kavramı yerine `UpstreamHealth` (bekletme) veya tamamen "problem" kararı |
| `QUEUE_ABANDONED` | `ask.py:78` | `queue_full/queue_timeout` kodları `_OVERLOAD_CODES`'tan (147) |
| `Hold` | `ask.py:79` | `upstream_health.py` de siliniyor → bekletme (hold) semantiği için hafif bir yerel sayaç gerekir **veya** hold tamamen kaldırılır |

⚠️ **`/v1/ask` dış sözleşmedir** (`docs/ASK_API.md`, `scripts/ask_client.py`, `docs/CONSUMERS.md §7`). `wait/done/problem` üçlüsü **aynen** korunmalı; yalnız "hangi hesap/hangi hat" anlatısı düşer. `ask.py`'deki `_lane_lines`/`_hold_line`/`reroute` bildirimleri tek-hat gerçeğinde zaten ölü kod: `lanes.multi` canlıda `False`.

`app/api/v1/chat.py`: `ACCOUNT_HEADER`, `SOURCE_HEADER`, `max_queue_wait`, `source_label`, `_pinned_slot`, `_report_reroutes` gider. `x-apiwrapper-account` başlığı **dış arayüzden kaybolur** — kullanan varsa (`docs/TWO_ACCOUNTS.md`) bilinçli bir kırılma olarak duyurulmalı.

`app/api/v1/audio.py`: plan doğru, sadece `upstream` dili var; tek risk `audio.py` Groq anahtarını doğrudan kullanıyorsa Settings alan adı değişmemeli (değişmiyor).

### A3 — Telegram

Planın komut listesi **koda uyuyor** (hepsi `bot.py` içinde literal olarak var): `upstream_curl, upstream_curl2, agent_curl, curl, agent_test, proje, projeler, durum, rapor, tur, sure, rol, rotasyon, gece, baslangic, simdi, hemen, devam, bitir, curl_bitir`.

**Planın atladığı 4 nokta:**

1. **Korunacaklar listesindeki `/hub` ve `/depo` aynı işleyici** (`bot.py:1360-1362`) ve **hub kartı otopilot panellerini gösteriyor** (`_show_hub_card` 1665-1720 → `/v1/admin/providers` + otopilot özeti). Kart yeniden yazılmalı, komut silinemez.
2. `_MENU_COMMANDS` 37 komut (`bot.py:466-512`); bunun **22'si** silinecek. Menü + `_HELP` + `_KNOWN_BOT_COMMANDS` + `_LONG_ARG_COMMANDS` dört yerde tutarlı olmalı (testler `test_telegram_bot.py` bunu denetliyor).
3. `_ChatAutopilotSession` (satır ~520-560) ve `chat_id → session` haritası, `_session()` (727), cURL toplama modu (`collecting_curl`), `_handle_upstream_curl_command` (1533), `_handle_curl_command` (2024), `_append_curl_chunk` (2060), `_finish_curl_collection` (2102), `_finish_upstream_slot_curl` (2415), `_start_autopilot_with_idea` (2907), `_list_projects` (3004), `_show_project_detail` (3080), `_show_project_report` (3168), `_stop_project` (3229), `_clear_projects` (3325) — **~1.400 satır**. Bu, A'nın en büyük tek parçası ve planda tek satır.
4. `/iptal` metni ("Bekleyen cURL/proje girişi temizlendi") ve sessiz/sesli/bildirim profili (`autopilot_telegram_*`) → ya silinir ya "normal sohbet" anlamına yeniden yazılır.

`briefing.py` / `notes.py`: **temiz** — plandaki şüphe doğru çıkmadı (`grep curl|upstream|autopilot|recaptcha` → 0 eşleşme).

### A4 — Ayar/ortam temizliği

Plan doğru ama **eksik**. `app/core/config.py`'de silinecekler:

- `target_agent_only` (65), `target_domain{,_2..4}`, `upstream_*` (~90 alan, 149-300, 329-400), `recaptcha_*` (459-472), `session_*` (474-500), `account_rotation_*` (494-520), `request_queue_*` / `request_gap_*` (364-375), `upstream_keepalive_*`, `upstream_login_*`, `MAX_ACCOUNT_SLOTS`, `RecaptchaProviderName/Version`, `base_url`/`origin` property'leri, `stream_url()`.
- Ayrıca validators: `_validate_*` içinde bu alanlara bakan kurallar ve `569-570` / `604` / `631-635` listeleri.

**EK (planda yok, testleri kırar):**
- `.env.example` — `tests/test_env_example.py` **Settings alanları ⇄ şablon adları eşleşmesini zorunlu tutuyor**. 11 hedef-site satırı + `REQUEST_QUEUE_ENABLED`, `AUTOPILOT_DECISION_MODE` çıkarılmazsa test kırmızı.
- `env.mobile.example` (6 KB) aynı temizliği hak ediyor.
- `render.yaml` — plandaki liste doğru: `TARGET_AGENT_ONLY`, `REQUEST_QUEUE_ENABLED`, `REQUEST_GAP_*`, `AUTOPILOT_DECISION_MODE`, `AUTOPILOT_AGENT_PATIENCE_SECONDS`, `AUTOPILOT_STATE_DIR`. ⚠️ **`AUTOPILOT_STATE_DIR`'ı silmeyin**, `ask_budget.json` kalıcılığı onu kullanıyor (`main.py:158-166`) — yeniden adlandırın (`STATE_DIR`) ya da bırakın.
- `docker-compose.yml`, `Dockerfile.telegram` (otopilot worker'ı varsa) gözden geçirilmeli.

### A5 — Korunacak kod

Plan **fazla muhafazakâr** iki yerde (yukarıda: `build_upstream_request`, `backoff`) ve eksik bir yerde:

- `app/schemas/upstream.py` (`EventType/StreamEvent`) → **doğru**, filo kullanıyor.
- `adapters/upstream_to_openai.py` → **doğru**, filo `build_usage/make_completion/make_*_chunk` kullanıyor.
- `adapters/openai_to_upstream.py` → yalnız `validate_request` kalır.
- `model_registry, web_search, ask_budget, providers/*` → **doğru**.
- EK: `app/services/alerting.py` sağlam kalmalı ama içindeki `_account_line()` (232) ve `account=` alanları (397) hesap anlatısı taşıyor → sadeleştirilir.

### A6 — Dokümanlar

Plan doğru; ölçek: **25/30 doküman** hedef-site/otopilot referansı içeriyor. Ek:

- `docs/INDEX.md`, `docs/START_HERE.md`, `docs/CONSUMERS.md`, `docs/ASK_API.md`, `docs/TROUBLESHOOTING.md` **arşivlenemez, yeniden yazılmalı** (tüketici/rehber dokümanları).
- `docs/AUDIT_2026_11.md`, `DENGE_VE_3_HESAP_ANALIZ.md`, `MERGE_*`, `ROLLBACK_*`, `CAPTURE_TIMELINE.md`, `SESSION_FORENSICS.md`, `COOKIE_LIFECYCLE.md`, `MOBILE_CURL.md`, `TWO_ACCOUNTS.md`, `AUTOPILOT.md` → `docs/archive/`.
- `README.md` **71 KB** ve 45 eski referans → A6'nın en büyük tek işi bu; plan README'yi hiç anmıyor.
- `docs/FLEET.md` → evet, ama `TARGET_AGENT_ONLY` satırı da çıkmalı (planın kendi A4 kuralıyla tutarlı olsun).

### A7 — Testler

Plan "28 dosya / ~135 referans" diyor; **ölçüm farklı**:

- **Silinecek dosya: 24**, toplam **14.824 satır** (`test_autopilot, test_upstream_slots, test_upstream_curl_runtime, test_recaptcha, test_browser_login, test_slot_roles, test_rotation_engine, test_session_rotation, test_keepalive, test_keepalive_queue, test_request_queue, test_queue_integration, test_lanes, test_upstream_health, test_account_pool, test_account_rotation, test_quota, test_curl_multi_account, test_two_accounts{,_live}, test_curl_to_env, test_local_engine, test_deployment_canary, wire_capture`).
- **Düzeltilecek: 32 dosya / ~198 sıkı referans** (230 dosyalık `grep` sayısı değil; pyc dosyaları ve gevşek doküman eşleşmeleri ayıklandı).
- Düzeltilecekler arasında en ağırı: `test_ask.py` (47 test), `test_api.py` (40), `test_power_features.py`, `test_telegram_bot.py` (29), `test_render_readiness.py`, `test_fleet_providers.py`, `test_core.py`, `test_incident_hardening.py`.
- `conftest.py:40-60` → `target_domain`, `recaptcha_provider`, `target_agent_only`, `session_stateless`, `upstream_http2`, `retry_*`, `stream_idle_timeout`, `breaker_enabled`, `request_queue_enabled`, `request_gap_*` **silinir**; `make_settings` küçülür. Bu, onlarca testin varsayılanını değiştirir → **tek tek gözden geçirin**.

Koruma testi (planın A7 fikri): **evet, ama iki test daha gerekiyor**:
1. Silinen modüller `importlib` ile içe aktarılamıyor.
2. `create_app(Settings())` ölçekte **hiçbir** `app.state` hedef-site anahtarı taşımıyor (`upstream, sessions, recaptcha, accounts, lanes, queue, upstream_health, rotation`).
3. `render.yaml` + `.env.example` içinde silinmiş alan **adı geçmiyor** (mevcut `test_env_example` bunu zaten yapıyor; `render.yaml` için karşılığı yok).

### A8 — Güvenlik ağı

Plan haklı ve **bu ortamda uygulanabilir**: `arena/853ed5d1-apiwrapper` (bu oturumun dalı) tam olarak `arena/1kasim-test` ucundan (f72f460) türetildi; `1kasim-test`'e dokunmadan burada çalışıp PR açmak güvenli.

Doğrulama adımlarına **düzeltme**: bu sandbox'ta **Docker yok** (`command -v docker` → yok). Dolayısıyla "her adımda `docker build`" yerine:

1. `python -m venv && pip install -e ".[dev]"` → `pytest -q` (burada 80 saniye, 1068 test).
2. `ruff check app tests scripts` + `mypy app` (CI'daki aynı adımlar).
3. `python -c "import app.main"` (ithalat grafiği sağlam mı).
4. `create_app()` + `/readyz`, `/v1/chat/completions` (model=`fleet`, sahte sağlayıcıyla), `/v1/ask`.
5. `scripts/verify_fleet.py` **yalnız gerçek anahtarlarla** (sandbox'ta anahtar yok → atlanır, canlıda koşulur).
6. Docker derlemesi **CI'da** (`image` job'u) doğrulanır; yerelde gerekmez.

**A'yı 4 ayrı PR'a bölün** (tek PR = incelenemez):

| PR | Kapsam | Yeşil kalma koşulu |
|---|---|---|
| A-1 | `app/upstream`, `recaptcha`, `api/v1/autopilot.py`, otopilot araç scriptleri | hedef yol kullanılmıyor → yalnız `completion_service`/`ask`/`health`/`admin` hâlâ import ediyor ⇒ **beraberinde A-2 şart** |
| A-2 | `completion_service` sadeleştirme + `lanes/queue/account/health` silme + `api/deps` + `chat` | `/v1/chat/completions` + `/v1/ask` + `/readyz` |
| A-3 | `app/autopilot` + Telegram (~1.400 satır) + `admin` kalanları | bot komut menüsü + `/saglayicilar` + `/testapi` |
| A-4 | config/env/render/requirements.lock + doküman arşivi + README | `test_env_example`, `verify_lock`, `ruff`, `mypy` |

> A-1 ile A-2 ayrılamaz: `completion_service` silinen 7 modülü import ediyor. Gerçekçi ilk PR **A-1+A-2 birleşik** (≈ 3.000 satır silme, `completion_service` 1.419 → ~550).

---

## B. Filo iyileştirmeleri — doğrulama ve düzeltmeler

### B1 — Günlük kota farkındalığı

**Teşhis doğru:** `State.daily_attempts` tutuluyor (`router.py:151-162`) ama **hiçbir kararda kullanılmıyor**; `_ordered_available` yalnız `cooldown_until` + dakikalık pencereye bakıyor (`router.py:105-151`). Doğrulandı.

**Planın sayıları düzeltilmeli:**
- "Groq 100/gün" → muhafazakâr ve büyük olasılıkla **yanlış** (Groq'un ücretsiz günlük tavanı modele göre 1.000–14.400 arasında değişiyor). Tahmin yerine **env ile ayarlanabilir** yapın: `GROQ_DAILY_PER_SLOT`, `NVIDIA_DAILY_PER_SLOT`, `GEMINI_DAILY_PER_SLOT`, `CLOUDFLARE_DAILY_NEURONS`, `OPENROUTER_DAILY_PER_SLOT`.
- **Plan OpenRouter'ı atlıyor:** `:free` modellerde kredisiz hesapta günlük ~50 istek sınırı var. 10 yuvalı filoda en hızlı tükenecek yuva bu; tavanı yoksa B1 tam etkisini göstermez.
- **Cloudflare Neurons ≠ istek** (1 Neuron ≈ küçük token aralığı). İstek sayısıyla sayamazsınız. İki seçenek: (a) yalnız istek tavanı (kaba ama basit), (b) `StreamEvent` usage'ından token biriktirip Neuron tahmini (daha doğru, biraz daha iş). Öneri: (a) ile başla, `daily_tokens` alanını şimdiden topla.

**Planın kaçırdığı en kritik şey — kalıcılık:**
`render.yaml` `plan: free`. Render ücretsiz servisi boşta **uyutuyor**; her uyanışta `ProviderState` sıfırlanır ⇒ günlük sayaçlar **gerçek günlük kotayı hiç temsil etmez** ve 429 yemeye devam edersiniz. Depoda kalıcılık deseni hazır: `AskBudgetTracker(state_file=...)` (`main.py:158-166`).
→ **B1 = sayaç + tavan + `state_dir`'a JSON kalıcılık (atomik yazma, saatte bir + kapanışta flush).** Bu madde olmadan B1'in faydası yarıya iner.

Diğer ayrıntılar:
- Tavan **API anahtarı parmak izine** göre tutulmalı, yuva adına göre değil (iki yuva aynı anahtarı paylaşırsa çift sayım olur).
- Tüm yuvalar tavanda iken **502 değil 429** + `retry-after` = gece yarısına kalan saniye.
- `snapshot()` gün devri yapmıyor: `day` yalnız `_record_attempt`'te güncelleniyor (`router.py:151-156`) ⇒ gece yarısından sonra ilk istek gelene kadar panel dünün sayısını gösterir. `snapshot()` içine de gün kontrolü ekle.
- `_last_resort_candidates` tavanı dolu yuvayı **önceliklendirmemeli** (şu an sadece `last_status` + cooldown'a bakıyor, `router.py:199-234`).

### B2 — Paylaşılan bağlantı havuzu

**Doğru teşhis:** `OpenAICompatProvider(client=...)` var (`openai_compat.py:31`), `build_fleet_router` kimseyi geçmiyor (`providers/__init__.py:40+`), her yuva `_stream_once` içinde kendi `httpx.AsyncClient`'ını açıyor (`openai_compat.py:146-148`).

**Düzeltme:** Kazanç planın dediği kadar büyük değil — 10 yuva × 1 bağlantı ≈ önemsiz bellek. Gerçek kazanç: (a) TLS el sıkışması tekrarının azalması, (b) **zaman aşımı tutarlılığı**, (c) kapanışta tek yerden temizlik. Yine de yapın, ucuz.

Dikkat edilecekler:
- Yuva başına `timeout` farklı olabilir → client kurulurken değil, **istek başına** `timeout=` geçin.
- `_owns_client` mantığı zaten var (`openai_compat.py:37, 271-274`) → `shutdown()` 10 kez çağrılırsa havuzu bir kez kapatın (idempotent).
- Ayarlar hazır: `max_keepalive_connections=50`, `max_concurrent_upstream=32` (`config.py:430-432`) — bunlar havuzun limitlerine bağlanmalı, yoksa ölü ayar olarak kalıyor.

### B3 — Cooldown göstergesi

**Teşhis doğru:** `set_gauge("apiwrapper_fleet_cooldown", 1.0)` hata anında (`router.py:193`), `0.0` yalnız `snapshot()` içinde, yani **panel bakılmadıkça** güncellenmiyor (`router.py:336-345`). Kimse bakmazsa metrik süresiz `1` kalır.

**Önerilen çözüm (basit olanı):** gauge'ı hiç yazmayın; `metrics` modülüne *değerlendirici* (callable) kaydı ekleyin, `render()` sırasında çağırsın (`metrics.render()` zaten her scrape'te çalışıyor, `metrics.py:83`).
Alternatif: lifespan'da 15 sn'lik küçük bir görev (`TaskRegistry` zaten var) `router.refresh_gauges()` çağırsın. İki çözüm de doğru; **timer'lı olan daha az invaziv** (metrics API'si değişmez).

Aynı hata sınıfı başka yerde de var mı: `apiwrapper_account_cooldown` (lanes) A ile birlikte **yok oluyor**; `web_search` durumu için `snapshot()` deseni kullanılıyor, gauge yazmıyor → sorun yok.

### B4 — Hız limitleri

| Sağlayıcı | Kod (şu an) | Plan | Değerlendirme |
|---|---|---|---|
| NVIDIA | 5/dk (`config.py:86`) | ~40/dk | **Doğru yön.** 40 muhafazakâr ve gerçekçi; yine de env'e alın |
| Cloudflare | 10/dk (`config.py:87`) | günlük Neuron | **Doğru**, asıl kısıt günlük; RPM 10 zarar vermiyor, bırakın |
| Gemini | 5/dk (`config.py:88`) | panelden doğrula | Ücretsiz katman model başına ~15 RPM / 1.500 RPD. 5 çok muhafazakâr → **10-15** arası; kesin değer sağlayıcı panelinden |
| Groq | 10/dk (`config.py:85`) | — | Ücretsizde ~30 RPM. **20-30** makul |
| OpenRouter | 10/dk (`config.py:89`) | planda yok | **Ekle:** `:free` için ~20 RPM + günlük ~50 |

⚠️ Bu sayıları ben (ağ erişimim yalnız GitHub/PyPI) **doğrulayamadım**; taahhüt etmeyin, panelden teyit edin. Doğrulama tarihini `docs/MODELS.md`'ye yazın (depo bu alışkanlığa sahip).

### B5 — Ölü yuvayı zorlamama

**Teşhis doğru:** `_last_resort_candidates` kimlik hatası alan yuvayı **sona atıyor ama yine de deniyor** (`router.py:199-234`, `strict` sıralama anahtarı). Sağlıklı yuva yoksa gereksiz 502/401 üretiyor — ve `verify_fleet` dışında kimse bunu fark etmiyor.

**Önerim plandan farklı:** yuvayı listeden çıkarmak yerine, **son çare listesi boş kalırsa 429 + `retry-after`** dön (en erken cooldown). `401/403` alan yuvayı 5 dakikalık cooldown yeterli; ayrı "kara liste" gereksiz. Ayrıca `catalog_fallback` yolu `_last_resort_candidates`'ı hiç kullanmıyor → orada da tutarlı davranış ekleyin.

### B6 — Doğrulama

`scripts/verify_fleet.py` var ve doğru çalışıyor ama **iki eksiği** var:
1. Router'ı baypas edip `provider.stream()` çağırıyor ⇒ cooldown/tavan durumunu raporlamıyor. `--status` ile `router.snapshot()` yazdırılmalı (B1 sonrası tavan/kalan da).
2. `--json` çıktısı yok ⇒ Telegram `/testapi` ve CI ile paylaşılamıyor.
3. Router'ın **gerçek** yolunu da bir kez denemeli (`model=fleet` üzerinden `/v1/chat/completions`), yoksa "yuvalar sağlam, yönlendirme bozuk" durumu görülmez.

### B'ye eklenmesi gerekenler (planda yok)

| # | Madde | Neden |
|---|---|---|
| B7 | **Yuva başına eşzamanlılık sınırı** (`asyncio.Semaphore`, varsayılan 2–4) | 429 fırtınasında aynı yuvaya 10 istek gitmesi cooldown'ı uzatıyor; `max_concurrent_upstream` ayarı var ama kullanılmıyor |
| B8 | **Sayaç kalıcılığı** (B1'in şartı) | Render free uyku ⇒ bellek sayaçları sıfırlanır |
| B9 | `snapshot()`'a gün devri + `daily_cap/daily_remaining` | panel doğru sayı göstersin (Telegram `/saglayicilar` zaten `daily_attempts` okuyor, `bot.py:1855-1948`) |
| B10 | Metrik: `apiwrapper_fleet_cooldown` (düzeltilmiş) + `apiwrapper_fleet_daily_attempts{provider}` | gözlemlenebilirlik |
| B11 | `/v1/admin/providers/test` için `dry_run` | uç her çağrıda gerçek kota harcıyor (`admin.py:366` ve sonrası) |
| B12 | `FleetRouter` için birim testleri: tavan, gün devri, son çare, havuz kapanışı | şu an `test_fleet_providers.py` yalnız mutlu yolu sürüyor |

---

## C. Önerilen nihai sıra

**B, A'dan bağımsız ve bu dalda güvenle yapılabilir.** B1–B4 küçük ve ölçülebilir; A ise 32 bin satırlık bir cerrahi.

1. **B (bu dal, 1 oturum):** B3 (en ucuz, en görünür) → B1+B8 (kalıcılıkla) → B4 (env'e taşıma) → B2 → B5 → B12 + `verify_fleet --status/--json`.
2. **A-1+A-2 (ayrı PR, 2 oturum):** filo dışı her şey + `completion_service` sadeleştirme. Kabul ölçütü: `pytest` yeşil, `/v1/chat/completions` + `/v1/ask` + `/readyz` çalışıyor, `app.state` temiz.
3. **A-3 (1 oturum):** Telegram + `admin` kalanı + hub kartı yeniden yazımı.
4. **A-4 (1 oturum):** config/env/render/lock + doküman arşivi + README.

Toplam: **~5 oturum**, planın ima ettiğinden büyük; ama PR'lanmış hâlde her adım geri alınabilir.

---

## D. Karar bekleyen noktalar

1. **`/v1/ask` "hold" semantiği:** `UpstreamHealth` ile gelen "arıza biliniyorsa beklemeden problem" davranışı silinsin mi, hafif bir yerel sayaçla korunsun mu? (Öneri: koru — sözleşme `ASK_API.md`'de yazılı.)
2. **`/health` gövdesi:** dışarıdan okuyan var mı? (Varsa yalnız ekleme yapılır, alan silinmez.)
3. **`x-apiwrapper-account` başlığı:** kullanan bir istemci var mı? (Yoksa sessizce kaldırılabilir.)
4. **`build_upstream_request`:** tamamen silinsin mi, "referans" olarak `docs/archive/`'a mı taşınsın? (Öneri: sil; git geçmişinde duruyor.)
5. **B1 tavanları:** env'den mi (öneri), kodda sabit mi?

---

## E. Bu incelemede değişmeyenler

Hiçbir dosya silinmedi, hiçbir ayar değişmedi, hiçbir commit atılmadı. Tek eklenen dosya bu belge.
