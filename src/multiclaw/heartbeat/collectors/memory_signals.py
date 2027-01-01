"""Deterministic Stage 1 collector for unresolved commitments and follow-up hints."""

from __future__ import annotations

from multiclaw.heartbeat.models import HeartbeatConfigRecord, SignalDelta
from multiclaw.security.redaction import redact
from multiclaw.storage.uow import TenantUnitOfWork

_DUE_WINDOW_MS = 24 * 60 * 60 * 1000


async def collect_memory_signals(
    uow: TenantUnitOfWork,
    config: HeartbeatConfigRecord,
    *,
    now_ms: int,
    for_morning_brief: bool = False,
) -> list[SignalDelta]:
    """Scan active long-term commitment/watch_hint memories with zero LLM calls."""
    entries = await uow.memory.list_long_term(
        limit=200,
        include_superseded=False,
        include_resolved=False,
    )
    last_checked = config.last_checked_at_ms or 0
    deltas: list[SignalDelta] = []

    for entry in entries:
        if entry.type not in {"commitment", "watch_hint"}:
            continue
        meta = entry.metadata or {}
        if meta.get("resolved") is True or meta.get("superseded_by"):
            continue

        due_raw = meta.get("due_at_ms")
        due_at_ms = int(due_raw) if isinstance(due_raw, (int, float)) and due_raw > 0 else None
        is_overdue = due_at_ms is not None and due_at_ms <= now_ms
        is_due_soon = (
            due_at_ms is not None
            and not is_overdue
            and due_at_ms <= now_ms + _DUE_WINDOW_MS
        )
        is_newly_recorded = int(entry.created_at) > last_checked

        if not (is_overdue or is_due_soon or is_newly_recorded or for_morning_brief):
            continue

        if is_overdue:
            stage = "overdue"
            title = "Overdue Follow-up Reminder"
        elif is_due_soon:
            stage = "due_soon"
            title = "Upcoming Follow-up Reminder"
        elif for_morning_brief:
            stage = "brief"
            title = "Active Follow-up Item"
        else:
            stage = f"new:{entry.created_at}"
            title = "Recorded Follow-up Reminder"

        safe_content = str(redact(entry.content)).strip()[:360]
        dedupe_key = f"memory:{entry.id}:{stage}"
        deltas.append(
            SignalDelta(
                source="memory",
                category="memory_reminder",
                dedupe_key=dedupe_key,
                title=title,
                summary=safe_content,
                evidence={
                    "memory_id": entry.id,
                    "memory_type": entry.type,
                    "due_at_ms": due_at_ms,
                    "stage": stage,
                },
                memory_ids=(entry.id,),
            )
        )

    return deltas
