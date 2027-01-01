"""Tier 2: evidence-gated, tenant-scoped experience store (separate from chat memory)."""
from __future__ import annotations

import hashlib
import math
import re
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from sqlalchemy import insert, select, update

from multiclaw.context import estimate_tokens
from multiclaw.evolution.errors import EvolutionConflict, EvolutionNotFound
from multiclaw.security.redaction import redact
from multiclaw.storage.schema import (
    agent_runs, evolution_experiences as exp, tool_executions,
)
from multiclaw.tenancy.context import TenantContext

KINDS = ("preference", "verified_lesson")
MAX_CONTENT_CHARS = 500
MAX_CURATION_OPS = 10
RECENCY_HALF_LIFE_MS = 30 * 86_400_000
PRUNE_AFTER_MS = 30 * 86_400_000
_WORD = re.compile(r"[a-z0-9_]{3,}")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")


def _now() -> int:
    return int(time.time() * 1000)


def _scope(context: TenantContext):
    return (exp.c.tenant_id == context.tenant_id, exp.c.workspace_id == context.workspace_id)


def _words(text: str) -> set[str]:
    lowered = text.lower()
    tokens = set(_WORD.findall(lowered))
    for run in _CJK_RUN.findall(lowered):
        if len(run) == 1:
            tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


def clean(content: str) -> str:
    text = str(redact(content)).strip()
    return re.sub(r"\s+", " ", text)[:MAX_CONTENT_CHARS]


def public_experience(row: Any) -> dict[str, Any]:
    d = dict(row)
    d.pop("tenant_id", None)
    d.pop("workspace_id", None)
    return d


@dataclass(frozen=True)
class ExperienceHit:
    experience_id: str
    kind: str
    text: str
    score: float


class ExperienceStore:
    def __init__(self, database: Any) -> None:
        self._db = database

    async def _evidence_ok(self, conn, context: TenantContext, run_id: str) -> bool:
        row = (await conn.execute(select(agent_runs.c.run_status).where(
            agent_runs.c.tenant_id == context.tenant_id, agent_runs.c.workspace_id == context.workspace_id,
            agent_runs.c.run_id == run_id))).first()
        return row is not None and row[0] == "completed"

    async def add(self, context: TenantContext, *, kind: str, trigger_signature: str, content: str,
                  evidence_run_id: str | None = None, confidence: float = 0.5) -> dict[str, Any]:
        """Add (or reinforce a duplicate of) an experience; lessons need a completed evidence run."""
        if kind not in KINDS:
            raise EvolutionConflict("unknown experience kind")
        text = clean(content)
        if not text:
            raise EvolutionConflict("empty experience")
        trigger = trigger_signature.strip().lower()[:80] or "general"
        async with self._db.write_transaction() as conn:
            status = "unverified"
            if kind == "verified_lesson":
                # Objective evidence only: a user's claim is never enough.
                if not evidence_run_id or not await self._evidence_ok(conn, context, evidence_run_id):
                    raise EvolutionConflict("verified_lesson requires a completed evidence run")
                status = "verified"
            digest = hashlib.sha256(text.encode()).hexdigest()[:16]
            rows = (await conn.execute(select(exp).where(*_scope(context), exp.c.kind == kind,
                                                         exp.c.trigger_signature == trigger,
                                                         exp.c.status == "active"))).mappings().all()
            for row in rows:
                if hashlib.sha256(row["content_redacted"].encode()).hexdigest()[:16] == digest:
                    await conn.execute(update(exp).where(exp.c.experience_id == row["experience_id"]).values(
                        success_count=exp.c.success_count + 1, version=exp.c.version + 1,
                        confidence=min(1.0, row["confidence"] + 0.05), last_validated_at=_now()))
                    return await self._get(conn, context, row["experience_id"])
            experience_id = str(uuid4())
            now = _now()
            await conn.execute(insert(exp).values(
                experience_id=experience_id, tenant_id=context.tenant_id, workspace_id=context.workspace_id,
                kind=kind, trigger_signature=trigger, content_redacted=text, evidence_run_id=evidence_run_id,
                verification_status=status, confidence=max(0.0, min(1.0, confidence)), utility_score=0.5,
                hit_count=0, success_count=0, failure_count=0, status="active", version=1,
                last_validated_at=now if status == "verified" else None, created_at=now))
            return await self._get(conn, context, experience_id)

    async def _get(self, conn, context: TenantContext, experience_id: str) -> dict[str, Any]:
        row = (await conn.execute(select(exp).where(*_scope(context),
                                                    exp.c.experience_id == experience_id))).mappings().first()
        if row is None:
            raise EvolutionNotFound("experience not found")
        return public_experience(row)

    async def get(self, context: TenantContext, experience_id: str) -> dict[str, Any]:
        async with self._db.connect() as conn:
            return await self._get(conn, context, experience_id)

    async def list(self, context: TenantContext, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        query = select(exp).where(*_scope(context))
        if status:
            query = query.where(exp.c.status == status)
        async with self._db.connect() as conn:
            rows = (await conn.execute(query.order_by(exp.c.created_at.desc()).limit(min(limit, 200)))).mappings().all()
        return [public_experience(r) for r in rows]

    async def retire(self, context: TenantContext, experience_id: str, *, expected_version: int) -> dict[str, Any]:
        async with self._db.write_transaction() as conn:
            result = await conn.execute(update(exp).where(
                *_scope(context), exp.c.experience_id == experience_id, exp.c.version == expected_version,
                exp.c.status == "active").values(status="retired", version=exp.c.version + 1))
            if result.rowcount != 1:
                if (await conn.execute(select(exp.c.experience_id).where(
                        *_scope(context), exp.c.experience_id == experience_id))).first() is None:
                    raise EvolutionNotFound("experience not found")
                raise EvolutionConflict("experience state or version conflict")
            return await self._get(conn, context, experience_id)

    async def curate(self, context: TenantContext, ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Incremental item-level curation (add/reinforce/demote/supersede/retire); never a rewrite."""
        if len(ops) > MAX_CURATION_OPS:
            raise EvolutionConflict("too many curation operations")
        results = []
        for op in ops:
            name = op.get("op")
            if name == "add":
                results.append(await self.add(
                    context, kind=op["kind"], trigger_signature=op.get("trigger_signature", ""),
                    content=op["content"], evidence_run_id=op.get("evidence_run_id"),
                    confidence=float(op.get("confidence", 0.5))))
            elif name in ("reinforce", "demote"):
                results.append(await self._adjust(context, op["experience_id"], success=name == "reinforce"))
            elif name == "retire":
                current = await self.get(context, op["experience_id"])
                results.append(await self.retire(context, op["experience_id"], expected_version=current["version"]))
            elif name == "supersede":
                old = await self.get(context, op["experience_id"])
                new = await self.add(context, kind=old["kind"], trigger_signature=old["trigger_signature"],
                                     content=op["content"], evidence_run_id=op.get("evidence_run_id"),
                                     confidence=float(op.get("confidence", old["confidence"])))
                await self.retire(context, old["experience_id"], expected_version=old["version"])
                results.append(new)
            else:
                raise EvolutionConflict("unsupported curation operation")
        return results

    async def _adjust(self, context: TenantContext, experience_id: str, *, success: bool) -> dict[str, Any]:
        await self.record_outcome(context, [experience_id], success=success)
        return await self.get(context, experience_id)

    async def record_hits(self, context: TenantContext, ids: list[str]) -> None:
        if not ids:
            return
        async with self._db.write_transaction() as conn:
            await conn.execute(update(exp).where(*_scope(context), exp.c.experience_id.in_(ids)).values(
                hit_count=exp.c.hit_count + 1))

    async def record_outcome(self, context: TenantContext, ids: list[str], *, success: bool) -> None:
        """Credit assignment: update counts, Laplace-smoothed utility, and prune persistent losers."""
        if not ids:
            return
        async with self._db.write_transaction() as conn:
            rows = (await conn.execute(select(exp).where(*_scope(context), exp.c.experience_id.in_(ids)))).mappings().all()
            for row in rows:
                s = row["success_count"] + int(success)
                f = row["failure_count"] + int(not success)
                utility = (s + 1) / (s + f + 2)
                values = {"success_count": s, "failure_count": f, "utility_score": utility,
                          "version": exp.c.version + 1, "last_validated_at": _now()}
                if f >= 3 and utility < 0.3:
                    values["status"] = "retired"
                await conn.execute(update(exp).where(exp.c.experience_id == row["experience_id"]).values(**values))

    async def prune_stale(self, context: TenantContext) -> int:
        cutoff = _now() - PRUNE_AFTER_MS
        async with self._db.write_transaction() as conn:
            result = await conn.execute(update(exp).where(
                *_scope(context), exp.c.status == "active", exp.c.hit_count == 0,
                exp.c.created_at < cutoff).values(status="retired", version=exp.c.version + 1))
            return result.rowcount or 0

    async def prune_all_stale(self, *, now_ms: int | None = None) -> int:
        """Scheduled cleanup: retire unused active experiences older than PRUNE_AFTER_MS."""
        cutoff = (_now() if now_ms is None else now_ms) - PRUNE_AFTER_MS
        async with self._db.write_transaction() as conn:
            result = await conn.execute(update(exp).where(
                exp.c.status == "active", exp.c.hit_count == 0,
                exp.c.created_at < cutoff).values(status="retired", version=exp.c.version + 1))
            return result.rowcount or 0

    async def select_hits(self, context: TenantContext, query: str, *, top_k: int = 3,
                          token_cap: int = 300, now_ms: int | None = None) -> list[ExperienceHit]:
        """Rank by relevance * confidence * recency * utility within a bounded token sub-budget."""
        now = _now() if now_ms is None else now_ms
        async with self._db.connect() as conn:
            rows = (await conn.execute(select(exp).where(*_scope(context), exp.c.status == "active")
                                       .order_by(exp.c.created_at.desc()).limit(200))).mappings().all()
        q = _words(query)
        scored: list[ExperienceHit] = []
        for row in rows:
            terms = _words(row["trigger_signature"].replace(":", " ") + " " + row["content_redacted"])
            overlap = len(q & terms)
            if row["kind"] == "preference":
                relevance = 0.3  # style hints only; never outrank a relevant lesson
            elif overlap == 0:
                continue
            else:
                relevance = overlap / math.sqrt(max(len(terms), 1))
            age = max(0, now - (row["last_validated_at"] or row["created_at"]))
            recency = 0.5 ** (age / RECENCY_HALF_LIFE_MS)
            score = relevance * row["confidence"] * max(recency, 0.05) * row["utility_score"]
            scored.append(ExperienceHit(row["experience_id"], row["kind"], row["content_redacted"], score))
        scored.sort(key=lambda h: h.score, reverse=True)
        chosen, used, prefs = [], 0, 0
        for hit in scored:
            if hit.kind == "preference":
                if prefs >= 1:
                    continue
                prefs += 1
            tokens = estimate_tokens(hit.text)
            if len(chosen) >= top_k or used + tokens > token_cap:
                continue
            chosen.append(hit)
            used += tokens
        return chosen

    async def recovered_tools(self, context: TenantContext, run_id: str) -> list[tuple[str, str]]:
        """(tool, failure_status) pairs where a failure was followed by a success in the same run."""
        async with self._db.connect() as conn:
            rows = (await conn.execute(select(tool_executions.c.tool_name, tool_executions.c.execution_status,
                                              tool_executions.c.created_at)
                                       .where(tool_executions.c.tenant_id == context.tenant_id,
                                              tool_executions.c.workspace_id == context.workspace_id,
                                              tool_executions.c.run_id == run_id)
                                       .order_by(tool_executions.c.created_at))).mappings().all()
        failed: dict[str, str] = {}
        recovered: list[tuple[str, str]] = []
        for row in rows:
            name, status = row["tool_name"], row["execution_status"]
            if status != "succeeded":
                failed.setdefault(name, status)
            elif name in failed:
                recovered.append((name, failed.pop(name)))
        return recovered
