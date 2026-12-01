"""Groq, NVIDIA, Cloudflare ve Gemini için OpenAI-uyumlu adaptör."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.core.metrics import metrics
from app.providers.base import BaseProvider, ProviderError
from app.schemas.openai import ChatCompletionRequest
from app.schemas.upstream import EventType, StreamEvent


class OpenAICompatProvider(BaseProvider):
    """OpenAI Chat Completions SSE protokolünü konuşan sağlayıcı."""

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 300.0,
        max_output_tokens: int = 8192,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.name = name.strip().lower()
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.model = model.strip()
        self._owns_client = client is None
        self._timeout = timeout
        self._max_output_tokens = max(1, int(max_output_tokens))
        self._client = client

    @property
    def output_cap(self) -> int:
        """Bu yuvaya yazılabilecek en yüksek `max_tokens` (sağlayıcı tavanı dahil)."""
        return self._max_output_tokens

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    def _payload(self, request: ChatCompletionRequest) -> dict[str, Any]:
        payload = request.model_dump(exclude_none=True)
        payload.pop("conversation_id", None)
        payload.pop("stream_options", None)
        requested_tokens = payload.pop("max_completion_tokens", None) or payload.get(
            "max_tokens"
        )
        payload["max_tokens"] = min(
            int(requested_tokens or self._max_output_tokens), self._max_output_tokens
        )
        payload["model"] = self.model
        payload["stream"] = True
        return payload

    async def stream(self, request: ChatCompletionRequest) -> AsyncIterator[StreamEvent]:
        if not self.configured:
            raise ProviderError(self.name, "Provider is not configured.")

        url = f"{self.base_url}/chat/completions"
        headers = {"authorization": f"Bearer {self.api_key}", "accept": "text/event-stream"}
        metrics.inc("apiwrapper_upstream_requests_total", labels={"provider": self.name})
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        try:
            async with self._client.stream(
                "POST", url, headers=headers, json=self._payload(request)
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", errors="replace")[:500]
                    retryable = response.status_code in {
                        401,
                        403,
                        408,
                        409,
                        425,
                        429,
                    } or response.status_code >= 500
                    metrics.inc(
                        "apiwrapper_upstream_errors_total",
                        labels={"provider": self.name, "status": str(response.status_code)},
                    )
                    raise ProviderError(
                        self.name,
                        f"Provider returned HTTP {response.status_code}: {body}",
                        status_code=response.status_code,
                        retryable=retryable,
                        retry_after=response.headers.get("retry-after"),
                    )

                async for line in response.aiter_lines():
                    line = line.strip()
                    if not line or line.startswith(":") or not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        return
                    try:
                        chunk = json.loads(raw)
                    except json.JSONDecodeError as exc:
                        raise ProviderError(
                            self.name, "Provider returned malformed SSE JSON."
                        ) from exc
                    if not isinstance(chunk, dict):
                        continue
                    usage = chunk.get("usage")
                    choices = chunk.get("choices") or []
                    if isinstance(choices, list):
                        for choice in choices:
                            if not isinstance(choice, dict):
                                continue
                            delta = choice.get("delta") or {}
                            if isinstance(delta, dict):
                                content = delta.get("content")
                                if isinstance(content, str) and content:
                                    yield StreamEvent(EventType.TEXT, text=content)
                            finish = choice.get("finish_reason")
                            if finish:
                                yield StreamEvent(
                                    EventType.FINISH,
                                    finish_reason=str(finish),
                                    usage=usage if isinstance(usage, dict) else {},
                                )
                    if isinstance(usage, dict) and not choices:
                        yield StreamEvent(EventType.FINISH, usage=usage)
        except ProviderError:
            raise
        except httpx.TransportError as exc:
            metrics.inc(
                "apiwrapper_upstream_errors_total",
                labels={"provider": self.name, "status": "network"},
            )
            raise ProviderError(
                self.name, f"Provider network failure: {type(exc).__name__}"
            ) from exc

    async def shutdown(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
