"""Redacted, structured trace collection for terminal runs (read-only archive)."""
from __future__ import annotations

import json
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.evolution.models import TraceRecord, failure_signature, sanitize_summary
from multiclaw.evolution.triggers import in_cooldown, proposals_today
from multiclaw.storage.schema import evolution_traces, memory_entries, tool_executions
from multiclaw.tenancy.context import TenantContext

# Run outcomes worth archiving; cancellations are user intent, not failures.
FAILURE_STATUSES = frozenset({"failed_terminal", "blocked_corrupt", "blocked_incompatible"})
BUNDLE_DIGEST_UNVERSIONED = "unversioned"


def _run_usage_id(context: TenantContext) -> str:
    scope = f"{context.tenant_id}:{context.workspace_id}:{context.run_id}"
    return str(uuid5(NAMESPACE_URL, "multiclaw:run-usage:" + scope))


class TraceCollector:
    def __init__(self, settings, *, max_run_tokens: int = 0) -> None:
        self._settings = settings
        self._max_run_tokens = max_run_tokens

    async def collect(
        self,
        conn: AsyncConnection,
        context: TenantContext,
        *,
        outcome_status: str,
        bundle_digest: str | None = None,
        signals: list[str] | None = None,
        now_ms: int | None = None,
    ) -> TraceRecord | None:
        if context.session_id is None or context.run_id is None:
            return None
        if outcome_status not in FAILURE_STATUSES and outcome_status != "completed":
            return None
        now = int(time.time() * 1000) if now_ms is None else now_ms
        scope = (
            evolution_traces.c.tenant_id == context.tenant_id,
            evolution_traces.c.workspace_id == context.workspace_id,
        )
        exists = await conn.execute(
            select(evolution_traces.c.trace_id).where(*scope, evolution_traces.c.run_id == context.run_id).limit(1)
        )
        if exists.first() is not None:
            return None

        usage_row = (
            await conn.execute(
                select(memory_entries.c.metadata_json).where(
                    memory_entries.c.tenant_id == context.tenant_id,
                    memory_entries.c.workspace_id == context.workspace_id,
                    memory_entries.c.id == _run_usage_id(context),
                )
            )
        ).scalar_one_or_none()
        usage_meta = json.loads(usage_row) if usage_row else {}
        online_tokens = max(0, int(usage_meta.get("total_tokens", 0) or 0))
        model_calls = max(0, int(usage_meta.get("model_calls", 0) or 0))

        exec_rows = (
            await conn.execute(
                select(
                    tool_executions.c.tool_name,
                    tool_executions.c.execution_status,
                    tool_executions.c.recovery_strategy,
                )
                .where(
                    tool_executions.c.tenant_id == context.tenant_id,
                    tool_executions.c.workspace_id == context.workspace_id,
                    tool_executions.c.run_id == context.run_id,
                )
                .order_by(tool_executions.c.created_at)
            )
        ).mappings().all()

        failed_tools: list[dict[str, str]] = []
        first_fail: dict[str, str] = {}
        recovered_tools: list[list[str]] = []
        for row in exec_rows:
            name, status = row["tool_name"], row["execution_status"]
            if status != "succeeded":
                first_fail.setdefault(name, status)
                failed_tools.append({
                    "tool_name": name,
                    "execution_status": status,
                    "recovery_strategy": row["recovery_strategy"],
                })
            elif name in first_fail:
                recovered_tools.append([name, first_fail.pop(name)])

        signal_list = list(dict.fromkeys(signals or ()))
        high_cost = self._max_run_tokens > 0 and online_tokens >= int(self._max_run_tokens * 0.8)

        if outcome_status in FAILURE_STATUSES:
            trigger_kind = "run_failed"
        elif signal_list:
            trigger_kind = "resilience_intervention"
        elif high_cost:
            trigger_kind = "cost_anomaly"
        elif recovered_tools:
            trigger_kind = "recovered"
        else:
            return None

        last_fail = failed_tools[-1] if failed_tools else None
        tool_name = last_fail["tool_name"] if last_fail else (recovered_tools[0][0] if recovered_tools else "")
        error_class = last_fail["execution_status"] if last_fail else (
            ",".join(signal_list) if signal_list else ("high_cost" if high_cost else "")
        )
        signature = failure_signature(
            outcome_status=outcome_status, tool_name=tool_name, error_class=error_class
        )

        if trigger_kind == "run_failed":
            cooling = await in_cooldown(
                conn,
                context.tenant_id,
                context.workspace_id,
                signature,
                now_ms=now,
                cooldown_minutes=self._settings.cooldown_minutes,
            )
            capped = (
                await proposals_today(conn, context.tenant_id, context.workspace_id, now_ms=now)
                >= self._settings.max_proposals_per_day
            )
            eligible = not cooling and not capped
        else:
            cooling, capped, eligible = False, False, False

        round_count = max(model_calls, len(exec_rows))
        summary = {
            "tool_name": tool_name,
            "error_class": error_class,
            "failed_tools": failed_tools[-5:],
            "recovered_tools": recovered_tools[:5],
            "resilience_signals": signal_list,
            "online_tokens": online_tokens,
            "model_calls": model_calls,
            "tool_exec_count": len(exec_rows),
            "proposal_eligible": eligible,
            "cooldown": cooling,
            "daily_cap": capped,
        }
        trace = TraceRecord(
            str(uuid4()), context.run_id, signature, trigger_kind, outcome_status, eligible, summary
        )
        await conn.execute(
            insert(evolution_traces).values(
                trace_id=trace.trace_id,
                tenant_id=context.tenant_id,
                workspace_id=context.workspace_id,
                session_id=context.session_id,
                run_id=context.run_id,
                artifact_bundle_digest=(bundle_digest or BUNDLE_DIGEST_UNVERSIONED)[:80],
                failure_signature=signature,
                trigger_kind=trace.trigger_kind,
                verifier_level="L0",
                outcome_status=outcome_status,
                online_tokens=online_tokens,
                round_count=round_count,
                redacted_summary_json=sanitize_summary(summary),
                created_at=now,
            )
        )
        return trace
