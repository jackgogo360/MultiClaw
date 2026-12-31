"""Adapter from the runtime's tenant-aware model router to the proposer's ``generate``."""
from __future__ import annotations

from typing import Any

from multiclaw.runtime.inference import inference_purpose
from multiclaw.tenancy.context import TenantContext

MAX_PROPOSER_OUTPUT_TOKENS = 1500


def router_generate(runtime_factory: Any, settings: Any):
    async def generate(context: TenantContext, prompt: str) -> str:
        router = runtime_factory._build_router(context)
        model = settings.evolution.proposer_model or settings.llm.default_model
        with inference_purpose("rsi_diagnose"):
            response = await router.completion(
                model=model, messages=[{"role": "user", "content": prompt}],
                max_output_tokens=MAX_PROPOSER_OUTPUT_TOKENS)
        return response.content or ""

    return generate
