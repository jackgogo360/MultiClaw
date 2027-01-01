"""Adapter from the runtime's tenant-aware model router to evolution generators with accounting."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from multiclaw.context import estimate_tokens
from multiclaw.runtime.inference import inference_purpose, record_tenant_usage
from multiclaw.tenancy.context import TenantContext

logger = logging.getLogger(__name__)
MAX_PROPOSER_OUTPUT_TOKENS = 1500


@dataclass(frozen=True)
class ProposerOutput:
    text: str
    tokens: int = 0


def _extract_tokens(usage: Any, prompt: str, text: str) -> int:
    if hasattr(usage, "model_dump"):
        usage = usage.model_dump()
    if isinstance(usage, dict):
        inp = max(0, int(usage.get("input_tokens", 0) or 0))
        out = max(0, int(usage.get("output_tokens", 0) or 0))
        total = max(inp + out, int(usage.get("total_tokens", 0) or 0))
        if total > 0:
            return total
    return estimate_tokens(prompt) + estimate_tokens(text)


def router_generate(runtime_factory: Any, settings: Any, *, purpose: str = "rsi_diagnose"):
    async def generate(context: TenantContext, prompt: str) -> ProposerOutput:
        router = runtime_factory._build_router(context)
        model = settings.evolution.proposer_model or settings.llm.default_model
        with inference_purpose(purpose):
            response = await router.completion(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_output_tokens=MAX_PROPOSER_OUTPUT_TOKENS,
            )
        text = response.content or ""
        used_tokens = _extract_tokens(getattr(response, "usage", None), prompt, text)
        database = getattr(runtime_factory, "database", None)
        if database is not None and used_tokens > 0:
            try:
                await record_tenant_usage(database, context, tokens=used_tokens, purpose=purpose)
            except Exception as error:
                logger.warning("evolution tenant_usage record failed error_type=%s", type(error).__name__)
        return ProposerOutput(text=text, tokens=used_tokens)

    return generate
