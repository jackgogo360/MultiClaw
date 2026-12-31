"""Trigger policy: which trace may lead to a proposal (cooldown and daily caps)."""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.storage.schema import evolution_proposals, evolution_traces

MS_PER_MINUTE = 60_000
MS_PER_DAY = 86_400_000


async def in_cooldown(conn: AsyncConnection, tenant_id: str, workspace_id: str,
                      signature: str, *, now_ms: int, cooldown_minutes: int) -> bool:
    """True if the same failure signature was already traced inside the window."""
    row = await conn.execute(
        select(func.count()).select_from(evolution_traces).where(
            evolution_traces.c.tenant_id == tenant_id,
            evolution_traces.c.workspace_id == workspace_id,
            evolution_traces.c.failure_signature == signature,
            evolution_traces.c.created_at > now_ms - cooldown_minutes * MS_PER_MINUTE))
    return (row.scalar_one() or 0) > 0


async def proposals_today(conn: AsyncConnection, tenant_id: str, workspace_id: str, *, now_ms: int) -> int:
    row = await conn.execute(
        select(func.count()).select_from(evolution_proposals).where(
            evolution_proposals.c.tenant_id == tenant_id,
            evolution_proposals.c.workspace_id == workspace_id,
            evolution_proposals.c.created_at > now_ms - MS_PER_DAY))
    return row.scalar_one() or 0
