"""Uygulama yapılandırması — tek doğruluk kaynağı.

Tüm ayarlar ortam değişkenlerinden (veya .env dosyasından) okunur.
Hedef domain ve model kimlikleri KODA GÖMÜLMEZ; config'den gelir.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

UnsupportedParamPolicy = Literal["ignore", "hint", "error"]
RecaptchaProviderName = Literal["static", "noop", "browser", "external"]
RecaptchaVersion = Literal["v3", "enterprise"]
#: Tanımadığımız bir `model` dizesi geldiğinde ne yapılır.
#: `fallback` (varsayılan): istek **cevaplanır** — ad, filo gerçek model adlarına,
#: görev profiline ya da varsayılan kayda eşlenir ve seçim `x-apiwrapper-model`
#: başlığıyla istemciye bildirilir. `error`: OpenAI ile birebir aynı katı davranış
#: (`404 model_not_found`). Dışarıdan gelen isteği kesinlikle cevaplama hedefi
#: için üretim değeri `fallback`tir (bkz. `docs/SORUN_TESPIT_2026_12_02.md` S-01).
UnknownModelPolicy = Literal["fallback", "error"]

#: cURL içe aktarıcı ve hesap havuzu yalnızca aşağıda açıkça tanımlanan
#: soneksiz/_2/_3/_4 yuvalarını destekler. Araçların daha fazla yuvaya
#: "kaydedildi" deyip uygulamanın onları yok saymasını önlemek için tek kaynak.
MAX_ACCOUNT_SLOTS = 4


class Settings(BaseSettings):
    """Ortam değişkeni tabanlı ayarlar."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------------------------------------------------------------- server
    app_name: str = "ApiWrapper"
    app_version: str = "1.0.0"
    host: str = "0.0.0.0"
    port: int = 8000
    debug: bool = False
    log_level: str = "INFO"
    log_json: bool = True
    root_path: str = ""

    # ------------------------------------------------------------------ auth
    #: Yerel istemcilerin kullanacağı API anahtarları (virgülle ayrılmış).
    api_keys: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["sk-local-dev-key"]
    )
    #: True ise kimlik doğrulama tamamen devre dışı (yalnız güvenli yerel ağda).
    auth_disabled: bool = False

    # ------------------------------------------------------------------ CORS
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["*"])
    cors_allow_credentials: bool = False

    # ---------------------------------------------------------- provider fleet
    #: Sohbet, `/v1/ask`, Telegram ve otopilot Max trafiğini ücretsiz
    #: OpenAI-uyumlu sağlayıcılara yönlendir. Üretim varsayılanı açıktır;
    #: sağlayıcı yapılandırılmadıysa hedefe kaçmak yerine açık hata verir.
    fleet_enabled: bool = True
    #: True: hedef web sitesi normal API, `/v1/ask`, Telegram, otopilot Max ve
    #: keepalive için hiçbir koşulda kullanılmaz. Yalnız açık `agent` trafiğine
    #: izin verilir. Filo boş/arızalıysa hedefe düşmek yerine açık hata döner.
    target_agent_only: bool = True
    provider_order: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "groq-1",
            "nvidia-1",
            "cloudflare-1",
            "gemini-1",
            "groq-2",
            "nvidia-2",
            "cloudflare-2",
            "gemini-2",
        ]
    )
    fleet_timeout_seconds: float = 300.0
    #: Resmî limitler modele/hesaba göre değişir; canlı panel doğrulanana kadar
    #: hesap yuvası başına muhafazakâr yerel tavan.
    fleet_rpm_per_slot: int = 20
    #: Sağlayıcıların ücretsiz katmanları aynı değildir. Bu yerel tavanlar,
    #: panelde hesaba özel limit daha düşükse ayrıca düşürülmelidir.
    groq_rpm_per_slot: int = 10
    nvidia_rpm_per_slot: int = 5
    cloudflare_rpm_per_slot: int = 10
    gemini_rpm_per_slot: int = 5
    openrouter_rpm_per_slot: int = 10
    #: Dört seçili modelin ortak, güvenli çıktı zarfı. İstemcinin daha yüksek
    #: isteği sağlayıcıya gitmeden kırpılır; böylece failover 400 ile bozulmaz.
    fleet_max_output_tokens: int = 8192

    groq_api_key: str = ""
    groq_api_key_2: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_model: str = "openai/gpt-oss-120b"
    groq_model_2: str = "openai/gpt-oss-20b"

    nvidia_api_key: str = ""
    nvidia_api_key_2: str = ""
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_model: str = "meta/llama-3.3-70b-instruct"
    nvidia_model_2: str = "deepseek-ai/deepseek-v4-flash"

    cloudflare_api_key: str = ""
    cloudflare_account_id: str = ""
    cloudflare_api_key_2: str = ""
    cloudflare_account_id_2: str = ""
    cloudflare_base_url: str = (
        "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1"
    )
    cloudflare_model: str = "@cf/zai-org/glm-4.7-flash"
    cloudflare_model_2: str = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"

    gemini_api_key: str = ""
    gemini_api_key_2: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_model: str = "gemini-3.8-flash"
    gemini_model_2: str = "gemini-3.5-flash-lite"

    openrouter_api_key: str = ""
    openrouter_api_key_2: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_model: str = "nvidia/nemotron-3-ultra-550b-a55b:free"
    openrouter_model_2: str = "google/gemma-4-31b-it:free"

    # ------------------------------------------------------------ web search
    #: `model="web"` (ve Telegram `/web`) için ücretsiz gerçek zamanlı web arama.
    #: En az bir sağlayıcı anahtarı verildiğinde aktifleşir; sonuçlar mevcut
    #: ücretsiz LLM filosuna kompakt bağlam olarak verilir.
    exa_api_key: str = ""
    exa_api_key_2: str = ""
    tavily_api_key: str = ""
    tavily_api_key_2: str = ""
    serper_api_key: str = ""
    web_search_order: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "exa-1",
            "tavily-1",
            "exa-2",
            "tavily-2",
            "serper-1",
        ]
    )
    web_search_max_results: int = 5
    web_search_timeout_seconds: float = 12.0

    # -------------------------------------------------------------- upstream
    #: Tarayıcıdan kopyalanan tam cURL. Render gibi ortamlarda secret olarak
    #: verilir; doluysa aşağıdaki ayrı upstream alanlarının yerine başlangıçta
    #: ayrıştırılır. Ham değer loglanmaz veya diske yazılmaz.
    upstream_curl: str = ""
    #: 2.–4. hesabın tam cURL'ü (isteğe bağlı, aynı servisin **başka** hesabı).
    #: Boşsa servis tek hesapla eskisi gibi çalışır. Doluysa o hesabın kimliği
    #: (çerez/token, tarayıcı başlıkları, statik captcha token'ı) bu cURL'den
    #: okunur; akış yolu, `mode` gibi ortak alanlar 1. hesabın cURL'ünden gelir.
    #: İstekler hesaplar arasında eşit bölünür (bkz. `app/services/lanes.py`).
    upstream_curl_2: str = ""
    upstream_curl_3: str = ""
    upstream_curl_4: str = ""
    #: Örn. "example-llm.com" (şemasız!). Zorunlu alan.
    target_domain: str = "localhost"
    upstream_scheme: Literal["https", "http"] = "https"
    #: Stream uç noktası şablonu. `{chat_id}` yer tutucusu varsa doldurulur;
    #: yoksa yol olduğu gibi kullanılır (kimlik yalnızca gövdede taşınıyor demektir).
    #: Varsayılan eski bir uçtur; tarayıcı cURL'ünden `scripts/curl_to_env.py` ile
    #: alınmalıdır — aksi halde upstream HTTP 404 döner.
    upstream_stream_path: str = "/nextjs-api/stream/post-to-evaluation/{chat_id}"
    #: Tarayıcıdaki sohbet sayfası yolu (referer üretimi için).
    upstream_referer_path: str = "/c/{chat_id}"
    #: Gövdeye yazılacak `mode` alanı (örn. "direct-battle"). Boşsa alan
    #: gönderilmez — gözlenen hedef alanı zorunlu tutuyor, boşsa `400 ZodError`.
    #: `UPSTREAM_CURL` doluyken bu ayar env'den **okunmaz**: değer cURL'ün
    #: gövdesinden gelir; gövdede `mode` yoksa alan boşa sıfırlanır
    #: (`curl_runtime.apply_upstream_curl`). Env değeri yalnız cURL'süz
    #: (parça parça) kurulumda kullanılır. Aynısı `upstream_stream_path` için de
    #: geçerlidir: cURL varsa yol cURL'ün adresinden okunur.
    upstream_mode: str = ""
    #: Gövdedeki reCAPTCHA alanının adı. Hedefe göre "recaptchaV3Token" veya
    #: "recaptchaV2Token" olabilir; tarayıcı isteğinden birebir kopyalayın.
    upstream_recaptcha_field: str = "recaptchaV3Token"
    #: Accept-Language başlığı (tarayıcınızın gönderdiğiyle aynı olmalı).
    upstream_accept_language: str = "en-US,en;q=0.9"
    upstream_user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
    )
    #: Ham Cookie başlığı (oturum gerekiyorsa).
    upstream_cookie: str = ""
    #: Doğrudan bearer token. Verilirse çerezden ayıklamaya gerek kalmaz (en yüksek öncelik).
    upstream_access_token: str = ""
    #: Çerezden okunan yenileme anahtarı (kalıcı tarayıcı girişi yazar).
    upstream_refresh_token: str = ""
    #: Cookie içinden `access_token` ayıklanıp `Authorization: Bearer` olarak eklensin mi?
    #: Varsayılan False: tarayıcı cURL'inde bu başlık yoksa eklemek parmak izini bozar.
    #: Hedef 401 döndürüyorsa true yapın.
    upstream_auth_from_cookie: bool = False
    #: Token'ın aranacağı çerez adları (virgülle ayrılmış). Boşsa sezgisel arama yapılır.
    upstream_token_cookie_names: Annotated[list[str], NoDecode] = Field(default_factory=list)
    #: Authorization başlığının şeması. Boş bırakılırsa token ham olarak gönderilir.
    upstream_auth_scheme: str = "Bearer"
    #: Token süresi dolmuşsa uyar (JWT `exp`); istek yine de denenir.
    upstream_warn_on_expired_token: bool = True
    #: Ek başlıklar, "K1=V1;K2=V2" biçiminde.
    upstream_extra_headers: str = ""
    upstream_proxy: str | None = None
    upstream_verify_tls: bool = True
    upstream_http2: bool = True

    # ------------------------------------------- deployment (sürüm) kanaryası
    #: `x-deployment-id` / `x-arena-web-deployment` gibi sürüm damgalarını
    #: upstream'in kendi sayfasından okuyup tazele. Kapalıysa `UPSTREAM_CURL`'deki
    #: donmuş değer kullanılır (eski davranış).
    deployment_id_refresh_enabled: bool = True
    #: Okunan değerin önbellek ömrü (saniye). Her istekte sayfa okunmaz.
    deployment_id_ttl_seconds: float = 1800.0
    #: Damganın okunacağı yol (ana sayfa yeterlidir).
    deployment_probe_path: str = "/"
    #: Kanarya okuması için zaman aşımı (saniye).
    deployment_probe_timeout: float = 8.0
    #: 409 `refresh_required` alınınca damga zorla yenilenip istek bir kez
    #: tekrar edilsin mi? (Tekrar edilen istek mevcut retry bütçesinden bir yuva
    #: kullanır; 409 zaten nadirdir.)
    deployment_id_auto_retry: bool = True

    # --------------------------------------------------------------- quota
    #: Upstream'in hesap kısıtlamasını bildiren metin işaretleri (virgülle ayrılmış).
    #: İşaretler **ayırt edici ifadeler** olmalı: "rate limit" gibi genel sözler bir
    #: modelin meşru cevabında da geçebileceği için düz metin taramasında yanlış
    #: alarm üretir. Hedef servisin gerçek mesajını gözlemlediğinizde buraya birebir
    #: yazın (örn. "upstream limit reached").
    #:
    #: Varsayılan liste canlı sürümle (`03aca2c`) **birebir aynıdır** ve bilerek
    #: öyle tutulur: liste, upstream'e bir isteğin kaç kez gönderileceğini belirler
    #: (kota sayılan 429 tekrar denenmez, sayılmayan denenir). 18 Kasım 2026'da
    #: görülen `{"error":"daily spend limit reached"}` gövdesi bu listede **yoktur**;
    #: o 429 canlıdaki gibi tekrar denenir. Kota olarak tanınması istenirse kod
    #: değişmez, operatör env'e tam listeyi yazar (liste varsayılanın YERİNE geçer):
    #: `.env.example` → `UPSTREAM_LIMIT_MARKERS`, docs/LESSONS §16.6 ve §20.
    upstream_limit_markers: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "upstream limit reached",
            "message limit reached",
            "conversation limit reached",
            "daily limit reached",
            "usage limit reached",
            "quota exceeded",
            "rate limit exceeded",
            "too many requests",
        ]
    )
    #: Yanıtın ilk kaç karakterinde düz metin kota taraması yapılsın. 0 = kapalı.
    #: Uçlar kısıtlama mesajını bazen hata olayı yerine metin delta'sı olarak
    #: gönderir; varsayılan kapalılık yanlış alarm riskini sıfırda tutar.
    quota_text_scan_chars: int = 0

    # --------------------------------------------------------- account pool
    #: Hesap yuvaları. `scripts/curl_to_env.py` 1. cURL'ü soneksiz (yukarıdaki)
    #: anahtarlara, sonraki cURL'leri `_2`, `_3`, `_4` soneksli anahtarlara yazar.
    #: pydantic-settings yalnızca **tanımlı** alanları okuduğu için yuvalar burada
    #: açıkça bildirilir. Daha fazla hesap gerekirse aynı kalıp devam ettirilir
    #: (veya `config/accounts.yaml` desteği eklenir).
    upstream_account_name: str = ""

    upstream_cookie_2: str = ""
    target_domain_2: str = ""
    upstream_access_token_2: str = ""
    upstream_auth_from_cookie_2: bool = False
    upstream_auth_scheme_2: str = "Bearer"
    upstream_token_cookie_names_2: Annotated[list[str], NoDecode] = Field(default_factory=list)
    upstream_user_agent_2: str = ""
    upstream_accept_language_2: str = ""
    upstream_referer_path_2: str = ""
    recaptcha_static_token_2: str = ""
    upstream_account_2_name: str = ""

    upstream_cookie_3: str = ""
    target_domain_3: str = ""
    upstream_access_token_3: str = ""
    upstream_auth_from_cookie_3: bool = False
    upstream_auth_scheme_3: str = "Bearer"
    upstream_token_cookie_names_3: Annotated[list[str], NoDecode] = Field(default_factory=list)
    upstream_user_agent_3: str = ""
    upstream_accept_language_3: str = ""
    upstream_referer_path_3: str = ""
    recaptcha_static_token_3: str = ""
    upstream_account_3_name: str = ""

    upstream_cookie_4: str = ""
    target_domain_4: str = ""
    upstream_access_token_4: str = ""
    upstream_auth_from_cookie_4: bool = False
    upstream_auth_scheme_4: str = "Bearer"
    upstream_token_cookie_names_4: Annotated[list[str], NoDecode] = Field(default_factory=list)
    upstream_user_agent_4: str = ""
    upstream_accept_language_4: str = ""
    upstream_referer_path_4: str = ""
    recaptcha_static_token_4: str = ""
    upstream_account_4_name: str = ""

    #: Upstream'in hesap başına izin verdiği tahmini mesaj sayısı (kayan pencere).
    #: Bu bir **gözlemdir**: isteği engellemez, hesap seçimini de belirlemez
    #: (bölüşüm `app/services/lanes.py` içindedir). Kilitlerden öğrenilen tavanla
    #: (`learned_limit`) birlikte `/v1/admin/accounts` çıktısında görünür.
    account_msg_budget: int = 15
    #: Kota penceresinin uzunluğu (saniye). Hedef 20 dk kilitliyorsa 1200.
    account_quota_window_seconds: float = 1200.0
    #: Bütçenin bir mesaj artması için gereken üst üste "temiz pencere" sayısı
    #: (AIMD'nin toplama artırma adımı). Düşük değer limite hızlı yaklaşır ama
    #: kilit riskini artırır.
    account_budget_growth_streak: int = 3
    #: Kilit algılanan hesabın dinlendirme süresi (saniye).
    account_cooldown_seconds: float = 1200.0
    #: Tek bir istemci isteğinde en fazla kaç kez hesap değiştirilsin.
    account_max_switches: int = 2
    #: Birden çok hesap varken arızalı hesabın işi çalışan hesaba verilsin mi?
    #: True (varsayılan): arızalı hesap yeni istek almaz; kimlik/kota/captcha
    #: reddi alan istek cevap gönderilmeden çalışan hesaba taşınır. False: katı
    #: bölüşüm — her hesap yalnız kendi payını işler, arızalı hesabın payı
    #: hata/"problem" alır. Tek hesapta etkisizdir.
    account_failover: bool = True

    # -------------------------------------------------------------- timeouts
    connect_timeout: float = 10.0
    read_timeout: float = 300.0
    write_timeout: float = 30.0
    pool_timeout: float = 10.0
    #: Tek bir upstream isteği için toplam üst sınır (saniye).
    total_request_timeout: float = 600.0
    #: İki token arasında izin verilen en uzun sessizlik.
    stream_idle_timeout: float = 120.0

    # ------------------------------------------------------------- keepalive
    #: 0 = kapalı. Sentetik non-stream completion'ın aralığı (saniye). Canlıda
    #: denenmiş değerler: 600 (ep3: ~28 saat kesintisiz; günde ~144 probe kota harcar)
    #: ve 3600 (docs/ROLLBACK §12). Daha uzun aralık ölçülmedi.
    #: Süreç ayaktayken çalışır; upstream oturumunu yenileme garantisi değildir.
    upstream_keepalive_interval_seconds: float = 0.0
    upstream_keepalive_model: str = "max"
    #: İlk probe'un gecikmesi (saniye). Deploy sonrası durumu bir saat bekleyip
    #: öğrenmemek için varsayılan 60 sn: servis ayağa kalktıktan hemen sonra
    #: uçtan uca tek bir kontrol yapılır.
    upstream_keepalive_initial_delay_seconds: float = 60.0
    #: Aralığa eklenecek rastgele sapma (saniye, ±). Tam saatte atılan istek
    #: deseni "insan davranışı"ndan daha düzenli olduğu için jitter uygulanır.
    upstream_keepalive_jitter_seconds: float = 300.0
    #: Günde bir kez `stream: true` ile gerçek akış yolunu dene (0 = kapalı).
    #: Non-stream probe, streaming ucundaki bir kırılmayı (SSE/parçalama) görmez.
    upstream_keepalive_stream_smoke_interval_seconds: float = 86400.0
    #: True ise probe yalnız hesap **boştayken** atılır: aralık, o hesabın son
    #: başarılı gerçek isteğinden sayılır (istek 13.00'te geldiyse ve başka istek
    #: gelmediyse probe 14.00'te atılır; araya istek girdikçe ertelenir). Gerçek
    #: istek oturumu zaten tazelediği için probe kotayı boşuna harcamaz. İki
    #: hesapta her hesabın sayacı ayrıdır.
    upstream_keepalive_skip_when_active: bool = True

    # ---------------------------------------------------------- istek sırası
    #: Upstream'e giden tamamlamalar sıraya alınsın mı? Açıkken **hesap başına**
    #: aynı anda yalnız bir istek işlenir (dış sistem, Telegram mesajları ve probe
    #: aynı sırayı paylaşır); diğerleri geliş sırasıyla bekler. Tek hesapta bu,
    #: bütün trafiğin tek sırası demektir; iki hesapta her hesabın kendi sırası
    #: vardır ve hesaplar birbirini beklemez.
    request_queue_enabled: bool = False
    #: Bir istek bitince sıradaki, bu aralıktan rastgele seçilen süre (saniye)
    #: kadar bekletilir. Yalnız upstream'e gerçekten gidilmiş isteklerden sonra
    #: uygulanır; yerelde reddedilen istek sırayı bekletmez.
    request_gap_min_seconds: float = 0.0
    request_gap_max_seconds: float = 0.0
    #: Bir hesabın sırasında aynı anda bekleyebilecek en fazla istek (0 =
    #: sınırsız). Dolunca yeni istek beklemeden reddedilir (`queue_full`).
    request_queue_max_waiting: int = 20
    #: Emniyet supabı: bir istek sırayı bundan uzun tutarsa (sızmış slot) sıra
    #: kendini kurtarır ve bir sonrakine geçer.
    request_queue_max_hold_seconds: float = 1800.0

    # ----------------------------------------------- /v1/ask (otomatik sistem)
    #: İlk "bekle" işaretinin gecikmesi (saniye). Cevap bu sürede gelirse hiç
    #: "bekle" gönderilmez.
    ask_first_wait_seconds: float = 30.0
    #: İlk işaretten sonra "bekle" tekrarının aralığı (saniye).
    ask_wait_interval_seconds: float = 15.0
    #: **İstek başına** işlem süresi sınırı (saniye). Sıra beklemesi sayılmaz;
    #: saat, isteğin sırası gelip upstream'e gönderildiği anda başlar.
    ask_request_timeout_seconds: float = 180.0
    #: Bir isteğin sırada bekleyebileceği en uzun süre (saniye, 0 = sınırsız).
    #: Aşılırsa karşı sisteme "problem" denir ki alarm süresiz gecikmesin.
    ask_max_queue_wait_seconds: float = 600.0
    #: Ciddi bir arızadan sonra yeni isteklere bu süre boyunca **upstream'e
    #: gitmeden** "problem" denir; süre dolunca tek istek deneme olarak geçer.
    #: 0 = bekletme yok (her istek denenir).
    ask_problem_hold_seconds: float = 300.0
    #: `/v1/ask` isteğinde `model` verilmezse kullanılacak model (boş = varsayılan).
    ask_default_model: str = "fleet"
    #: **Yalnız `/v1/ask` için** geçerli ek anahtarlar (virgülle ayrılmış). Karşı
    #: sisteme buradan anahtar verin: o anahtar sohbet ve yönetim (`/v1/admin/*`)
    #: uçlarında geçersizdir. `API_KEYS` içindeki anahtarlar `/v1/ask`'te de
    #: çalışmaya devam eder. Boş = ek anahtar yok.
    ask_api_keys: Annotated[list[str], NoDecode] = Field(default_factory=list)
    #: `/v1/ask` isteği başına izin verilen en fazla karakter sayısı (0 = yalnız
    #: küresel `MAX_PROMPT_CHARS`). Örn. 7500 -> dışarıdan gelen dev metinleri
    #: sağlayıcıya göndermeden reddeder.
    ask_max_prompt_chars: int = 0
    #: `/v1/ask` ucuna UTC gün başına izin verilen en fazla istek sayısı
    #: (0 = sınırsız). Örn. 15 -> günde 15 mesaj üstü erken 429 alır.
    ask_daily_limit: int = 0
    #: `/v1/ask` yanıtı için opsiyonel çıktı token üst sınırı (0 = genel filo zarfı).
    #: Dış projede thinking/çıktı israfını kısmak için örn. `1500` veya `2048` verilebilir.
    ask_max_output_tokens: int = 0

    # ---------------------------------------------------------------- alerts
    #: Telegram üzerinden arıza bildirimi. Bot token'ı ve bildirim sohbeti
    #: (TELEGRAM_ALERT_CHAT_ID veya ilk allowlist kaydı) yoksa sessizce kapalıdır.
    telegram_alerts_enabled: bool = True
    #: Aynı arıza kodu bu süre boyunca **tekrar** bildirilmez (saniye).
    #: Durum değişimleri (yeni kod / düzelme) bu sınırı beklemez; bu yalnızca
    #: "aynı arıza sürüyor" hatırlatmasını seyreltir. 0 = her probe'da bildir.
    telegram_alert_repeat_seconds: float = 21600.0

    # ----------------------------------------------------------- health/docs
    #: `/health` çıktısında upstream host'u görünsün mü? Varsayılan kapalı:
    #: uç nokta kimlik doğrulamasızdır ve sağlayıcı adresini sızdırmamalıdır.
    health_expose_upstream: bool = False
    #: `/metrics` için API anahtarı istensin mi? Varsayılan kapalı (mevcut
    #: kurulumları bozmamak için); herkese açık ortamda açılması önerilir.
    metrics_require_auth: bool = True

    # ----------------------------------------------------------------- pools
    max_connections: int = 200
    max_keepalive_connections: int = 50
    #: Upstream'e aynı anda gidebilecek istek sayısı.
    max_concurrent_upstream: int = 32

    # ----------------------------------------------------------------- retry
    retry_max_attempts: int = 3
    retry_base_delay: float = 0.5
    retry_max_delay: float = 8.0

    # ------------------------------------------------------- circuit breaker
    breaker_enabled: bool = True
    breaker_failure_threshold: int = 5
    breaker_reset_timeout: float = 30.0

    # ------------------------------------------------------------ rate limit
    rate_limit_enabled: bool = True
    #: Dakikadaki istek sayısı (anahtar başına).
    rate_limit_rpm: int = 120
    #: Ani yük için kova kapasitesi.
    rate_limit_burst: int = 30

    # ----------------------------------------------------------------- input
    max_body_bytes: int = 4 * 1024 * 1024
    max_messages: int = 400
    # Yaklaşık 128K bağlamlı üç sağlayıcıda da güvenli kalacak karakter zarfı;
    # gerçek token oranı dil ve modele göre değiştiği için bilinçli olarak düşüktür.
    max_prompt_chars: int = 240_000
    unsupported_params: UnsupportedParamPolicy = "ignore"

    # ------------------------------------------------------------- recaptcha
    recaptcha_provider: RecaptchaProviderName = "static"
    recaptcha_static_token: str = ""
    recaptcha_token_ttl: float = 100.0
    #: external sağlayıcı için: token döndüren HTTP uç noktası.
    recaptcha_external_url: str = ""
    recaptcha_external_api_key: str = ""
    recaptcha_external_timeout: float = 60.0
    #: browser (Playwright) sağlayıcı için. Enterprise hedeflerde hem betik
    #: hem de `grecaptcha.enterprise.execute()` API'si kullanılır.
    recaptcha_site_key: str = ""
    recaptcha_version: RecaptchaVersion = "v3"
    recaptcha_action: str = "chat"
    recaptcha_browser_timeout: float = 45.0

    # --------------------------------------------------------------- session
    session_ttl: float = 1800.0
    session_cache_size: int = 1024
    #: True ise her istek için yeni chat_id üretilir (durumsuz mod).
    session_stateless: bool = True
    #: True ise istemci `conversation_id` göndermese bile aynı istemci (API anahtarı)
    #: için upstream sohbeti yeniden kullanılır; `session_stateless` bu modda yok
    #: sayılır. OpenAI-uyumlu istemciler (Continue, Cursor, OpenAI SDK) şema dışı
    #: `conversation_id` alanını gönderemediği için tek sohbetten ilerlemenin yolu bu.
    session_reuse: bool = False
    #: Bir upstream sohbeti en fazla bu kadar istek taşısın; sonra yeni sohbet açılır.
    #: 0 = mesaj sayısı sınırı yok (yalnız `session_ttl` geçerli).
    session_rotate_after_messages: int = 35
    #: Bir upstream sohbeti en fazla bu kadar saniye kullanılsın. 0 = yaş sınırı yok.
    session_rotate_after_seconds: float = 0.0

    # ------------------------------------------------------------ rotasyon
    #: Hesap rotasyonu: isteğin **hangi hesaba** gideceğini yük dengesi yerine
    #: sıra belirler. Varsayılan kapalı → davranış eskisiyle birebir aynıdır.
    #: Açıkken upstream istek biçimi (gövde/başlık/akış) **değişmez**; yalnız
    #: hesap seçimi değişir (bkz. `app/services/account_rotation.py`).
    account_rotation_enabled: bool = False
    #: "round_robin" (sıra) | "weighted" (ağırlıklı) | "least_loaded" (eski yük dengesi)
    account_rotation_mode: str = "round_robin"
    #: Rotasyona katılacak yuvalar (boş = tümü). Örn. "1,2": yedek yuva (3)
    #: gündüz trafiğine karışmaz, "birinci hesap tamamen bitmesin" korunur.
    account_rotation_strict_slots: Annotated[list[int], NoDecode] = Field(
        default_factory=list
    )
    #: Hiçbir Max isteği almayacak yuvalar. Örn. "3": gece Agent hesabı.
    account_rotation_excluded_slots: Annotated[list[int], NoDecode] = Field(
        default_factory=list
    )
    #: Gece Agent projesinin yuvası; bu yuva Max isteklerinden dışlanır.
    account_rotation_agent_slot: int = 0
    #: Ağırlıklar: "1:2,2:1" → 1. yuva iki katı iş alır (mode="weighted").
    account_rotation_weights: str = ""

    # --------------------------------------------------------------- roller
    #: Yuva rolleri: `"1:max,2:max,3:agent"`. Hesap **kapatılmaz**; yalnız o
    #: yuvanın ne iş yapacağı belirlenir:
    #: `max`   = gündüz `max` trafiği (rotasyona katılır)
    #: `spare` = açık ve sıcak bekler, gündüz trafiği almaz (acil yedek)
    #: `agent` = Agent Mode projesinin hesabı; `max` trafiği almaz, keepalive
    #:           yapılmaz (o pencere Agent'ın hakkı). cURL yuvada kalır.
    #: Boş = rol sistemi kapalı, tüm yuvalar eşit (eski davranış).
    account_slot_roles: str = ""

    # --------------------------------------------------------------- models
    models_file: str = "config/models.yaml"
    #: Tanımadığımız `model` dizesi: `fallback` = isteği cevapla (varsayılan),
    #: `error` = katı `404 model_not_found`. Dış istemciler `base_url` + anahtarı
    #: doğru bilip `model` alanına `gpt-4o`, `claude-3-5-sonnet` gibi bu kapının
    #: tanımadığı bir ad yazdığında isteğin düşmemesi için `fallback` şarttır.
    unknown_model_policy: UnknownModelPolicy = "fallback"
    #: Filo yuvalarının **gerçek** model adları (`GROQ_MODEL`, `NVIDIA_MODEL` …)
    #: `GET /v1/models` vitrinine ve çözümlemeye eklensin mi? Açıkken istemci
    #: `model="meta/llama-3.3-70b-instruct"` diyerek tam olarak o modeli (ve onun
    #: iki hesap yuvasını) seçebilir; kapalıyken yalnız sanal profiller görünür.
    expose_fleet_models: bool = True

    # -------------------------------------------------------------- metrics
    metrics_enabled: bool = True

    # ------------------------------------------------------------- autopilot
    #: Otopilot koşu kayıtlarının (fikir, hafıza, tur istatistikleri — secret
    #: içermez) diske yazılacağı klasör. Boşsa kayıtlar yalnız bellekte tutulur
    #: ve süreç yeniden başlayınca kaybolur. Render Free'de restart olağan
    #: olduğu için kalıcı disk bağlandıysa burası verilmelidir; yarıda kalan
    #: koşular `stopped` olarak geri yüklenir ve Telegram'da `/devam` ile aynı
    #: Agent sohbetinde sürdürülebilir (`app/autopilot/manager.py`).
    autopilot_state_dir: str = ""
    #: Otopilotun Telegram'a **ilerleme güncellemesi** (tur başlangıcı, kalp
    #: atışı) yazma aralığı (sn). Varsayılan 30 dk: tur ~5 dk sürerken her tur
    #: için ayrı mesaj saatte onlarca bildirim üretiyordu. 0 = eski davranış.
    #: Kritik mesajlar (plan, kabul, duraklatma, hata, teslim raporu) freni beklemez.
    autopilot_telegram_update_gap_seconds: float = 1800.0
    #: Faz/hedef değişimi gibi ara dönüm noktalarının en sık yazılma aralığı (sn).
    autopilot_telegram_milestone_gap_seconds: float = 600.0
    #: Max karar motoru üst üste cevap veremezse koşu **ölmez**: bu süre (sn)
    #: boyunca soğuma takvimi döngüye alınıp beklenir; süre dolunca koşu
    #: `failed` değil `stopped` olur ve `/devam` ile aynı yerden sürer.
    #: 0 = sabırsız (takvim bir kez tükenince duraklat).
    autopilot_max_bridge_patience_seconds: float = 10800.0
    #: Agent turu geçici hatayla düştüğünde (ağ kopması, 502/503, akış kesintisi)
    #: koşunun bekleme bütçesi (sn). Dolunca koşu `failed` değil `stopped` olur,
    #: `/devam` ile sürer. 0 = eski davranış (2 hızlı deneme sonra dur).
    autopilot_agent_patience_seconds: float = 1800.0
    #: Otopilotun karar üreteci. **Varsayılan `local`**: Max (dış LLM/köprü)
    #: olmadan, `app/autopilot/local_engine.py` içindeki sistematik aşama
    #: motoru karar verir. Böylece 429, boş yanıt, model bulunamaması, WAF
    #: bloğu gibi basit sorunlar koşuyu durdurmaz. `in_process` süreç içi
    #: CompletionService'i, `external_http` uzaktaki Max köprüsünü kullanır
    #: (ikisi de opsiyonel/deney amaçlı, eski davranış).
    autopilot_decision_mode: Literal["local", "in_process", "external_http"] = "local"
    #: DENEY ANAHTARI (varsayılan kapalı): `true` ise Max↔Agent aynı-hesap
    #: koruması engellemek yerine uyarıya dönüşür. Etkilenen 4 nokta:
    #: `inspect-curl` (`same_account_conflict`), `agent-probe` (`conflict`),
    #: koşu başlatma/sürdürme (`SameAccountError`) ve Max yuvası yazma/takas
    #: ("Otopilot Agent projesinde"). Aynı Google hesabı iki modda birden
    #: kullanılınca oturumlar birbirini düşürebilir; deney bitince kaldırın.
    allow_same_account_agent_max: bool = False

    # ----------------------------------------------------------- validators
    @field_validator(
        "account_rotation_strict_slots",
        "account_rotation_excluded_slots",
        mode="before",
    )
    @classmethod
    def _parse_slot_list(cls, v: object) -> object:
        """`"1,2"` / `[1,2]` / `""` → `[1, 2]` (NoDecode olduğu için elle).

        Bozuk değer **rotasyonu kapatmaz**: ayıklanır ve loglanabilir hale gelir;
        aksi halde tek yazım hatası tüm rotasyonu sessizce öldürürdü.
        """
        if v is None or v == "":
            return []
        if isinstance(v, str):
            items: list[object] = [
                part for part in v.replace(" ", "").split(",") if part
            ]
        elif isinstance(v, (list, tuple)):
            items = list(v)
        else:
            return []
        out: list[int] = []
        for item in items:
            # `object` → int dönüşümü mypy'de dar değil; `str()` ile açıkça
            # int'e çevrilebilir metne indirgenir, sonra ayıklanır.
            try:
                out.append(int(str(item).strip()))
            except (TypeError, ValueError):
                continue
        return out

    @field_validator(
        "api_keys",
        "ask_api_keys",
        "cors_origins",
        "provider_order",
        "web_search_order",
        "upstream_token_cookie_names",
        "upstream_token_cookie_names_2",
        "upstream_token_cookie_names_3",
        "upstream_token_cookie_names_4",
        "upstream_limit_markers",
        mode="before",
    )
    @classmethod
    def _split_csv(cls, v: object) -> object:
        """Virgülle ayrılmış listeyi (veya JSON dizisini) listeye çevirir."""
        if isinstance(v, str):
            text = v.strip()
            if text.startswith("[") and text.endswith("]"):
                import json

                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, list):
                    return [str(item).strip() for item in parsed if str(item).strip()]
            return [item.strip() for item in text.split(",") if item.strip()]
        return v

    @field_validator(
        "groq_model",
        "nvidia_model",
        "cloudflare_model",
        "gemini_model",
        "openrouter_model",
        mode="before",
    )
    @classmethod
    def _default_if_blank_primary_model(
        cls, v: object, info: ValidationInfo
    ) -> object:
        """Render'da boş bırakılan `sync: false` model alanını sistem varsayılanına düşürür."""
        if isinstance(v, str) and not v.strip() and info.field_name:
            return cls.model_fields[info.field_name].default
        return v

    @field_validator(
        "target_domain",
        "target_domain_2",
        "target_domain_3",
        "target_domain_4",
        mode="before",
    )
    @classmethod
    def _strip_scheme(cls, v: object) -> object:
        """Şema, tırnak, sondaki slash ve yol kısmını temizler."""
        if isinstance(v, str):
            v = v.strip().strip('"').strip("'").strip()
            for prefix in ("https://", "http://"):
                if v.startswith(prefix):
                    v = v[len(prefix) :]
            v = v.rstrip("/")
            # Yanlislikla tam URL yapistirilmissa yol kismini at.
            if "/" in v:
                v = v.split("/", 1)[0]
        return v

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, v: object) -> object:
        return v.upper() if isinstance(v, str) else v

    # ------------------------------------------------------------ computed
    @property
    def base_url(self) -> str:
        return f"{self.upstream_scheme}://{self.target_domain}"

    @property
    def origin(self) -> str:
        return self.base_url

    @staticmethod
    def _join_url(base: str, path: str, chat_id: str) -> str:
        """Yolu birleştirir; `{chat_id}` varsa yerleştirir, yoksa yolu olduğu gibi bırakır.

        `.format()` kullanılmaz: yoldaki başka `{...}` süslü parantezleri KeyError
        üretmesin ve yer tutucusu olmayan uçlar (create-evaluation) bozulmasın.
        """
        path = (path or "/").strip() or "/"
        if not path.startswith("/") and not path.startswith("?"):
            path = "/" + path
        if "{chat_id}" in path:
            path = path.replace("{chat_id}", chat_id)
        return f"{base}{path}"

    def stream_url(self, chat_id: str) -> str:
        return self._join_url(self.base_url, self.upstream_stream_path, chat_id)

    def referer_url(self, chat_id: str) -> str:
        return self._join_url(self.base_url, self.upstream_referer_path, chat_id)

    # ------------------------------------------- kalıcı tarayıcı girişi
    #: Sunucudaki Chromium siteye mail+şifre ile girip çerezi tazelesin mi?
    #: **Kapalı kalmalı.** Bu hedefte işe yaramadığı ölçüldü: e-posta + şifre
    #: oturumunun istekleri `recaptcha_rejected` alıyor, çalışan oturumlar Google
    #: girişiyle alınıyor (docs/LESSONS §15.1) ve sunucunun girişi çalışan oturumla
    #: çakışır (§1). "Oturum ~3 saatte düşer" varsayımı da ölçümle çürütüldü
    #: (3-28+ saat; docs/ROLLBACK §12.2). Kod kayıt değeriyle duruyor.
    upstream_login_enabled: bool = False
    #: Siteye giriş e-postası (secret değil).
    upstream_login_email: str = ""
    #: Site giriş şifresi. Yalnız env'den okunur, loglanmaz.
    upstream_login_password: str = ""
    #: Giriş ekranının yolu (ör. `/login`). Boşsa hedef kökü kullanılır.
    upstream_login_path: str = ""
    #: Çerez kontrol/tazeleme aralığı (saniye).
    upstream_login_interval_seconds: float = 600.0
    #: Kalıcı Chromium profil dizini (Render'da disk kalıcı değil, boş bırakın).
    upstream_browser_profile_dir: str = ""

    def login_url(self) -> str:
        """Giriş ekranının tam adresi (``UPSTREAM_LOGIN_PATH`` boşsa kök)."""
        path = (self.upstream_login_path or "").strip()
        if not path:
            return self.base_url
        return self._join_url(self.base_url, path, "")

    def parsed_extra_headers(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for part in self.upstream_extra_headers.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            key, _, value = part.partition("=")
            key, value = key.strip(), value.strip()
            if key:
                out[key] = value
        return out


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Süreç ömrü boyunca tek Settings örneği."""
    return Settings()
