from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
import logging

from multiclaw.config.settings import Settings
from multiclaw.im.dispatcher import IMDispatcher
from multiclaw.im.models import IMGatewayRecord
from multiclaw.im.providers.base import IMProviderAdapter
from multiclaw.im.repository import IMSystemRepository
from multiclaw.storage.engine import Database

logger = logging.getLogger(__name__)


class IMGatewayWorker:
    """Manages async WebSocket / Socket Mode tasks for enabled long_conn gateways."""

    def __init__(
        self,
        *,
        database: Database,
        settings: Settings,
        dispatcher: IMDispatcher,
        providers: dict[str, IMProviderAdapter],
    ) -> None:
        self._database = database
        self._settings = settings
        self._dispatcher = dispatcher
        self._providers = providers
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._stop_events: dict[str, asyncio.Event] = {}
        self._tenant_gateways: dict[str, set[str]] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    def _im_enabled(self) -> bool:
        return bool(getattr(getattr(self._settings, "im", None), "enabled", False))

    async def start(self) -> None:
        if not self._im_enabled():
            return
        async with self._database.connect() as conn:
            repo = IMSystemRepository(conn, self._database.dialect)
            gateways = await repo.list_enabled_long_conn_gateways()
        for gateway in gateways:
            await self.sync_gateway(gateway)

    async def sync_gateway(self, gateway: IMGatewayRecord) -> None:
        async with self._lock:
            if self._closed or not self._im_enabled():
                return
            await self._stop_gateway_locked(gateway.gateway_id)
            if not (gateway.enabled and gateway.transport_mode == "long_conn"):
                await self._set_status(gateway.gateway_id, "disconnected", None)
                return
            provider = self._providers.get(gateway.platform)
            if provider is None:
                return
            try:
                credentials = self._dispatcher.decrypt_gateway_credentials(gateway)
            except Exception:
                await self._set_status(gateway.gateway_id, "error", "secret_decrypt_failed")
                return

            stop_event = asyncio.Event()
            self._stop_events[gateway.gateway_id] = stop_event
            self._tenant_gateways.setdefault(gateway.tenant_id, set()).add(gateway.gateway_id)

            async def _on_status(status: str, error_code: str | None) -> None:
                await self._set_status(gateway.gateway_id, status, error_code)

            async def _runner() -> None:
                try:
                    await provider.run_long_connection(
                        gateway,
                        credentials,
                        on_message=self._dispatcher.handle_inbound_message,
                        on_card_action=self._dispatcher.handle_card_action,
                        on_status=_on_status,
                        stop_event=stop_event,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning(
                        "IM gateway worker exited unexpectedly platform=%s",
                        gateway.platform,
                    )
                finally:
                    credentials.clear()

            self._tasks[gateway.gateway_id] = asyncio.create_task(_runner())

    async def stop_gateway(self, gateway_id: str) -> None:
        async with self._lock:
            await self._stop_gateway_locked(gateway_id)
            await self._set_status(gateway_id, "disconnected", None)

    async def revoke_tenant(self, tenant_id: str) -> None:
        async with self._lock:
            gateway_ids = list(self._tenant_gateways.pop(tenant_id, ()))
            for gateway_id in gateway_ids:
                await self._stop_gateway_locked(gateway_id)
            async with self._database.write_transaction() as conn:
                await IMSystemRepository(
                    conn, self._database.dialect
                ).mark_tenant_gateways_disconnected(tenant_id)
        await self._dispatcher.revoke_tenant(tenant_id)

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            gateway_ids = list(self._tasks)
            for gateway_id in gateway_ids:
                await self._stop_gateway_locked(gateway_id)
        await self._dispatcher.close()

    async def _stop_gateway_locked(self, gateway_id: str) -> None:
        stop_event = self._stop_events.pop(gateway_id, None)
        if stop_event is not None:
            stop_event.set()
        task = self._tasks.pop(gateway_id, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for tenant_id, gw_set in list(self._tenant_gateways.items()):
            gw_set.discard(gateway_id)
            if not gw_set:
                self._tenant_gateways.pop(tenant_id, None)

    async def _set_status(
        self,
        gateway_id: str,
        status: str,
        last_error_code: str | None,
    ) -> None:
        with suppress(Exception):
            async with self._database.write_transaction() as conn:
                await IMSystemRepository(conn, self._database.dialect).update_gateway_status(
                    gateway_id,
                    status=status,
                    last_error_code=last_error_code,
                )
