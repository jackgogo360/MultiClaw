"""Single-process polling worker for Proactive Heartbeat inspection."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from multiclaw.config.settings import Settings
from multiclaw.heartbeat.dispatcher import ProactiveDispatcher
from multiclaw.heartbeat.models import HeartbeatConfigRecord
from multiclaw.heartbeat.repository import list_due_heartbeat_configs
from multiclaw.heartbeat.triage import execute_heartbeat_cycle
from multiclaw.secrets.resolver import SecretResolver
from multiclaw.storage.engine import Database
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy.context import TenantContext
from multiclaw.tenancy.workspace import WorkspaceResolver
from multiclaw.tools.network_policy import NetworkPolicy

logger = logging.getLogger(__name__)


class HeartbeatWorker:
    """Periodically scans due tenant heartbeat configs, claims via CAS, and runs Stage 1 -> Stage 2."""

    def __init__(
        self,
        *,
        database: Database,
        settings: Settings,
        workspace_resolver: WorkspaceResolver | None = None,
        secret_resolver: SecretResolver | None = None,
        dispatcher: ProactiveDispatcher | None = None,
        network_policy: NetworkPolicy | None = None,
    ) -> None:
        self._database = database
        self._settings = settings
        self._workspace_resolver = workspace_resolver
        self._secret_resolver = secret_resolver
        self._dispatcher = dispatcher
        self._network_policy = network_policy
        self._tenant_tasks: dict[str, set[asyncio.Task[Any]]] = {}
        self._closed = False

    async def run_once(self, *, batch_size: int = 10, now_ms: int | None = None) -> int:
        if self._closed or not getattr(getattr(self._settings, "heartbeat", None), "enabled", False):
            return 0
        cutoff = int(time.time() * 1000) if now_ms is None else int(now_ms)
        async with self._database.connect() as conn:
            due = await list_due_heartbeat_configs(conn, now_ms=cutoff, limit=batch_size)
        processed = 0
        for config in due:
            if self._closed:
                break
            if await self._process_config(config, now_ms=cutoff):
                processed += 1
        return processed

    async def _process_config(self, config: HeartbeatConfigRecord, *, now_ms: int) -> bool:
        context = TenantContext(config.tenant_id, config.workspace_id)
        next_check = now_ms + max(5, config.interval_minutes) * 60_000
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as uow:
            claimed = await uow.heartbeat.claim_due_config(
                expected_version=config.version,
                next_check_at_ms=next_check,
            )
            if not claimed:
                return False

        workspace_root = None
        if self._workspace_resolver is not None:
            try:
                workspace_root = self._workspace_resolver.resolve(context, create=False)
            except Exception:
                workspace_root = None

        coro = execute_heartbeat_cycle(
            database=self._database,
            settings=self._settings,
            context=context,
            workspace_root=workspace_root,
            secret_resolver=self._secret_resolver,
            network_policy=self._network_policy,
            dispatcher=self._dispatcher,
            now_ms=now_ms,
        )
        task = asyncio.create_task(coro)
        bucket = self._tenant_tasks.setdefault(config.tenant_id, set())
        bucket.add(task)
        try:
            await task
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "heartbeat cycle failed tenant=%s workspace=%s",
                config.tenant_id,
                config.workspace_id,
            )
            return False
        finally:
            bucket.discard(task)
            if not bucket:
                self._tenant_tasks.pop(config.tenant_id, None)

    async def revoke_tenant(self, tenant_id: str) -> None:
        tasks = list(self._tenant_tasks.pop(tenant_id, ()))
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        self._closed = True
        all_tasks: list[asyncio.Task[Any]] = []
        for bucket in list(self._tenant_tasks.values()):
            all_tasks.extend(bucket)
        self._tenant_tasks.clear()
        for task in all_tasks:
            task.cancel()
        if all_tasks:
            await asyncio.gather(*all_tasks, return_exceptions=True)

    async def run_until_stopped(
        self,
        *,
        stop_event: asyncio.Event,
        interval_seconds: float | None = None,
        batch_size: int = 10,
    ) -> None:
        poll_s = float(
            interval_seconds
            if interval_seconds is not None
            else getattr(getattr(self._settings, "heartbeat", None), "poll_interval_seconds", 30.0)
        )
        poll_s = max(1.0, poll_s)
        while not stop_event.is_set():
            try:
                await self.run_once(batch_size=batch_size)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("heartbeat worker iteration failed")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll_s)
            except TimeoutError:
                continue
