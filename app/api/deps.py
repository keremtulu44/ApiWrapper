"""FastAPI bağımlılıkları — uygulama state'inden servis çözümü."""

from __future__ import annotations

from fastapi import Request

from app.core.config import Settings
from app.services.completion_service import CompletionService
from app.services.model_registry import ModelRegistry


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings


def get_registry(request: Request) -> ModelRegistry:
    return request.app.state.registry


def get_completion_service(request: Request) -> CompletionService:
    return request.app.state.completion_service
