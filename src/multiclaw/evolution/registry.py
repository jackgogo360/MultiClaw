"""Versioned artifact registry with CAS state transitions (tenant/workspace scoped)."""
from __future__ import annotations

import json
import time
from typing import Any
from uuid import uuid4

from sqlalchemy import func, insert, select, update

from multiclaw.evolution.errors import EvolutionConflict, EvolutionNotFound
from multiclaw.storage.schema import (
    evolution_artifacts as art, evolution_eval_anchors as anchors,
    evolution_proposals as prop, evolution_traces as traces, evolution_verifications as ver,
)
from multiclaw.tenancy.context import TenantContext

ACTIVE_SLOT = "A"


def _now() -> int:
    return int(time.time() * 1000)


def _scope(table, context: TenantContext):
    return (table.c.tenant_id == context.tenant_id, table.c.workspace_id == context.workspace_id)


def public_proposal(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["patch_payload"] = json.loads(d.pop("patch_payload_json"))
    for key in ("tenant_id", "workspace_id"):
        d.pop(key, None)
    return d


def public_artifact(row: Any) -> dict[str, Any]:
    d = dict(row)
    for key in ("tenant_id", "workspace_id", "active_slot"):
        d.pop(key, None)
    return d


class ArtifactRegistry:
    def __init__(self, database: Any) -> None:
        self._db = database

    # ---- traces -------------------------------------------------------
    async def get_trace(self, context: TenantContext, trace_id: str) -> dict[str, Any] | None:
        async with self._db.connect() as conn:
            row = (await conn.execute(select(traces).where(*_scope(traces, context),
                                                           traces.c.trace_id == trace_id))).mappings().first()
        return dict(row) if row else None

    # ---- proposals ----------------------------------------------------
    async def create_proposal(self, context: TenantContext, *, trace_id: str, tier: str, target_key: str,
                              signature: str, candidate_digest: str, payload: dict[str, Any],
                              rationale: str, base_artifact_id: str | None, base_digest: str | None,
                              search_tokens: int) -> dict[str, Any]:
        now, proposal_id = _now(), str(uuid4())
        async with self._db.write_transaction() as conn:
            await conn.execute(insert(prop).values(
                proposal_id=proposal_id, tenant_id=context.tenant_id, workspace_id=context.workspace_id,
                source_trace_id=trace_id, target_tier=tier, target_key=target_key, failure_signature=signature,
                base_artifact_id=base_artifact_id, base_digest=base_digest, candidate_digest=candidate_digest,
                patch_payload_json=json.dumps(payload), rationale_redacted=rationale, status="draft",
                search_tokens=search_tokens, eval_tokens=0, estimated_cost=None, version=1,
                created_at=now, updated_at=now))
        return await self.get_proposal(context, proposal_id)

    async def get_proposal(self, context: TenantContext, proposal_id: str) -> dict[str, Any]:
        async with self._db.connect() as conn:
            row = (await conn.execute(select(prop).where(*_scope(prop, context),
                                                         prop.c.proposal_id == proposal_id))).mappings().first()
        if row is None:
            raise EvolutionNotFound("proposal not found")
        return public_proposal(row)

    async def list_proposals(self, context: TenantContext, status: str | None = None,
                             limit: int = 50) -> list[dict[str, Any]]:
        query = select(prop).where(*_scope(prop, context))
        if status:
            query = query.where(prop.c.status == status)
        async with self._db.connect() as conn:
            rows = (await conn.execute(query.order_by(prop.c.created_at.desc()).limit(min(limit, 200)))).mappings().all()
        return [public_proposal(r) for r in rows]

    async def transition(self, context: TenantContext, proposal_id: str, *, expected_version: int,
                         allowed_from: set[str], to: str, eval_tokens: int = 0) -> dict[str, Any]:
        async with self._db.write_transaction() as conn:
            result = await conn.execute(update(prop).where(
                *_scope(prop, context), prop.c.proposal_id == proposal_id,
                prop.c.version == expected_version, prop.c.status.in_(allowed_from)
            ).values(status=to, version=prop.c.version + 1, updated_at=_now(),
                     eval_tokens=prop.c.eval_tokens + eval_tokens))
            if result.rowcount != 1:
                exists = (await conn.execute(select(prop.c.proposal_id).where(
                    *_scope(prop, context), prop.c.proposal_id == proposal_id))).first()
                if exists is None:
                    raise EvolutionNotFound("proposal not found")
                raise EvolutionConflict("proposal state or version conflict")
        return await self.get_proposal(context, proposal_id)

    async def add_verification(self, context: TenantContext, proposal_id: str, report: dict[str, Any]) -> str:
        verification_id = str(uuid4())
        async with self._db.write_transaction() as conn:
            await conn.execute(insert(ver).values(
                verification_id=verification_id, tenant_id=context.tenant_id,
                workspace_id=context.workspace_id, proposal_id=proposal_id,
                verifier_level=report["verifier_level"], replay_runs=report["replay_runs"],
                replay_passes=report["replay_passes"], regression_total=report["regression_total"],
                regression_passes=report["regression_passes"],
                baseline_tokens_avg=report["baseline_tokens_avg"],
                candidate_tokens_avg=report["candidate_tokens_avg"],
                break_even_tasks=report["break_even_tasks"],
                safety_checks_json=json.dumps(report["safety_checks"]), passed=int(report["passed"]),
                report_json=json.dumps(report), created_at=_now()))
        return verification_id

    async def verifications(self, context: TenantContext, proposal_id: str) -> list[dict[str, Any]]:
        async with self._db.connect() as conn:
            rows = (await conn.execute(select(ver.c.verification_id, ver.c.verifier_level, ver.c.passed,
                                              ver.c.report_json, ver.c.created_at)
                                       .where(*_scope(ver, context), ver.c.proposal_id == proposal_id)
                                       .order_by(ver.c.created_at))).mappings().all()
        return [{"verification_id": r["verification_id"], "verifier_level": r["verifier_level"],
                 "passed": bool(r["passed"]), "created_at": r["created_at"],
                 "report": json.loads(r["report_json"])} for r in rows]

    async def is_regretted(self, context: TenantContext, candidate_digest: str) -> bool:
        """Regret Ledger: an identical candidate was already rejected/failed in this scope."""
        async with self._db.connect() as conn:
            row = await conn.execute(select(func.count()).select_from(prop).where(
                *_scope(prop, context), prop.c.candidate_digest == candidate_digest,
                prop.c.status.in_(("rejected", "failed"))))
        return (row.scalar_one() or 0) > 0

    async def search_tokens_today(self, context: TenantContext) -> int:
        since = _now() - 86_400_000
        async with self._db.connect() as conn:
            row = await conn.execute(select(func.coalesce(func.sum(prop.c.search_tokens + prop.c.eval_tokens), 0))
                                     .where(*_scope(prop, context), prop.c.created_at > since))
        return int(row.scalar_one() or 0)

    async def eval_anchors(self, context: TenantContext, limit: int) -> list[dict[str, Any]]:
        async with self._db.connect() as conn:
            rows = (await conn.execute(select(anchors).where(*_scope(anchors, context),
                                                             anchors.c.status == "active")
                                       .order_by(anchors.c.created_at).limit(limit))).mappings().all()
        return [{"anchor_id": r["anchor_id"], "task_digest": r["task_digest"],
                 "task_prompt": r["task_prompt_redacted"], "verifier_command": r["verifier_command"],
                 "expected_contract": json.loads(r["expected_contract_json"]),
                 "domain_tag": r["domain_tag"]} for r in rows]

    # ---- artifacts ----------------------------------------------------
    async def activate(self, context: TenantContext, proposal_id: str, *, expected_version: int,
                       max_active_per_tier: int, allowed_from: set[str]) -> dict[str, Any]:
        """Promote a verified/approved proposal to the single active version of its target."""
        now = _now()
        async with self._db.write_transaction() as conn:
            row = (await conn.execute(select(prop).where(*_scope(prop, context),
                                                         prop.c.proposal_id == proposal_id))).mappings().first()
            if row is None:
                raise EvolutionNotFound("proposal not found")
            if row["version"] != expected_version or row["status"] not in allowed_from:
                raise EvolutionConflict("proposal state or version conflict")
            tier, key = row["target_tier"], row["target_key"]
            current = (await conn.execute(select(art).where(
                *_scope(art, context), art.c.tier == tier, art.c.target_key == key,
                art.c.status == "active"))).mappings().first()
            if current is None:
                count = (await conn.execute(select(func.count()).select_from(art).where(
                    *_scope(art, context), art.c.tier == tier, art.c.status == "active"))).scalar_one()
                if count >= max_active_per_tier:
                    raise EvolutionConflict("active artifact limit reached; retire or consolidate first")
            else:
                await conn.execute(update(art).where(art.c.artifact_id == current["artifact_id"]).values(
                    status="retired", active_slot=None, retired_at=now, version=art.c.version + 1))
            next_version = (await conn.execute(select(func.coalesce(func.max(art.c.artifact_version), 0)).where(
                *_scope(art, context), art.c.tier == tier, art.c.target_key == key))).scalar_one() + 1
            payload = json.loads(row["patch_payload_json"])
            artifact_id = str(uuid4())
            await conn.execute(insert(art).values(
                artifact_id=artifact_id, tenant_id=context.tenant_id, workspace_id=context.workspace_id,
                tier=tier, target_key=key, artifact_version=next_version,
                parent_artifact_id=current["artifact_id"] if current else None,
                source_proposal_id=proposal_id, content_payload=payload["content"],
                content_digest=row["candidate_digest"], status="active", active_slot=ACTIVE_SLOT,
                version=1, created_at=now, activated_at=now))
            await conn.execute(update(prop).where(prop.c.proposal_id == proposal_id).values(
                status="active", version=prop.c.version + 1, updated_at=now))
        return await self.get_artifact(context, artifact_id)

    async def get_artifact(self, context: TenantContext, artifact_id: str) -> dict[str, Any]:
        async with self._db.connect() as conn:
            row = (await conn.execute(select(art).where(*_scope(art, context),
                                                       art.c.artifact_id == artifact_id))).mappings().first()
        if row is None:
            raise EvolutionNotFound("artifact not found")
        return public_artifact(row)

    async def list_artifacts(self, context: TenantContext, tier: str | None = None,
                             active_only: bool = False) -> list[dict[str, Any]]:
        query = select(art).where(*_scope(art, context))
        if tier:
            query = query.where(art.c.tier == tier)
        if active_only:
            query = query.where(art.c.status == "active")
        async with self._db.connect() as conn:
            rows = (await conn.execute(query.order_by(art.c.created_at.desc()).limit(200))).mappings().all()
        return [public_artifact(r) for r in rows]

    async def rollback(self, context: TenantContext, artifact_id: str, *, expected_version: int) -> dict[str, Any]:
        """Deactivate an active artifact and restore its predecessor (if any)."""
        now = _now()
        async with self._db.write_transaction() as conn:
            row = (await conn.execute(select(art).where(*_scope(art, context),
                                                       art.c.artifact_id == artifact_id))).mappings().first()
            if row is None:
                raise EvolutionNotFound("artifact not found")
            if row["status"] != "active" or row["version"] != expected_version:
                raise EvolutionConflict("artifact state or version conflict")
            await conn.execute(update(art).where(art.c.artifact_id == artifact_id).values(
                status="rolled_back", active_slot=None, retired_at=now, version=art.c.version + 1))
            parent_id = row["parent_artifact_id"]
            if parent_id:
                await conn.execute(update(art).where(art.c.artifact_id == parent_id,
                                                     art.c.status == "retired").values(
                    status="active", active_slot=ACTIVE_SLOT, activated_at=now, retired_at=None,
                    version=art.c.version + 1))
            if row["source_proposal_id"]:
                await conn.execute(update(prop).where(prop.c.proposal_id == row["source_proposal_id"]).values(
                    status="rolled_back", version=prop.c.version + 1, updated_at=now))
        return await self.get_artifact(context, artifact_id)

    async def record_outcome(self, context: TenantContext, artifact_ids: list[str], *, success: bool) -> None:
        if not artifact_ids:
            return
        column = art.c.post_activation_successes if success else art.c.post_activation_failures
        async with self._db.write_transaction() as conn:
            await conn.execute(update(art).where(*_scope(art, context), art.c.artifact_id.in_(artifact_ids))
                               .values({column.key: column + 1, "hit_count": art.c.hit_count + 1}))
