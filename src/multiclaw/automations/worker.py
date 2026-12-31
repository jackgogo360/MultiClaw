"""Single-process background polling worker for scheduled cron and one-off triggers."""

from __future__ import annotations

import asyncio
import logging

from multiclaw.automations.channels import NotificationDispatcher
from multiclaw.automations.cron import CronExpressionError, next_cron_fire_ms
from multiclaw.automations.runner import execute_automated_prompt
from multiclaw.config.settings import Settings
from multiclaw.storage.engine import Database
from multiclaw.storage.repositories.automations import (
    ScheduledTriggerRecord,
    list_due_scheduled_triggers,
)
from multiclaw.storage.uow import TenantUnitOfWork
from multiclaw.tenancy.context import TenantContext

logger = logging.getLogger(__name__)


class TriggerSchedulerWorker:
    def __init__(
        self,
        *,
        database: Database,
        settings: Settings,
        runtime_pool,
        notifier: NotificationDispatcher | None = None,
    ) -> None:
        self._database = database
        self._settings = settings
        self._runtime_pool = runtime_pool
        self._notifier = notifier

    async def run_once(self, *, batch_size: int = 20) -> int:
        async with self._database.connect() as conn:
            due = await list_due_scheduled_triggers(
                conn,
                self._database.dialect,
                limit=batch_size,
            )

        processed = 0
        for trigger in due:
            if await self._process_trigger(trigger):
                processed += 1
        return processed

    async def _process_trigger(self, trigger: ScheduledTriggerRecord) -> bool:
        if trigger.next_fire_at_ms is None:
            return False
        slot_ms = trigger.next_fire_at_ms
        context = TenantContext(trigger.tenant_id, trigger.workspace_id)
        if trigger.schedule_type == "one_off":
            next_fire_at_ms = None
            next_enabled = False
        else:
            if not trigger.cron_expr:
                return False
            try:
                next_fire_at_ms = next_cron_fire_ms(
                    trigger.cron_expr,
                    trigger.timezone,
                    after_ms=slot_ms,
                )
            except CronExpressionError:
                next_fire_at_ms = None
                next_enabled = False
            else:
                next_enabled = True

        delivery_id: str | None = None
        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as uow:
            claimed = await uow.automations.claim_due_trigger(
                trigger.trigger_id,
                expected_version=trigger.version,
                next_fire_at_ms=next_fire_at_ms,
                enabled=next_enabled,
            )
            if not claimed:
                return False
            delivery = await uow.automations.record_delivery(
                trigger_id=trigger.trigger_id,
                webhook_id=None,
                scheduled_slot_ms=slot_ms,
                idempotency_key=f"sched:{trigger.trigger_id}:{slot_ms}",
                session_id=trigger.session_id,
                run_id=None,
                status="running",
            )
            if delivery is None:
                return False
            delivery_id = delivery.delivery_id

        outcome = await execute_automated_prompt(
            database=self._database,
            settings=self._settings,
            runtime_pool=self._runtime_pool,
            context=context,
            prompt=trigger.prompt_template,
            title=f"Trigger: {trigger.name}",
            planning_mode_override=trigger.planning_mode,
            preferred_session_id=trigger.session_id,
            notifier=self._notifier,
        )

        async with TenantUnitOfWork(
            self._database,
            context,
            planning_settings=self._settings.planning,
            workflow_settings=self._settings.workflow,
        ) as uow:
            await uow.automations.update_delivery(
                delivery_id,
                session_id=outcome.session_id,
                run_id=outcome.run_id,
                status=outcome.status,
                error_detail=outcome.error_detail,
            )
            await uow.automations.mark_trigger_run(
                trigger.trigger_id,
                last_run_id=outcome.run_id,
                last_status=outcome.status,
            )
        return True

    async def run_until_stopped(
        self,
        *,
        stop_event: asyncio.Event,
        interval_seconds: float = 5.0,
        batch_size: int = 20,
    ) -> None:
        while not stop_event.is_set():
            try:
                await self.run_once(batch_size=batch_size)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("trigger scheduler iteration failed")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
            except asyncio.TimeoutError:
                continue
