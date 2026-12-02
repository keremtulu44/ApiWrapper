"""Model kayıt defteri: `config/models.yaml` → OpenAI model adı ↔ upstream modelAId.

Bu modül aynı zamanda **dış isteğin cevaplanma garantisinin** ilk katmanıdır.

Dışarıdan gelen isteklerin en sık kırılan alanı `model` dizesidir: istemci
`base_url` ve API anahtarını doğru bilir, ama `model` alanına bu kapının
tanımadığı bir ad yazar — OpenAI SDK'nın varsayılanı (`gpt-4o`), bir LangChain
şablonu (`claude-3-5-sonnet`), elle yazılmış bir sağlayıcı modeli
(`meta/llama-3.3-70b-instruct`) ya da düz bir yazım hatası. Eski davranış bunu
`404 model_not_found` ile reddediyordu; akışlı (`stream: true`) istekte ise daha
kötüsü oluyordu (bkz. `docs/SORUN_TESPIT_2026_12_02.md` S-01/S-02).

İki çözümleme kipi vardır:

`resolve(model)`
    **Katı** çözümleme. Kayıt defterinde (alias dahil) birebir yoksa
    `ModelNotFoundError` fırlatır. `GET /v1/models/{id}` gibi "bu ad var mı?"
    sorusuna cevap veren uçlarda kullanılır; orada 404 doğru REST anlamıdır.

`resolve_lenient(model)`
    **Hoşgörülü** çözümleme; tamamlama uçlarının (`/v1/chat/completions`,
    `/v1/completions`, `/v1/ask`, Telegram) kullandığı yol. Sırasıyla dener:

    1. birebir ad / alias,
    2. sağlayıcı öneki soyulmuş ad (`openai/gpt-4o` → `gpt-4o`),
    3. filo sağlayıcılarının **gerçek** model adları (yuvasına sabitlenerek),
    4. görev anahtar kelimesi (`…mini` → `fast`, `…-r1` → `deep`, `search` → `web`),
    5. varsayılan kayıt (`fleet`).

    Yani tanıdık hiçbir ad bulunamasa bile istek **cevaplanır**; yalnızca hangi
    kaydın seçildiği `ModelResolution.strategy` alanında ve `x-apiwrapper-model`
    başlığında şeffafça bildirilir. Katı davranış isteyen operatör
    `UNKNOWN_MODEL_POLICY=error` der.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from app.core.errors import ModelNotFoundError
from app.core.logging import get_logger

logger = get_logger(__name__)

#: Hoşgörülü çözümleme önbelleğinin üst sınırı. Rastgele üretilmiş model
#: adlarıyla (düşmanca ya da hatalı istemci) sınırsız büyümesin diye sabittir;
#: dolunca sıfırlanır (kayıp yalnızca bir sözlük aramasıdır).
_RESOLUTION_CACHE_LIMIT = 1024

#: Görev profili anahtar kelimeleri. Sıra önemlidir: ilk eşleşen kazanır.
#: Uzun anahtarlar (>=4 karakter) normalize adın **alt dizesi** olarak, kısa
#: anahtarlar (`o1`, `r1`, `web`, `ara`, `kod` …) yalnız **tam parça** olarak
#: aranır; aksi halde `video1` gibi adlar yanlışlıkla `deep`'e düşerdi.
_TASK_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("web", ("web", "search", "arama", "browse", "news", "haber", "guncel", "ara")),
    ("vision", ("vision", "image", "gorsel", "visual", "multimodal", "foto", "sight")),
    ("code", ("code", "coder", "kod", "programming", "debug", "dev")),
    ("deep", ("deep", "reason", "think", "derin", "ultra", "large", "o1", "o3", "r1", "pro")),
    (
        "fast",
        ("fast", "turbo", "mini", "flash", "lite", "nano", "small", "hizli", "haiku", "instant"),
    ),
)

#: Uzun/kısa anahtar ayrımının eşiği (bkz. `_TASK_KEYWORDS` açıklaması).
_LONG_KEYWORD = 4

#: Kısa anahtar kelimelerin **tam parça** eşleşmesi için ad parçaları. Ayraç
#: kümesine tire/nokta/eğik çizgi de dahildir: `o1-preview` → `["o1","preview"]`
#: olur ve `o1` yakalanır, ama `video1-generator` → `["video1","generator"]`
#: olduğu için `o1`'e yanlışlıkla düşmez.
_SEGMENT_SPLIT = re.compile(r"[^a-z0-9]+")


@dataclass(slots=True)
class ModelEntry:
    """Tek bir model tanımı."""

    id: str
    upstream_id: str
    owned_by: str = "apiwrapper"
    aliases: list[str] = field(default_factory=list)
    description: str = ""
    created: int = field(default_factory=lambda: int(time.time()))
    #: Bu kaydın gidebileceği **filo yuvaları** (virgülle ayrılmış, ör.
    #: `"groq-1,groq-2"`). Boşsa istek tüm sağlıklı yuvalar arasında döner;
    #: doluysa yalnız bu yuvalar denenir (istemci gerçek bir model adı
    #: istediğinde cevabı o modeli üreten hesap verir).
    pin: str = ""
    #: `False` → `GET /v1/models` vitrininde görünmez ama isteklerde çözülür
    #: (çalışmayan/deneysel bir modu istemcinin açılır listesinde önermemek için).
    listed: bool = True

    def pinned_slots(self) -> frozenset[str]:
        """`pin` alanını yuva adı kümesine çevirir (boşsa boş küme)."""
        return frozenset(
            part.strip().lower() for part in self.pin.split(",") if part.strip()
        )


@dataclass(frozen=True, slots=True)
class ModelResolution:
    """`resolve_lenient` sonucu: seçilen kayıt + nasıl seçildiği."""

    entry: ModelEntry
    #: İstemcinin gönderdiği ham ad (normalize edilmemiş).
    requested: str
    #: Kayıt defterinde birebir (alias dahil) bulundu mu?
    exact: bool
    #: Seçim stratejisi: `"exact"` | `"provider_model"` | `"task_keyword"` |
    #: `"default"`. `exact` dışındaki her değer istemciye başlıkla bildirilir.
    strategy: str

    @property
    def fallback_applied(self) -> bool:
        """İstemcinin adı birebir çözülmedi (şeffaflık başlığı gerekli)."""
        return not self.exact


def _normalize(model: str) -> str:
    """Karşılaştırma için modeli sadeleştirir: boşluk, tırnak, büyük/küçük harf."""
    return " ".join(model.strip().strip("\"'").split()).lower()


def _segments(normalized: str) -> list[str]:
    """`groq/meta/llama-3.3-70b-instruct` → olası kısa ad adayları.

    Sağdan sola biriken parçalar döner: tam ad, ilk önek soyulmuş hali, …, son
    parça. Böylece `openai/gpt-4o` → `gpt-4o` ve
    `groq/meta/llama-3.3-70b-instruct` → `meta/llama-3.3-70b-instruct` bulunur.
    """
    parts = [p for p in normalized.split("/") if p]
    if len(parts) <= 1:
        return [normalized] if normalized else []
    return ["/".join(parts[i:]) for i in range(1, len(parts))]


def _tokens(normalized: str) -> list[str]:
    """Kısa anahtar kelimelerin tam parça eşleşmesi için ad parçaları."""
    return [t for t in _SEGMENT_SPLIT.split(normalized) if t]


def _clip(model: str, limit: int = 80) -> str:
    """Hata mesajına yazılacak adı kısaltır.

    `model` alanı istemcinin serbest metnidir; 4000 karakterlik bir ad hata
    mesajını (ve onu taşıyan Telegram bildirimini) şişirmesin diye kırpılır.
    """
    text = " ".join(str(model).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _task_profile(normalized: str) -> str | None:
    """Model adından görev profili çıkarır (`…-mini` → `fast`)."""
    tokens = _tokens(normalized)
    for profile, keywords in _TASK_KEYWORDS:
        for keyword in keywords:
            if len(keyword) >= _LONG_KEYWORD:
                if keyword in normalized:
                    return profile
            elif keyword in tokens:
                return profile
    return None


class ModelRegistry:
    """YAML dosyasından model tanımlarını yükler ve çözümler."""

    def __init__(self, entries: list[ModelEntry] | None = None) -> None:
        self._entries: dict[str, ModelEntry] = {}
        self._index: dict[str, ModelEntry] = {}
        self._default_id: str | None = None
        self._resolution_cache: dict[str, ModelResolution] = {}
        for entry in entries or []:
            self.add(entry)

    # ------------------------------------------------------------- loading
    @classmethod
    def from_file(cls, path: str | Path) -> ModelRegistry:
        file_path = Path(path)
        if not file_path.is_file():
            raise FileNotFoundError(
                f"Models file not found: {file_path}. "
                "Create it (see config/models.yaml) or set MODELS_FILE."
            )
        with file_path.open("r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle) or {}
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ModelRegistry:
        registry = cls()
        models = raw.get("models") or []
        if not isinstance(models, list):
            raise ValueError("'models' key must be a list in the models file.")
        for item in models:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("id", "")).strip()
            upstream_id = str(item.get("upstream_id", "")).strip()
            if not model_id or not upstream_id:
                logger.warning("model_entry_skipped", entry=item)
                continue
            aliases = item.get("aliases") or []
            listed = item.get("listed")
            registry.add(
                ModelEntry(
                    id=model_id,
                    upstream_id=upstream_id,
                    owned_by=str(item.get("owned_by", "apiwrapper")),
                    aliases=[str(a).strip() for a in aliases if str(a).strip()],
                    description=str(item.get("description", "")),
                    pin=str(item.get("pin", "") or ""),
                    listed=True if listed is None else bool(listed),
                )
            )
        default = raw.get("default")
        if default:
            registry.set_default(str(default))
        if not registry._entries:
            raise ValueError("Models file contains no valid model entries.")
        logger.info("models_loaded", count=len(registry._entries))
        return registry

    # ---------------------------------------------------------------- crud
    def add(self, entry: ModelEntry) -> None:
        self._entries[entry.id] = entry
        self._index[entry.id.lower()] = entry
        for alias in entry.aliases:
            self._index[alias.lower()] = entry
        if self._default_id is None:
            self._default_id = entry.id
        # Yeni bir ad eski bir "bilinmiyor" kararını geçersiz kılar.
        self._resolution_cache.clear()

    def set_default(self, model_id: str) -> None:
        entry = self._index.get(model_id.lower())
        if entry is None:
            logger.warning("default_model_unknown", model=model_id)
            return
        self._default_id = entry.id
        self._resolution_cache.clear()

    # ------------------------------------------------------------- lookups
    def resolve(self, model: str | None) -> ModelEntry:
        """**Katı** çözümleme: model adını (veya alias'ını) çözer, yoksa 404.

        Tamamlama uçları bunu değil `resolve_lenient` kullanır; bu metot
        `GET /v1/models/{id}` gibi "bu ad kayıtlı mı?" uçları içindir.
        """
        if not model or not model.strip():
            if self._default_id is None:
                raise ModelNotFoundError("No models are configured.")
            return self._entries[self._default_id]
        entry = self._index.get(_normalize(model))
        if entry is None:
            raise ModelNotFoundError(
                f"The model '{_clip(model)}' does not exist. "
                f"Task profiles: {', '.join(self.profile_ids())}. "
                "Provider models and families are listed by GET /v1/models.",
                param="model",
            )
        return entry

    def resolve_lenient(self, model: str | None, *, policy: str = "fallback") -> ModelResolution:
        """**Hoşgörülü** çözümleme: istemcinin adı tanınmasa da isteği cevaplar.

        `policy="error"` verilirse `resolve` ile aynı katı davranışa döner
        (`UNKNOWN_MODEL_POLICY=error`). Bunun dışında hiçbir girdi istisna
        üretmez: boş ad varsayılana, tanınmayan ad görev profiline ya da
        varsayılana düşer.
        """
        raw = "" if model is None else str(model)
        if policy == "error":
            return ModelResolution(self.resolve(raw), raw, True, "exact")

        cache_key = raw
        cached = self._resolution_cache.get(cache_key)
        if cached is not None:
            return cached

        resolution = self._resolve_lenient_uncached(raw)
        if len(self._resolution_cache) >= _RESOLUTION_CACHE_LIMIT:
            self._resolution_cache.clear()
        self._resolution_cache[cache_key] = resolution
        if not resolution.exact:
            logger.info(
                "model_fallback_applied",
                requested=raw[:120] or "(empty)",
                resolved=resolution.entry.id,
                strategy=resolution.strategy,
            )
        return resolution

    def _resolve_lenient_uncached(self, raw: str) -> ModelResolution:
        normalized = _normalize(raw)
        if not normalized:
            return ModelResolution(self.resolve(None), raw, True, "exact")

        # 1) Birebir ad veya alias.
        entry = self._index.get(normalized)
        if entry is not None:
            return ModelResolution(entry, raw, True, "exact")

        # 2) Sağlayıcı öneki soyulmuş ad (`openai/gpt-4o` → `gpt-4o`).
        for candidate in _segments(normalized):
            entry = self._index.get(candidate)
            if entry is not None:
                return ModelResolution(entry, raw, False, "provider_model")

        # 3) Görev anahtar kelimesi (`…-mini` → `fast`).
        profile = _task_profile(normalized)
        if profile is not None:
            entry = self._entries.get(profile)
            if entry is not None:
                return ModelResolution(entry, raw, False, "task_keyword")

        # 4) Varsayılan kayıt: istek ne olursa olsun cevaplanır.
        return ModelResolution(self.resolve(None), raw, False, "default")

    def listed_ids(self) -> list[str]:
        """Vitrinde (`GET /v1/models`) görünen kayıtların adları."""
        return [entry.id for entry in self._entries.values() if entry.listed]

    def profile_ids(self) -> list[str]:
        """Operatörün tanımladığı **sanal profiller** (filo yuvası kayıtları hariç).

        Hata mesajında bunlar listelenir: gerçek sağlayıcı modeli adları uzun
        olduğundan (`@cf/meta/llama-3.3-70b-instruct-fp8-fast`) mesajı şişirir;
        tam liste `GET /v1/models` ucundadır.
        """
        return sorted(
            entry.id for entry in self._entries.values() if entry.listed and not entry.pin
        )

    def list_models(self) -> list[ModelEntry]:
        return sorted(
            (entry for entry in self._entries.values() if entry.listed),
            key=lambda e: e.id,
        )

    def register_fleet_models(
        self,
        slots: Iterable[tuple[str, str, str]],
        *,
        listed: bool = True,
    ) -> int:
        """Filo yuvalarının **gerçek** modellerini vitrine ve çözümlemeye ekler.

        `slots` üçlüleridir: `(yuva_adı, model, sahip)`. Aynı model birden çok
        yuvada tanımlıysa (örn. iki Groq hesabı da `gpt-oss-120b`) kayıtlar tek
        girişte birleşir ve `pin` her iki yuvayı taşır; istek o iki hesap
        arasında dengelenir. Operatörün `config/models.yaml`'da elle tanımladığı
        bir ad **ezilmez**. Kaç model eklendiği döner (log ve test için).
        """
        model_slots: dict[str, list[str]] = {}
        model_owner: dict[str, str] = {}
        for slot, model, owner in slots:
            model_id = (model or "").strip()
            slot_name = (slot or "").strip().lower()
            if not model_id or not slot_name:
                continue
            bucket = model_slots.setdefault(model_id, [])
            if slot_name not in bucket:
                bucket.append(slot_name)
            model_owner.setdefault(model_id, (owner or "apiwrapper").strip())

        added = 0
        for model_id, owned_slots in model_slots.items():
            if model_id in self._entries or model_id.lower() in self._index:
                continue  # operatör tanımı önceliklidir
            self.add(
                ModelEntry(
                    id=model_id,
                    upstream_id=model_id,
                    owned_by=model_owner.get(model_id) or "apiwrapper",
                    aliases=[],
                    description=(
                        f"Ücretsiz filo yuvası: {', '.join(owned_slots)} "
                        "(gerçek sağlayıcı modeli; istek bu yuvalara sabitlenir)."
                    ),
                    pin=",".join(owned_slots),
                    listed=listed,
                )
            )
            added += 1

        # Sağlayıcı aileleri: `model="groq"` → o ailenin tüm hesapları.
        families: dict[str, list[str]] = {}
        for owned_slots in model_slots.values():
            for slot_name in owned_slots:
                family = slot_name.rsplit("-", 1)[0]
                bucket = families.setdefault(family, [])
                if slot_name not in bucket:
                    bucket.append(slot_name)
        for family, family_slots in families.items():
            if family in self._entries or family.lower() in self._index:
                continue
            self.add(
                ModelEntry(
                    id=family,
                    upstream_id=family,
                    owned_by=family,
                    aliases=[f"{family}-free"],
                    description=(
                        f"{family.capitalize()} ücretsiz hesap yuvaları "
                        f"({', '.join(family_slots)}) arasında dengeli erişim."
                    ),
                    pin=",".join(family_slots),
                    listed=listed,
                )
            )
            added += 1

        if added:
            logger.info(
                "fleet_models_registered", count=added, listed=listed,
                total=len(self._entries),
            )
        return added

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, model: object) -> bool:
        return isinstance(model, str) and _normalize(model) in self._index
