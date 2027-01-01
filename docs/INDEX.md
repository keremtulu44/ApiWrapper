# ApiWrapper — doküman rehberi

Buradan başla. Güncel belgeler bu sayfadaki ilk tabloda; geri kalan her şey
`docs/archive/` altında ve **tarihsel kayıt** olarak duruyor.

## Güncel belgeler

| Belge | Ne zaman okunur |
|---|---|
| [`../README.md`](../README.md) | Kurulum, hızlı başlangıç, uç noktalar, sorun giderme. |
| [`FLEET.md`](FLEET.md) | Sağlayıcı filosu: yuvalar, sıra, cooldown, RPM, günlük kota, eşzamanlılık, failover, `/testapi`. |
| [`MODELS.md`](MODELS.md) | Model kimlikleri, bağlam/çıktı sınırları, ücretsiz katman kotaları. |
| [`ASK_API.md`](ASK_API.md) | `/v1/ask` sözleşmesi (`wait`/`done`/`problem`), dış sistem entegrasyonu. |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | Katmanlar, istek akışı, süreç içi durum, sağlık uçları. |
| [`RENDER.md`](RENDER.md) | Render Blueprint, Free plan, deploy sırası, log okuma. |
| [`FREE_FLEET_ARASTIRMA_2026_11_30.md`](FREE_FLEET_ARASTIRMA_2026_11_30.md) | Ücretsiz sağlayıcı envanteri ve kota matematiği (araştırma). |
| [`FREE_FLEET_ARASTIRMA_2027_01_01.md`](FREE_FLEET_ARASTIRMA_2027_01_01.md) | 2027-01 havuz araştırması: kartsız/kotalı 5 yeni sağlayıcı, elenen ölü rotalar, anahtar alma kılavuzu, doğrulama planı. |
| [`CODE_REVIEW_2027_01_01.md`](CODE_REVIEW_2027_01_01.md) | Kod incelemesi: düzeltilen kök nedenler (probe TimeoutError, kota parmak izi, yuva tablosu) ve sıradaki öneriler. |
| [`PLAN_REVIEW_2026_12_12.md`](PLAN_REVIEW_2026_12_12.md) | Eski sistemin sökümü (A) ve filo iyileştirmeleri (B) planının denetimi. |

## Arşiv (`docs/archive/`)

Bu belgeler **kaldırılan** hedef-site oturumu, cURL, cookie, reCAPTCHA ve otopilot
sistemini anlatır. Tarihsel kayıt ve ölçüm defteri olarak saklanıyorlar; bu
sürümde anlattıkları çoğu ayar ve uç nokta **yoktur**.

`ARCHITECTURE.md` · `RENDER.md` · `START_HERE.md` · `HANDOFF.md` ·
`TROUBLESHOOTING.md` · `LESSONS_2026_11_14.md` · `ROLLBACK_2026_11_16.md` ·
`AUTOPILOT.md` · `BIG_PICTURE.md` · `COOKIE_LIFECYCLE.md` · `MOBILE_CURL.md` ·
`TWO_ACCOUNTS.md` · `CONSUMERS.md` · `DELIVERY_REPORT.md` · `ENV_FULL.md` ·
`RATE_LIMIT_GUIDE.md` · `SESSION_FORENSICS.md` · `CAPTURE_TIMELINE.md` ·
`DENGE_VE_3_HESAP_ANALIZ.md` · `MERGE_TARGET.md` · `MERGE_INCELEME_2026_11_23.md` ·
`AUDIT_2026_11.md` · `DIS_ERISIM_VE_DEPLOY_DENETIMI.md` ·
`DEPLOY_DENETIM_2026_12_08.md` · `INTEGRATION_PROMPT.md` · `INDEX.md`

## Tek doğruluk kaynakları

| Konu | Dosya |
|---|---|
| Tüm ayarlar ve varsayılanları | `app/core/config.py` |
| Örnek ortam şablonu (testle denetlenir) | `.env.example`, `tests/test_env_example.py` |
| Render Blueprint | `render.yaml`, `tests/test_render_readiness.py` |
| Sanal modeller (`fleet`, `web`, `fast`, …) | `config/models.yaml` |
| Sağlayıcı varsayılanları ve çıktı tavanları | `app/providers/__init__.py`, `app/providers/catalog.py` |
| Kilit ve taban imaj | `requirements.lock`, `pyproject.toml`, `Dockerfile` |
