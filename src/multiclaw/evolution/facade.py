"""Read-only facade used by the online runtime; inert when evolution is disabled."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from multiclaw.evolution import harness_params
from multiclaw.evolution.skill_codec import bundle_digest, to_skill
from multiclaw.skills.types import Skill
from multiclaw.tenancy.context import TenantContext


@dataclass(frozen=True)
class ArtifactBundle:
    """Frozen snapshot of active artifacts captured once at run start."""
    digest: str = "empty"
    skills: list[Skill] = field(default_factory=list)
    artifact_ids: list[str] = field(default_factory=list)


class EvolutionReadFacade:
    def __init__(self, registry: Any, settings: Any) -> None:
        self._registry = registry
        self._settings = settings

    async def snapshot(self, context: TenantContext) -> ArtifactBundle:
        if not self._settings.enabled or "tier1" not in self._settings.allowed_tiers:
            return ArtifactBundle()
        rows = await self._registry.list_artifacts(context, tier="tier1", active_only=True)
        skills, ids, pairs = [], [], []
        for row in rows:
            try:
                skills.append(to_skill(row["target_key"], row["content_payload"]))
            except Exception:  # a corrupt artifact must never break a run
                continue
            ids.append(row["artifact_id"])
            pairs.append((row["target_key"], row["content_digest"]))
        return ArtifactBundle(bundle_digest(pairs), skills, ids)

    async def harness_params(self, context: TenantContext) -> dict[str, int]:
        """Active Tier 3a overrides; empty on any problem so a bad artifact never blocks a run."""
        if not self._settings.enabled or "tier3a" not in self._settings.allowed_tiers:
            return {}
        try:
            rows = await self._registry.list_artifacts(context, tier="tier3a", active_only=True)
            for row in rows:
                if row["target_key"] == harness_params.TARGET_KEY:
                    return harness_params.validate_params(json.loads(row["content_payload"]))
        except Exception:
            return {}
        return {}
