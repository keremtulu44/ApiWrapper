"""`/v1/models` uç noktaları.

Kartlar iki katman taşır: `config/models.yaml` sanal modelleri (`fleet`, `fast`,
`vision`, ...) ve yapılandırılmış sağlayıcıların katalog modelleri. Katalog
kartları `tier`/`vision`/`code` alanlarıyla gelir; böylece istemci modeli
**hızlı / güçlü / görsel** ekseninde süzebilir. Açılış anahtarları OpenAI
istemcileri tarafından yok sayılır (`ModelCard` `extra="allow"`).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_registry
from app.core.security import api_key_dependency
from app.schemas.openai import ModelCard, ModelList
from app.services.model_registry import ModelEntry, ModelRegistry

router = APIRouter(tags=["models"], dependencies=[Depends(api_key_dependency)])


def _to_card(entry: ModelEntry) -> ModelCard:
    """Katalog modeli → yetenek alanları; sanal model → alias listesi."""
    return ModelCard(
        id=entry.id,
        created=entry.created,
        owned_by=entry.owned_by,
        description=entry.description or None,
        tier=entry.tier or None,
        vision=entry.vision if entry.tier else None,
        code=entry.code if entry.tier else None,
        capabilities=entry.capabilities if entry.tier else list(entry.aliases),
    )


def _matches(entry: ModelEntry, *, tier: str | None, vision: bool | None,
             code: bool | None, provider: str | None) -> bool:
    """Yetenek filtresi: boş parametre hiçbir şeyi elemeler."""
    want_tier = (tier or "").strip().lower()
    want_provider = (provider or "").strip().lower()
    return (
        not want_tier or entry.tier == want_tier
    ) and (
        vision is None or entry.vision is bool(vision)
    ) and (
        # `code` kartta **var** ama filtre yoktu: `?code=true` bilinmeyen bir
        # sorgu parametresi olarak sessizce yutuluyor ve 41 kartın tamamı
        # dönüyordu — istemci süzülmüş sanıyordu.
        code is None or entry.code is bool(code)
    ) and (
        not want_provider or entry.owned_by == want_provider
    )


@router.get(
    "/models",
    response_model=ModelList,
    response_model_exclude_none=True,
    summary="List available models",
)
async def list_models(
    registry: ModelRegistry = Depends(get_registry),
    tier: str | None = Query(None, description="fast | strong (yalnız katalog modelleri)"),
    vision: bool | None = Query(None, description="Görsel girdi alabilenler"),
    code: bool | None = Query(None, description="Kod için önerilen modeller"),
    provider: str | None = Query(None, description="Sağlayıcı anahtarı: groq, zai, ..."),
) -> ModelList:
    entries = [
        entry
        for entry in registry.list_models()
        if _matches(entry, tier=tier, vision=vision, code=code, provider=provider)
    ]
    return ModelList(data=[_to_card(entry) for entry in entries])


@router.get(
    "/models/{model_id:path}",
    response_model=ModelCard,
    response_model_exclude_none=True,
    summary="Retrieve a model",
)
async def retrieve_model(
    model_id: str, registry: ModelRegistry = Depends(get_registry)
) -> ModelCard:
    return _to_card(registry.resolve(model_id))
