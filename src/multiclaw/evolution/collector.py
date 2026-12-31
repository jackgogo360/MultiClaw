"""Redacted, structured trace collection for terminal runs (read-only archive)."""
from __future__ import annotations

import time
from uuid import uuid4

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.evolution.models import TraceRecord, failure_signature, sanitize_summary
from multiclaw.evolution.triggers import in_cooldown, proposals_today
from multiclaw.storage.schema import agent_runs, evolution_traces, tool_executions
from multiclaw.tenancy.context import TenantContext

# Run outcomes worth archiving; cancellations are user intent, not failures.
FAILURE_STATUSES = frozenset({"failed_terminal", "blocked_corrupt", "blocked_incompatible"})
BUNDLE_DIGEST_UNVERSIONED = "unversioned"


class TraceCollector:
    def __init__(self, settings) -> None:
        self._settings = settings

    async def collect(self, conn: AsyncConnection, context: TenantContext, *,
                      outcome_status: str, now_ms: int | None = None) -> TraceRecord | None:
        if outcome_status not in FAILURE_STATUSES or context.session_id is None or context.run_id is None:
            return None
        now = int(time.time() * 1000) if now_ms is None else now_ms
        scope = (evolution_traces.c.tenant_id == context.tenant_id,
                 evolution_traces.c.workspace_id == context.workspace_id)
        exists = await conn.execute(select(evolution_traces.c.trace_id).where(
            *scope, evolution_traces.c.run_id == context.run_id).limit(1))
        if exists.first() is not None:
            return None
        failed = (await conn.execute(
            select(tool_executions.c.tool_name, tool_executions.c.execution_status)
            .where(tool_executions.c.tenant_id == context.tenant_id,
                   tool_executions.c.workspace_id == context.workspace_id,
                   tool_executions.c.run_id == context.run_id,
                   tool_executions.c.execution_status != "succeeded")
            .order_by(tool_executions.c.created_at.desc()).limit(1))).mappings().first()
        tool_name = failed["tool_name"] if failed else ""
        error_class = failed["execution_status"] if failed else ""
        signature = failure_signature(outcome_status=outcome_status, tool_name=tool_name,
                                      error_class=error_class)
        cooling = await in_cooldown(conn, context.tenant_id, context.workspace_id, signature,
                                    now_ms=now, cooldown_minutes=self._settings.cooldown_minutes)
        capped = await proposals_today(conn, context.tenant_id, context.workspace_id, now_ms=now) \
            >= self._settings.max_proposals_per_day
        eligible = not cooling and not capped
        summary = {"tool_name": tool_name, "error_class": error_class,
                   "proposal_eligible": eligible, "cooldown": cooling, "daily_cap": capped}
        trace = TraceRecord(str(uuid4()), context.run_id, signature, "run_failed", outcome_status,
                            eligible, summary)
        await conn.execute(insert(evolution_traces).values(
            trace_id=trace.trace_id, tenant_id=context.tenant_id, workspace_id=context.workspace_id,
            session_id=context.session_id, run_id=context.run_id,
            artifact_bundle_digest=BUNDLE_DIGEST_UNVERSIONED, failure_signature=signature,
            trigger_kind=trace.trigger_kind, verifier_level="L0", outcome_status=outcome_status,
            online_tokens=0, round_count=0, redacted_summary_json=sanitize_summary(summary),
            created_at=now))
        return trace
