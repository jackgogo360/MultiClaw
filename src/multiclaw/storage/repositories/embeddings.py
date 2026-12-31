"""Embedding helper for optional dense-vector hybrid RAG."""

from __future__ import annotations

import logging
from typing import Any, Sequence

import httpx

from multiclaw.config import Settings
from multiclaw.tenancy.context import TenantContext

logger = logging.getLogger(__name__)


async def compute_embeddings(
    texts: Sequence[str],
    *,
    settings: Settings,
    secret_resolver: Any | None = None,
    context: TenantContext | None = None,
) -> list[list[float]] | None:
    """Compute embeddings via configured OpenAI-compatible provider, or None if disabled/unavailable."""
    provider_name = (getattr(settings.llm, "embedding_provider", "") or "").strip()
    model_name = (getattr(settings.llm, "embedding_model", "") or "text-embedding-3-small").strip()
    items = [text for text in texts if text.strip()]
    if not provider_name or not items:
        return None

    provider_cfg = settings.llm.providers.get(provider_name, {})
    base_url = str(provider_cfg.get("base_url") or "").rstrip("/")
    api_key = str(provider_cfg.get("api_key") or "")

    if secret_resolver is not None and context is not None:
        try:
            resolved = await secret_resolver.resolve_credentials(
                context,
                provider_name=provider_name,
                base_url=base_url,
                platform_value=api_key,
            )
            base_url = str(resolved.base_url or base_url).rstrip("/")
            if resolved.api_key is not None:
                api_key = resolved.api_key.decode() if hasattr(resolved.api_key, "decode") else bytes(resolved.api_key).decode("utf-8", errors="ignore")
        except Exception:
            logger.debug("Falling back to platform embedding config for provider %s", provider_name)

    if not base_url:
        base_url = "https://api.openai.com/v1"
    if not api_key:
        return None

    endpoint = base_url if base_url.endswith("/embeddings") else f"{base_url}/embeddings"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(
                endpoint,
                headers=headers,
                json={"model": model_name, "input": list(texts)},
            )
            response.raise_for_status()
            payload = response.json()
        data = payload.get("data")
        if not isinstance(data, list) or len(data) != len(texts):
            return None
        vectors: list[list[float]] = []
        for row in data:
            emb = row.get("embedding") if isinstance(row, dict) else None
            if not isinstance(emb, list) or not emb:
                return None
            vectors.append([float(val) for val in emb])
        return vectors
    except Exception as exc:
        logger.warning("Embedding request failed (%s); falling back to BM25 search", type(exc).__name__)
        return None
