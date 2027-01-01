"""Tier 3a: whitelisted, range-validated harness parameters (no code, no prompts, no policy)."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from multiclaw.evolution.errors import EvolutionConflict

TARGET_KEY = "harness_params"

# key -> (settings section, attribute, min, max). Only these may ever be tuned.
PARAM_SPECS: dict[str, tuple[str, str, int, int]] = {
    "no_progress_repeat_limit": ("agent", "no_progress_repeat_limit", 2, 10),
    "reflection_max_attempts": ("agent", "reflection_max_attempts", 0, 3),
    "recent_turns": ("memory", "recent_turns", 1, 10),
    "context_response_reserve_tokens": ("memory", "context_response_reserve_tokens", 1024, 16384),
    "max_step_attempts": ("planning", "max_step_attempts", 1, 5),
    "max_revisions": ("planning", "max_revisions", 0, 10),
}


def param_specs_metadata(settings: Any | None = None) -> list[dict[str, Any]]:
    """Return UI-friendly metadata for all whitelisted Tier 3a parameters."""
    specs: list[dict[str, Any]] = []
    for key, (section, attribute, low, high) in PARAM_SPECS.items():
        current = getattr(getattr(settings, section, None), attribute, None) if settings is not None else None
        specs.append({
            "key": key,
            "section": section,
            "min": low,
            "max": high,
            "current": current,
        })
    return specs


def validate_params(params: Any) -> dict[str, int]:
    """Reject unknown keys, non-integers and out-of-range values; never coerce."""
    if not isinstance(params, dict) or not params:
        raise EvolutionConflict("params must be a non-empty object")
    clean: dict[str, int] = {}
    for key, value in params.items():
        spec = PARAM_SPECS.get(key)
        if spec is None:
            raise EvolutionConflict(f"unknown harness parameter: {key}")
        if isinstance(value, bool) or not isinstance(value, int):
            raise EvolutionConflict(f"parameter {key} must be an integer")
        if not spec[2] <= value <= spec[3]:
            raise EvolutionConflict(f"parameter {key} out of range [{spec[2]}, {spec[3]}]")
        clean[key] = value
    return clean


def canonical(params: dict[str, int]) -> str:
    return json.dumps(params, sort_keys=True, separators=(",", ":"))


def params_digest(params: dict[str, int]) -> str:
    return hashlib.sha256(canonical(params).encode()).hexdigest()


def apply_params(settings: Any, params: dict[str, int]) -> Any:
    """Return a settings copy with validated overrides; the shared settings are never mutated."""
    clean = validate_params(params)
    patched = settings.model_copy(deep=True)
    for key, value in clean.items():
        section, attribute, _low, _high = PARAM_SPECS[key]
        setattr(getattr(patched, section), attribute, value)
    return patched
