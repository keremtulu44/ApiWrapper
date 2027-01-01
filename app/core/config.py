"""Uygulama yapılandırması — tek doğruluk kaynağı.

Ayarlar ortam değişkenlerinden (veya .env dosyasından) okunur. Tek istisna
sağlayıcı model adlarıdır: onlar yalnız bu dosyadaki varsayılanlardan gelir
(`MODEL_FIELDS`), ortam değişkeni onları değiştiremez.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationInfo, field_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

#: `STATE_DIR` boşken kullanılan varsayılan. Render free planda `/tmp` süreçle
#: birlikte gider; kalıcılık garantisi yoktur ama hiç yazmamaktan iyidir.
DEFAULT_STATE_DIR = "/tmp/apiwrapper-state"

UnsupportedParamPolicy = Literal["ignore", "hint", "error"]

#: Sağlayıcı başına **yuva sayısı**. Model alan adlarını ve filo yuvalarını bu
#: tablo belirler: tek yuvalı sağlayıcıda `*_model_2` yoktur (olursa okunmaz).
#: Sıra, `provider_order` varsayılanının da sırasıdır.
PROVIDER_SLOTS: dict[str, int] = {
    "groq": 2,
    "nvidia": 2,
    "cloudflare": 2,
    "gemini": 2,
    "openrouter": 2,
    "zai": 2,
    "requesty": 2,
    "cohere": 1,
    "kilo": 1,
    "pollinations": 1,
}

#: `PROVIDER_ORDER` kod varsayılanı: hız/güç ana yuvaları önde, kartsız
#: yedekler arkada. `openrouter-1/2` bilinçli olarak **listede yok** — o
#: yuvalar `auto_attach` sayesinde anahtar göründüğünde kuyruğun sonuna eklenir.
DEFAULT_PROVIDER_ORDER: tuple[str, ...] = (
    "groq-1",
    "nvidia-1",
    "cloudflare-1",
    "gemini-1",
    "groq-2",
    "nvidia-2",
    "cloudflare-2",
    "gemini-2",
    "zai-1",
    "requesty-1",
    "zai-2",
    "cohere-1",
    "requesty-2",
    "kilo-1",
    "pollinations-1",
)

#: Yuva adı biçimi: `groq-1`, `groq 2`, `groq` (2026-12 öncesi çıplak sağlayıcı adı).
_SLOT_NAME = re.compile(r"^([a-z][a-z0-9]*)[ _-]?(\d*)$")


def normalize_slot_name(value: str) -> str:
    """Eski/bozuk yuva yazımını geçerli ada çevirir; çeviremiyorsa aynen döner.

    `FleetRouter` sıradaki adı `by_name` ile süzüyor: eşleşmeyen ad **sessizce**
    eleniyordu. Panelde 2026-12'den kalma `PROVIDER_ORDER=groq,nvidia,...` duruyorsa
    sonuç "hiç yuva yok" = her istek 503'tü.
    """
    raw = value.strip().lower()
    match = _SLOT_NAME.match(raw)
    if not match:
        return raw
    provider, index = match.group(1), match.group(2)
    slots = PROVIDER_SLOTS.get(provider)
    if slots is None:
        return raw
    position = int(index) if index else 1
    if 1 <= position <= slots:
        return f"{provider}-{position}"
    return raw


def unknown_slot_names(order: Sequence[str]) -> list[str]:
    """Sırada olup hiçbir yuvaya karşılık gelmeyen adlar (imla/emekli sağlayıcı)."""
    known = set(all_slot_names())
    return [name for name in order if name and name not in known]


#: Model adı alanları. Panelde unutulan eski bir `NVIDIA_MODEL` / `GEMINI_MODEL`
#: değeri kapanmış modeli çağırıp yuvayı 410/404 ile düşürüyordu; bu yüzden bu
#: alanlar ortamdan ve `.env` dosyasından okunmaz. Model değiştirmek = bu dosyayı
#: değiştirmek.
MODEL_FIELDS: frozenset[str] = frozenset(
    f"{provider}_model" if suffix == "" else f"{provider}_model_{suffix}"
    for provider, slots in PROVIDER_SLOTS.items()
    for suffix in ("", *(str(index) for index in range(2, slots + 1)))
)


def slot_names(provider: str, *, primary_only: bool = False) -> tuple[str, ...]:
    """Bir sağlayıcının yuva adları: `groq` → `("groq-1", "groq-2")`."""
    slots = PROVIDER_SLOTS.get(provider.strip().lower(), 1)
    if primary_only:
        return (f"{provider}-1",)
    return tuple(f"{provider}-{index}" for index in range(1, slots + 1))


def all_slot_names() -> tuple[str, ...]:
    """Tüm filo yuvaları, `PROVIDER_SLOTS` sırasıyla."""
    return tuple(name for provider in PROVIDER_SLOTS for name in slot_names(provider))


class _WithoutModelNames(PydanticBaseSettingsSource):
    """Sarılan kaynaktan (`os.environ`, `.env`) model adlarını ayıklar."""

    def __init__(
        self, settings_cls: type[BaseSettings], inner: PydanticBaseSettingsSource
    ) -> None:
        super().__init__(settings_cls)
        self._inner = inner

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self._inner.get_field_value(field, field_name)

    def __call__(self) -> dict[str, Any]:
        return {k: v for k, v in self._inner().items() if k not in MODEL_FIELDS}


def ignored_model_env() -> list[str]:
    """Ortamda tanımlı ama okunmayan model değişkenlerinin adları (değer yok)."""
    return sorted(
        name
        for name, value in os.environ.items()
        if name.lower() in MODEL_FIELDS and value.strip()
    )


class Settings(BaseSettings):
    """Ortam değişkeni tabanlı ayarlar."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Model adları hariç her ayar ortamdan okunur; adlar yalnız koddan gelir."""
        return (
            init_settings,
            _WithoutModelNames(settings_cls, env_settings),
            _WithoutModelNames(settings_cls, dotenv_settings),
            _WithoutModelNames(settings_cls, file_secret_settings),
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
    #: Sohbet, `/v1/ask` ve Telegram trafiğini ücretsiz OpenAI-uyumlu
    #: sağlayıcılara yönlendir. Sağlayıcı yapılandırılmadıysa açık hata verir.
    fleet_enabled: bool = True
    #: Sıra = öncelik. Ana filo (hız + güç) önde, kartsız/yedek yuvalar arkada.
    #: Yapılandırılmamış yuva `build_fleet_router`da elenir; anahtarsız yuvalar
    #: yalnız `FLEET_ALLOW_ANONYMOUS_SLOTS=true` ile var olur.
    provider_order: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_PROVIDER_ORDER)
    )
    # Sağlayıcı başına bağlantı/okuma hareketsizlik sınırı; toplam deadline değildir.
    fleet_timeout_seconds: float = 60.0
    #: `/testapi` ve `POST /v1/admin/providers/test` için **istek başına** bekleme
    #: sınırı. 2027-01-01'de bu değer sabit 12 sn'ydi ve düşünerek üreten güçlü bir
    #: model (gemini-4-hydrogen) henüz ölü olmadan `TimeoutError` aldı: yavaşlık,
    #: ölüm gibi raporlandı. Artık tavan verili ve hata `probe_timeout` adıyla,
    #: `reachable: true` ile ayrılıyor.
    fleet_probe_timeout_seconds: float = 30.0
    #: Sağlayıcı "uç geçici yüklü" (429 + 1305/overloaded) derken aynı isteği kaç kez
    #: aynı yuvada dener. 1305'te `Retry-After` gelmiyor; 0 = tek deneme.
    fleet_busy_retry: int = 1
    #: Yuva bazlı eşzamanlılık tavanı; 0 = sınırsız. Boş bırakılırsa
    #: `FLEET_CONCURRENCY_PER_SLOT` tüm yuvalara uygulanır.
    fleet_slot_concurrency: str = "zai-1=1,zai-2=1"
    #: Resmî limitler modele/hesaba göre değişir; hesap yuvası başına yerel tavan.
    fleet_rpm_per_slot: int = 20
    #: Sağlayıcıların ücretsiz katmanları aynı değildir; yuva başına dakikalık tavan.
    #: Doğrulama tarihi ve kaynak: `docs/MODELS.md` §5 (2026-12-12).
    groq_rpm_per_slot: int = 20  # ücretsiz katman 30 RPM; %35 pay bırakılır
    nvidia_rpm_per_slot: int = 20  # yaygın gözlem ~40 RPM, resmî sayı yok
    cloudflare_rpm_per_slot: int = 10  # asıl kısıt günlük neuron
    gemini_rpm_per_slot: int = 10  # flash-lite 15 RPM, preview 5 RPM
    openrouter_rpm_per_slot: int = 15  # :free 20 RPM
    #: Yuva başına **eşzamanlı** istek tavanı. 429 fırtınasında aynı yuvaya on
    #: istek gitmesi cooldown'ı uzatıyordu; 0 = sınırsız.
    fleet_concurrency_per_slot: int = 3
    #: Ortak HTTP bağlantı havuzu sınırları (tüm yuvalar tek havuzu paylaşır).
    fleet_max_connections: int = 32
    fleet_max_keepalive_connections: int = 16

    # ------------------------------------------------------ günlük sağlayıcı kotası
    #: Yuva başına **günlük** istek tavanı; 0 = yalnız keşif (tavan yok).
    #: Değerler API anahtarı parmak izine göre sayılır: iki yuva aynı anahtarı
    #: paylaşırsa çift sayım olmaz. Kaynaklar: `docs/MODELS.md` §5.
    groq_daily_per_slot: int = 1000  # ücretsiz katman 1.000 RPD
    nvidia_daily_per_slot: int = 0  # yayımlanmış günlük tavan yok
    gemini_daily_per_slot: int = 500  # flash-lite 500 RPD (preview 20 RPD)
    cloudflare_daily_per_slot: int = 0  # neuron ile ölçülür, istek tavanı yok
    openrouter_daily_per_slot: int = 50  # kredisiz hesap 50 RPD
    #: Tek bir istemci isteği için en fazla kaç sağlayıcı/model denemesi yapılır.
    #: Katalog ~26 model içeriyor; sınırsız deneme tek istekte düzinelerce upstream
    #: çağrısı (ve kota) harcıyordu. 0 = sınırsız.
    fleet_max_attempts_per_request: int = 6
    #: Seçili modellerin ortak, güvenli çıktı zarfı. İstemcinin daha yüksek
    #: isteği sağlayıcıya gitmeden kırpılır; böylece failover 400 ile bozulmaz.
    fleet_max_output_tokens: int = 8192

    # Aşağıdaki `*_model` / `*_model_2` alanları model adlarının tek kaynağıdır
    # (`MODEL_FIELDS`). Seçim gerekçeleri: `docs/MODELS.md`.
    groq_api_key: str = ""
    groq_api_key_2: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_model: str = "qwen/qwen3.8-27b"
    groq_model_2: str = "openai/gpt-oss-20b"

    nvidia_api_key: str = ""
    nvidia_api_key_2: str = ""
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    nvidia_model_2: str = "nvidia/nemotron-3-ultra-550b-a55b"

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
    gemini_model: str = "gemini-helium"
    # `gemini-4-hydrogen` 2027-01-01 `/testapi` çıktısında 60 sn içinde hiç
    # yanıt vermedi (TimeoutError). Aynı anahtarla daha önce **çalıştığı görülen**
    # ad `gemini-3.5-flash-lite`; sağlık, güçten önce gelir. Hydrogen katalogda
    # kalır: yedek olarak denenebilir, ama yuvanın varsayılanı değildir.
    gemini_model_2: str = "gemini-3.5-flash-lite"

    openrouter_api_key: str = ""
    openrouter_api_key_2: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_model: str = "nvidia/nemotron-3.5-super-vl:free"
    openrouter_model_2: str = "nvidia/nemotron-3-ultra-550b-a55b:free"

    # ------------------------------------------------ 2027-01 filosu (yeni yuvalar)
    # Kaynak denetimi ve anahtar alma adımları: `docs/FREE_FLEET_ARASTIRMA_2027_01_01.md`.
    # Model adları sağlayıcının **yayımladığı** ücretsiz listeden alındı; her yuva
    # deploy sonrası `/testapi` (veya `scripts/verify_fleet.py`) ile doğrulanmalı.
    #: Z.ai / Zhipu: kartsız kayıt, flash modeller `0$`; **model başına eşzamanlı
    #: ~1 istek** yayımlanır → dakikalık tavan düşük tutulur.
    zai_api_key: str = ""
    zai_api_key_2: str = ""
    zai_base_url: str = "https://api.z.ai/api/paas/v4"
    zai_rpm_per_slot: int = 8
    zai_daily_per_slot: int = 0  # günlük sayı yayımlanmıyor; eşzamanlılık asıl kısıt
    # Varsayılan 2027-01-01'de glm-4.7-flash'tan alındı: canlı `/testapi` o modelde
    # **ilk istekte** HTTP 429 kod 1305 döndürdü ("the service may be temporarily
    # overloaded" — Z.ai'nin platform yükü yanıtı; docs.z.ai/api-reference/api-code).
    # Aynı günde `glm-4.6v-flash` da 1305 ile raporlanıyor, `glm-4.5-flash` yanıtlıyor.
    # Kardeş modeller config üzerinden denenmeye devam edebilir (kod değişmez).
    zai_model: str = "glm-4.5-flash"
    zai_model_2: str = "glm-4.6v-flash"  # görsel girdi

    #: Requesty: kartsız organizasyon, 200 istek/gün + 20 RPM (tüm ücretsiz
    #: modellerde ortak havuz) → yerel tavan pay bırakarak 180/gün.
    requesty_api_key: str = ""
    requesty_api_key_2: str = ""
    requesty_base_url: str = "https://router.requesty.ai/v1"
    requesty_rpm_per_slot: int = 15
    requesty_daily_per_slot: int = 180
    requesty_model: str = "google/gemma-4-31b-it"
    requesty_model_2: str = "nvidia/nemotron-3.5-lightning-30b-a3b"

    #: Cohere trial anahtarı: 1.000 çağrı/**ay** + model başına 20 RPM, kartsız.
    #: Aylık hak günlük paya çevrildi (1000/30 ≈ 33) → 30.
    #: Trial anahtarı ticari/üretim kullanımına kapalıdır; kişisel asistan trafiği.
    cohere_api_key: str = ""
    cohere_base_url: str = "https://api.cohere.ai/compatibility/v1"
    cohere_rpm_per_slot: int = 12
    cohere_daily_per_slot: int = 30
    cohere_model: str = "command-a-03-2025"

    #: Kilo AI Gateway: ücretsiz hesap kartsız; anonim istek de kabul eder
    #: (200 istek/saat, IP başına). Üst akış OpenRouter `:free` aynasıdır.
    kilo_api_key: str = ""
    kilo_base_url: str = "https://ai-gateway.kilo.ai/api/v1"
    kilo_rpm_per_slot: int = 15
    kilo_daily_per_slot: int = 0  # saatlik pencere; günlük tavan yayımlanmadı
    kilo_model: str = "nvidia/nemotron-3.5-super-vl:free"

    #: Pollinations "Classic": anahtar, hesap ve kart istemez; IP başına **45 sn
    #: aralıkla** en fazla 100 yanıt/gün. Yalnız kuyruk düşürücü yedek.
    pollinations_api_key: str = ""
    pollinations_base_url: str = "https://text.pollinations.ai/openai"
    pollinations_rpm_per_slot: int = 1
    pollinations_daily_per_slot: int = 90
    pollinations_model: str = "openai"

    #: Anahtarsız çalışan yuvalar (kilo-1, pollinations-1) varsayılan olarak
    #: kapalıdır: filo, operatör açıkça izin vermeden üçüncü taraflara trafik
    #: göndermez. `true` → kimlik/kart gerektirmeyen ek kapasite devreye girer.
    fleet_allow_anonymous_slots: bool = False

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

    # ----------------------------------------------- /v1/ask (otomatik sistem)
    #: İlk "bekle" işaretinin gecikmesi (saniye). Cevap bu sürede gelirse hiç
    #: "bekle" gönderilmez.
    ask_first_wait_seconds: float = 30.0
    #: İlk işaretten sonra "bekle" tekrarının aralığı (saniye).
    ask_wait_interval_seconds: float = 15.0
    #: **İstek başına** işlem süresi sınırı (saniye).
    ask_request_timeout_seconds: float = 180.0
    #: `/v1/ask` isteğinde `model` verilmezse kullanılacak model (boş = varsayılan).
    ask_default_model: str = "fleet"
    #: **Yalnız `/v1/ask` için** geçerli ek anahtarlar (virgülle ayrılmış). Karşı
    #: sisteme buradan anahtar verin: o anahtar sohbet ve yönetim (`/v1/admin/*`)
    #: uçlarında geçersizdir. Boş = ek anahtar yok.
    ask_api_keys: Annotated[list[str], NoDecode] = Field(default_factory=list)
    #: `/v1/ask` isteği başına izin verilen en fazla karakter sayısı (0 = yalnız
    #: küresel `MAX_PROMPT_CHARS`).
    ask_max_prompt_chars: int = 0
    #: `/v1/ask` ucuna UTC gün başına izin verilen en fazla istek sayısı
    #: (0 = sınırsız).
    ask_daily_limit: int = 0
    #: `/v1/ask` yanıtı için opsiyonel çıktı token üst sınırı (0 = genel filo zarfı).
    ask_max_output_tokens: int = 0

    # ---------------------------------------------------------------- alerts
    #: Telegram üzerinden arıza bildirimi. Bot token'ı ve bildirim sohbeti
    #: (TELEGRAM_ALERT_CHAT_ID veya ilk allowlist kaydı) yoksa sessizce kapalıdır.
    telegram_alerts_enabled: bool = True
    #: Aynı arıza kodu bu süre boyunca **tekrar** bildirilmez (saniye).
    telegram_alert_repeat_seconds: float = 21600.0

    # ----------------------------------------------------------- health/docs
    #: `/metrics` için API anahtarı istensin mi? Herkese açık ortamda önerilir.
    metrics_require_auth: bool = True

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

    # --------------------------------------------------------------- models
    models_file: str = "config/models.yaml"

    # -------------------------------------------------------------- metrics
    metrics_enabled: bool = True

    # ----------------------------------------------------------------- state
    #: Kalıcılık gerektiren küçük durum dosyalarının (ör. `/v1/ask` günlük
    #: bütçesi) yazılacağı klasör. Boşsa durum yalnız bellekte tutulur ve süreç
    #: yeniden başlayınca sıfırlanır. Render Free'de kalıcı disk yoktur.
    #: Kalıcı JSON durumunun yazılacağı klasör (`ask_budget.json`, `briefings.json`,
    #: `notes.json`, `fleet_quota.json`). Boş = `/tmp/apiwrapper-state`: Render free
    #: planda `/tmp` süreçle birlikte gider (kalıcılık garantisi yok) ama en az
    #: geçici bir uyanış/uyku döngüsünde sayaç korunur. **Gerçek** kalıcılık için
    #: Render'da disk bağlayıp `STATE_DIR` env'ini o yola çevirin.
    state_dir: str = ""

    @field_validator("state_dir")
    @classmethod
    def default_state_dir(cls, value: str) -> str:
        """Boş `STATE_DIR` sessizce bellek moduna düşmesin.

        Önceki davranış: boş değer → kalıcılık kapalı. Render free planda bu,
        günlük sayaçların her uyanışta sıfırlanması demekti. Artık boş değer
        `/tmp` altındaki bir klasöre çözülür: kolay ezilebilir ama sıfırdan iyidir.
        Dolu değer `expanduser` edilir (Render disk yolu gibi mutlak yollar aynen
        kalır).
        """
        cleaned = (value or "").strip()
        if not cleaned:
            return DEFAULT_STATE_DIR
        return str(Path(cleaned).expanduser())

    # ------------------------------------------------------------- yardımcılar
    def busy_retry(self) -> int:
        """Geçici-yük (Z.ai 1305) yanıtlarında aynı yuvada kaç ek deneme yapılır.

        `Retry-After` gelmediği için bekleme süresini biz seçiyoruz; tavan 3, çünkü
        1305 genelde modelin genel yüküdür ve tekrar aynı hatayı üretir.
        """
        return max(0, min(3, int(self.fleet_busy_retry)))

    def slot_concurrency(self, default: int | None = None) -> dict[str, int]:
        """`FLEET_SLOT_CONCURRENCY` ("zai-1=1,...") → {yuva: tavan}; bozuk satır atlanır.

        0 = o yuvada eşzamanlılık sınırı yok. `default` verilirse listelenmeyen
        yuvalar o değeri alır.
        """
        parsed: dict[str, int] = {}
        for chunk in self.fleet_slot_concurrency.split(","):
            name, sep, raw = chunk.partition("=")
            if not sep:
                continue
            name = name.strip().lower()
            try:
                value = int(raw.strip())
            except ValueError:
                continue
            if name and value >= 0:
                parsed[name] = value
        if default is not None:
            for name in self.provider_order:
                parsed.setdefault(name, max(0, int(default)))
        return parsed

    # ----------------------------------------------------------- validators
    @field_validator(
        "api_keys",
        "ask_api_keys",
        "cors_origins",
        "provider_order",
        "web_search_order",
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
        """Boş verilen birinci yuva modelini koddaki varsayılana düşürür."""
        if isinstance(v, str) and not v.strip() and info.field_name:
            return cls.model_fields[info.field_name].default
        return v

    @field_validator("provider_order", mode="after")
    @classmethod
    def _normalize_provider_order(cls, value: list[str]) -> list[str]:
        """Çıplak/eski yuva adlarını geçerli ada çevirir, tekilleştirir.

        Boş liste = "ayarlanmamış": kod varsayılanına düşer. Trafikten düşürmek
        isteyen `FLEET_ENABLED=false` kullanır; boş `PROVIDER_ORDER=` satırı Render
        panelinde çok kolay, sessiz bir topallama üretiyordu.
        """
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in value:
            name = normalize_slot_name(str(item))
            if name and name not in seen:
                seen.add(name)
                cleaned.append(name)
        return cleaned or list(DEFAULT_PROVIDER_ORDER)

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, v: object) -> object:
        return v.upper() if isinstance(v, str) else v


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Süreç ömrü boyunca tek Settings örneği."""
    return Settings()
