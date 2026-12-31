"""Persistence repository for scheduled triggers, deliveries, webhooks, and notification channels."""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import and_, delete, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.secrets.envelope import EncryptedSecretRecord
from multiclaw.storage.dialect import MySQLDialect, SQLiteDialect
from multiclaw.storage.repositories.auth import _ConnectionBoundRepository
from multiclaw.storage.schema import (
    notification_channels,
    scheduled_triggers,
    trigger_deliveries,
    webhook_triggers,
)
from multiclaw.tenancy.context import TenantContext


Dialect = SQLiteDialect | MySQLDialect


@dataclass(frozen=True, slots=True)
class ScheduledTriggerRecord:
    trigger_id: str
    tenant_id: str
    workspace_id: str
    session_id: str | None
    name: str
    schedule_type: str
    cron_expr: str | None
    timezone: str
    next_fire_at_ms: int | None
    prompt_template: str
    planning_mode: str
    enabled: bool
    last_run_id: str | None
    last_status: str | None
    version: int
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class TriggerDeliveryRecord:
    delivery_id: str
    tenant_id: str
    workspace_id: str
    trigger_id: str | None
    webhook_id: str | None
    scheduled_slot_ms: int | None
    idempotency_key: str
    session_id: str | None
    run_id: str | None
    status: str
    error_detail: str | None
    created_at: int


@dataclass(frozen=True, slots=True)
class WebhookTriggerRecord:
    webhook_id: str
    tenant_id: str
    workspace_id: str
    session_id: str | None
    name: str
    prompt_template: str
    planning_mode: str
    enabled: bool
    secret_id: str
    envelope: EncryptedSecretRecord
    last_triggered_at: int | None
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class NotificationChannelRecord:
    channel_id: str
    tenant_id: str
    workspace_id: str
    name: str
    channel_type: str
    events: tuple[str, ...]
    enabled: bool
    secret_id: str
    envelope: EncryptedSecretRecord
    url_preview: str
    created_at: int
    updated_at: int


def _trigger_from_row(row: object) -> ScheduledTriggerRecord:
    m = row
    return ScheduledTriggerRecord(
        trigger_id=str(m["trigger_id"]),
        tenant_id=str(m["tenant_id"]),
        workspace_id=str(m["workspace_id"]),
        session_id=None if m["session_id"] is None else str(m["session_id"]),
        name=str(m["name"]),
        schedule_type=str(m["schedule_type"]),
        cron_expr=None if m["cron_expr"] is None else str(m["cron_expr"]),
        timezone=str(m["timezone"]),
        next_fire_at_ms=None if m["next_fire_at_ms"] is None else int(m["next_fire_at_ms"]),
        prompt_template=str(m["prompt_template"]),
        planning_mode=str(m["planning_mode"]),
        enabled=bool(int(m["enabled"])),
        last_run_id=None if m["last_run_id"] is None else str(m["last_run_id"]),
        last_status=None if m["last_status"] is None else str(m["last_status"]),
        version=int(m["version"]),
        created_at=int(m["created_at"]),
        updated_at=int(m["updated_at"]),
    )


def _delivery_from_row(row: object) -> TriggerDeliveryRecord:
    m = row
    return TriggerDeliveryRecord(
        delivery_id=str(m["delivery_id"]),
        tenant_id=str(m["tenant_id"]),
        workspace_id=str(m["workspace_id"]),
        trigger_id=None if m["trigger_id"] is None else str(m["trigger_id"]),
        webhook_id=None if m["webhook_id"] is None else str(m["webhook_id"]),
        scheduled_slot_ms=None if m["scheduled_slot_ms"] is None else int(m["scheduled_slot_ms"]),
        idempotency_key=str(m["idempotency_key"]),
        session_id=None if m["session_id"] is None else str(m["session_id"]),
        run_id=None if m["run_id"] is None else str(m["run_id"]),
        status=str(m["status"]),
        error_detail=None if m["error_detail"] is None else str(m["error_detail"]),
        created_at=int(m["created_at"]),
    )


def _webhook_from_row(row: object) -> WebhookTriggerRecord:
    m = row
    return WebhookTriggerRecord(
        webhook_id=str(m["webhook_id"]),
        tenant_id=str(m["tenant_id"]),
        workspace_id=str(m["workspace_id"]),
        session_id=None if m["session_id"] is None else str(m["session_id"]),
        name=str(m["name"]),
        prompt_template=str(m["prompt_template"]),
        planning_mode=str(m["planning_mode"]),
        enabled=bool(int(m["enabled"])),
        secret_id=str(m["secret_id"]),
        envelope=EncryptedSecretRecord(
            key_provider_name=str(m["key_provider_name"]),
            format_version=int(m["format_version"]),
            algorithm=str(m["algorithm"]),
            key_version=int(m["key_version"]),
            nonce=bytes(m["nonce"]),
            ciphertext=bytes(m["ciphertext"]),
        ),
        last_triggered_at=None if m["last_triggered_at"] is None else int(m["last_triggered_at"]),
        created_at=int(m["created_at"]),
        updated_at=int(m["updated_at"]),
    )


def _channel_from_row(row: object) -> NotificationChannelRecord:
    m = row
    try:
        raw_events = json.loads(str(m["events_json"]))
        events = tuple(str(item) for item in raw_events if isinstance(item, str))
    except (ValueError, TypeError):
        events = ()
    return NotificationChannelRecord(
        channel_id=str(m["channel_id"]),
        tenant_id=str(m["tenant_id"]),
        workspace_id=str(m["workspace_id"]),
        name=str(m["name"]),
        channel_type=str(m["channel_type"]),
        events=events,
        enabled=bool(int(m["enabled"])),
        secret_id=str(m["secret_id"]),
        envelope=EncryptedSecretRecord(
            key_provider_name=str(m["key_provider_name"]),
            format_version=int(m["format_version"]),
            algorithm=str(m["algorithm"]),
            key_version=int(m["key_version"]),
            nonce=bytes(m["nonce"]),
            ciphertext=bytes(m["ciphertext"]),
        ),
        url_preview=str(m["url_preview"]),
        created_at=int(m["created_at"]),
        updated_at=int(m["updated_at"]),
    )


class AutomationsRepository(_ConnectionBoundRepository):
    def __init__(self, conn: AsyncConnection, context: TenantContext, dialect: Dialect) -> None:
        super().__init__(conn, dialect)
        self._context = context

    def _scope_where(self, table):
        return and_(
            table.c.tenant_id == self._context.tenant_id,
            table.c.workspace_id == self._context.workspace_id,
        )

    # ── Scheduled Triggers ───────────────────────────────────────────

    async def create_trigger(
        self,
        *,
        name: str,
        schedule_type: str,
        cron_expr: str | None,
        timezone: str,
        next_fire_at_ms: int | None,
        prompt_template: str,
        planning_mode: str = "auto",
        session_id: str | None = None,
        enabled: bool = True,
        trigger_id: str | None = None,
    ) -> ScheduledTriggerRecord:
        tid = trigger_id or str(uuid4())
        now_ms = self._dialect.db_now_ms()
        await self._conn.execute(
            insert(scheduled_triggers).values(
                trigger_id=tid,
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
                session_id=session_id,
                name=name,
                schedule_type=schedule_type,
                cron_expr=cron_expr,
                timezone=timezone,
                next_fire_at_ms=next_fire_at_ms,
                prompt_template=prompt_template,
                planning_mode=planning_mode,
                enabled=1 if enabled else 0,
                last_run_id=None,
                last_status=None,
                version=1,
                created_at=now_ms,
                updated_at=now_ms,
            )
        )
        saved = await self.get_trigger(tid)
        assert saved is not None
        return saved

    async def get_trigger(self, trigger_id: str) -> ScheduledTriggerRecord | None:
        row = (
            await self._conn.execute(
                select(scheduled_triggers).where(
                    self._scope_where(scheduled_triggers),
                    scheduled_triggers.c.trigger_id == trigger_id,
                )
            )
        ).mappings().first()
        return None if row is None else _trigger_from_row(row)

    async def list_triggers(self) -> list[ScheduledTriggerRecord]:
        rows = (
            await self._conn.execute(
                select(scheduled_triggers)
                .where(self._scope_where(scheduled_triggers))
                .order_by(scheduled_triggers.c.created_at.desc())
            )
        ).mappings().all()
        return [_trigger_from_row(row) for row in rows]

    async def update_trigger(
        self,
        trigger_id: str,
        *,
        name: str | None = None,
        cron_expr: str | None = None,
        timezone: str | None = None,
        next_fire_at_ms: int | None = None,
        update_next_fire: bool = False,
        prompt_template: str | None = None,
        planning_mode: str | None = None,
        enabled: bool | None = None,
    ) -> ScheduledTriggerRecord | None:
        existing = await self.get_trigger(trigger_id)
        if existing is None:
            return None
        values: dict[str, object] = {
            "version": existing.version + 1,
            "updated_at": self._dialect.db_now_ms(),
        }
        if name is not None:
            values["name"] = name
        if cron_expr is not None:
            values["cron_expr"] = cron_expr
        if timezone is not None:
            values["timezone"] = timezone
        if update_next_fire:
            values["next_fire_at_ms"] = next_fire_at_ms
        if prompt_template is not None:
            values["prompt_template"] = prompt_template
        if planning_mode is not None:
            values["planning_mode"] = planning_mode
        if enabled is not None:
            values["enabled"] = 1 if enabled else 0
        await self._conn.execute(
            update(scheduled_triggers)
            .where(
                self._scope_where(scheduled_triggers),
                scheduled_triggers.c.trigger_id == trigger_id,
                scheduled_triggers.c.version == existing.version,
            )
            .values(**values)
        )
        return await self.get_trigger(trigger_id)

    async def claim_due_trigger(
        self,
        trigger_id: str,
        *,
        expected_version: int,
        next_fire_at_ms: int | None,
        enabled: bool,
    ) -> bool:
        result = await self._conn.execute(
            update(scheduled_triggers)
            .where(
                self._scope_where(scheduled_triggers),
                scheduled_triggers.c.trigger_id == trigger_id,
                scheduled_triggers.c.version == expected_version,
                scheduled_triggers.c.enabled == 1,
            )
            .values(
                next_fire_at_ms=next_fire_at_ms,
                enabled=1 if enabled else 0,
                version=expected_version + 1,
                updated_at=self._dialect.db_now_ms(),
            )
        )
        return int(result.rowcount or 0) == 1

    async def mark_trigger_run(
        self,
        trigger_id: str,
        *,
        last_run_id: str | None,
        last_status: str,
    ) -> None:
        await self._conn.execute(
            update(scheduled_triggers)
            .where(
                self._scope_where(scheduled_triggers),
                scheduled_triggers.c.trigger_id == trigger_id,
            )
            .values(
                last_run_id=last_run_id,
                last_status=last_status,
                updated_at=self._dialect.db_now_ms(),
            )
        )

    async def delete_trigger(self, trigger_id: str) -> bool:
        await self._conn.execute(
            delete(trigger_deliveries).where(
                self._scope_where(trigger_deliveries),
                trigger_deliveries.c.trigger_id == trigger_id,
            )
        )
        result = await self._conn.execute(
            delete(scheduled_triggers).where(
                self._scope_where(scheduled_triggers),
                scheduled_triggers.c.trigger_id == trigger_id,
            )
        )
        return int(result.rowcount or 0) > 0

    # ── Trigger Deliveries ───────────────────────────────────────────

    async def record_delivery(
        self,
        *,
        trigger_id: str | None,
        webhook_id: str | None,
        scheduled_slot_ms: int | None,
        idempotency_key: str,
        session_id: str | None,
        run_id: str | None,
        status: str,
        error_detail: str | None = None,
    ) -> TriggerDeliveryRecord | None:
        did = str(uuid4())
        try:
            await self._conn.execute(
                insert(trigger_deliveries).values(
                    delivery_id=did,
                    tenant_id=self._context.tenant_id,
                    workspace_id=self._context.workspace_id,
                    trigger_id=trigger_id,
                    webhook_id=webhook_id,
                    scheduled_slot_ms=scheduled_slot_ms,
                    idempotency_key=idempotency_key,
                    session_id=session_id,
                    run_id=run_id,
                    status=status,
                    error_detail=error_detail,
                    created_at=self._dialect.db_now_ms(),
                )
            )
        except IntegrityError:
            return None
        row = (
            await self._conn.execute(
                select(trigger_deliveries).where(
                    self._scope_where(trigger_deliveries),
                    trigger_deliveries.c.delivery_id == did,
                )
            )
        ).mappings().first()
        return None if row is None else _delivery_from_row(row)

    async def update_delivery(
        self,
        delivery_id: str,
        *,
        session_id: str | None = None,
        run_id: str | None = None,
        status: str,
        error_detail: str | None = None,
    ) -> None:
        values: dict[str, object] = {"status": status}
        if session_id is not None:
            values["session_id"] = session_id
        if run_id is not None:
            values["run_id"] = run_id
        if error_detail is not None:
            values["error_detail"] = error_detail
        await self._conn.execute(
            update(trigger_deliveries)
            .where(
                self._scope_where(trigger_deliveries),
                trigger_deliveries.c.delivery_id == delivery_id,
            )
            .values(**values)
        )

    async def list_deliveries(
        self,
        *,
        trigger_id: str | None = None,
        webhook_id: str | None = None,
        limit: int = 50,
    ) -> list[TriggerDeliveryRecord]:
        stmt = select(trigger_deliveries).where(self._scope_where(trigger_deliveries))
        if trigger_id is not None:
            stmt = stmt.where(trigger_deliveries.c.trigger_id == trigger_id)
        if webhook_id is not None:
            stmt = stmt.where(trigger_deliveries.c.webhook_id == webhook_id)
        rows = (
            await self._conn.execute(
                stmt.order_by(trigger_deliveries.c.created_at.desc()).limit(max(1, min(limit, 200)))
            )
        ).mappings().all()
        return [_delivery_from_row(row) for row in rows]

    # ── Webhook Triggers ─────────────────────────────────────────────

    async def create_webhook(
        self,
        *,
        webhook_id: str,
        name: str,
        prompt_template: str,
        planning_mode: str,
        session_id: str | None,
        secret_id: str,
        envelope: EncryptedSecretRecord,
        enabled: bool = True,
    ) -> WebhookTriggerRecord:
        now_ms = self._dialect.db_now_ms()
        await self._conn.execute(
            insert(webhook_triggers).values(
                webhook_id=webhook_id,
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
                session_id=session_id,
                name=name,
                prompt_template=prompt_template,
                planning_mode=planning_mode,
                enabled=1 if enabled else 0,
                secret_id=secret_id,
                key_provider_name=envelope.key_provider_name,
                format_version=envelope.format_version,
                algorithm=envelope.algorithm,
                key_version=envelope.key_version,
                nonce=envelope.nonce,
                ciphertext=envelope.ciphertext,
                last_triggered_at=None,
                created_at=now_ms,
                updated_at=now_ms,
            )
        )
        saved = await self.get_webhook(webhook_id)
        assert saved is not None
        return saved

    async def get_webhook(self, webhook_id: str) -> WebhookTriggerRecord | None:
        row = (
            await self._conn.execute(
                select(webhook_triggers).where(
                    self._scope_where(webhook_triggers),
                    webhook_triggers.c.webhook_id == webhook_id,
                )
            )
        ).mappings().first()
        return None if row is None else _webhook_from_row(row)

    async def list_webhooks(self) -> list[WebhookTriggerRecord]:
        rows = (
            await self._conn.execute(
                select(webhook_triggers)
                .where(self._scope_where(webhook_triggers))
                .order_by(webhook_triggers.c.created_at.desc())
            )
        ).mappings().all()
        return [_webhook_from_row(row) for row in rows]

    async def rotate_webhook_secret(
        self,
        webhook_id: str,
        *,
        secret_id: str,
        envelope: EncryptedSecretRecord,
    ) -> WebhookTriggerRecord | None:
        result = await self._conn.execute(
            update(webhook_triggers)
            .where(
                self._scope_where(webhook_triggers),
                webhook_triggers.c.webhook_id == webhook_id,
            )
            .values(
                secret_id=secret_id,
                key_provider_name=envelope.key_provider_name,
                format_version=envelope.format_version,
                algorithm=envelope.algorithm,
                key_version=envelope.key_version,
                nonce=envelope.nonce,
                ciphertext=envelope.ciphertext,
                updated_at=self._dialect.db_now_ms(),
            )
        )
        if int(result.rowcount or 0) != 1:
            return None
        return await self.get_webhook(webhook_id)

    async def update_webhook(
        self,
        webhook_id: str,
        *,
        name: str | None = None,
        prompt_template: str | None = None,
        planning_mode: str | None = None,
        enabled: bool | None = None,
    ) -> WebhookTriggerRecord | None:
        values: dict[str, object] = {"updated_at": self._dialect.db_now_ms()}
        if name is not None:
            values["name"] = name
        if prompt_template is not None:
            values["prompt_template"] = prompt_template
        if planning_mode is not None:
            values["planning_mode"] = planning_mode
        if enabled is not None:
            values["enabled"] = 1 if enabled else 0
        result = await self._conn.execute(
            update(webhook_triggers)
            .where(
                self._scope_where(webhook_triggers),
                webhook_triggers.c.webhook_id == webhook_id,
            )
            .values(**values)
        )
        if int(result.rowcount or 0) != 1:
            return None
        return await self.get_webhook(webhook_id)

    async def mark_webhook_triggered(self, webhook_id: str) -> None:
        now_ms = self._dialect.db_now_ms()
        await self._conn.execute(
            update(webhook_triggers)
            .where(
                self._scope_where(webhook_triggers),
                webhook_triggers.c.webhook_id == webhook_id,
            )
            .values(last_triggered_at=now_ms, updated_at=now_ms)
        )

    async def delete_webhook(self, webhook_id: str) -> bool:
        await self._conn.execute(
            delete(trigger_deliveries).where(
                self._scope_where(trigger_deliveries),
                trigger_deliveries.c.webhook_id == webhook_id,
            )
        )
        result = await self._conn.execute(
            delete(webhook_triggers).where(
                self._scope_where(webhook_triggers),
                webhook_triggers.c.webhook_id == webhook_id,
            )
        )
        return int(result.rowcount or 0) > 0

    # ── Notification Channels ────────────────────────────────────────

    async def create_channel(
        self,
        *,
        channel_id: str,
        name: str,
        channel_type: str,
        events: tuple[str, ...],
        secret_id: str,
        envelope: EncryptedSecretRecord,
        url_preview: str,
        enabled: bool = True,
    ) -> NotificationChannelRecord:
        now_ms = self._dialect.db_now_ms()
        await self._conn.execute(
            insert(notification_channels).values(
                channel_id=channel_id,
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
                name=name,
                channel_type=channel_type,
                events_json=json.dumps(list(events)),
                enabled=1 if enabled else 0,
                secret_id=secret_id,
                key_provider_name=envelope.key_provider_name,
                format_version=envelope.format_version,
                algorithm=envelope.algorithm,
                key_version=envelope.key_version,
                nonce=envelope.nonce,
                ciphertext=envelope.ciphertext,
                url_preview=url_preview,
                created_at=now_ms,
                updated_at=now_ms,
            )
        )
        saved = await self.get_channel(channel_id)
        assert saved is not None
        return saved

    async def get_channel(self, channel_id: str) -> NotificationChannelRecord | None:
        row = (
            await self._conn.execute(
                select(notification_channels).where(
                    self._scope_where(notification_channels),
                    notification_channels.c.channel_id == channel_id,
                )
            )
        ).mappings().first()
        return None if row is None else _channel_from_row(row)

    async def list_channels(self) -> list[NotificationChannelRecord]:
        rows = (
            await self._conn.execute(
                select(notification_channels)
                .where(self._scope_where(notification_channels))
                .order_by(notification_channels.c.created_at.desc())
            )
        ).mappings().all()
        return [_channel_from_row(row) for row in rows]

    async def delete_channel(self, channel_id: str) -> bool:
        result = await self._conn.execute(
            delete(notification_channels).where(
                self._scope_where(notification_channels),
                notification_channels.c.channel_id == channel_id,
            )
        )
        return int(result.rowcount or 0) > 0


async def list_due_scheduled_triggers(
    conn: AsyncConnection,
    dialect: Dialect,
    *,
    limit: int = 20,
) -> list[ScheduledTriggerRecord]:
    rows = (
        await conn.execute(
            select(scheduled_triggers)
            .where(
                scheduled_triggers.c.enabled == 1,
                scheduled_triggers.c.next_fire_at_ms.is_not(None),
                scheduled_triggers.c.next_fire_at_ms <= dialect.db_now_ms(),
            )
            .order_by(scheduled_triggers.c.next_fire_at_ms.asc())
            .limit(max(1, min(limit, 100)))
        )
    ).mappings().all()
    return [_trigger_from_row(row) for row in rows]


async def lookup_webhook_by_id(
    conn: AsyncConnection,
    webhook_id: str,
) -> WebhookTriggerRecord | None:
    row = (
        await conn.execute(
            select(webhook_triggers).where(webhook_triggers.c.webhook_id == webhook_id)
        )
    ).mappings().first()
    return None if row is None else _webhook_from_row(row)
