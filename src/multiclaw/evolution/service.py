"""EvolutionService: lifecycle owner for tracing; inert unless explicitly enabled."""
from __future__ import annotations

import logging
from typing import Any

from multiclaw.evolution.collector import TraceCollector
from multiclaw.evolution.models import TraceRecord
from multiclaw.tenancy.context import TenantContext

logger = logging.getLogger(__name__)


class EvolutionService:
    def __init__(self, database: Any, settings: Any) -> None:
        self._database = database
        self._settings = settings
        self._collector = TraceCollector(settings)
        self._revoked: set[str] = set()
        self._closed = False

    @property
    def enabled(self) -> bool:
        return bool(self._settings.enabled) and not self._closed

    async def on_run_terminal(self, context: TenantContext, outcome_status: str) -> TraceRecord | None:
        """Archive a redacted trace for a failed terminal run. Never raises."""
        if not self.enabled or context.tenant_id in self._revoked:
            return None
        try:
            async with self._database.write_transaction() as conn:
                return await self._collector.collect(conn, context, outcome_status=outcome_status)
        except Exception as error:  # observation must never affect the run
            logger.warning("evolution trace failed error_type=%s", type(error).__name__)
            return None

    async def revoke(self, tenant_id: str) -> None:
        self._revoked.add(tenant_id)

    async def close(self) -> None:
        self._closed = True
