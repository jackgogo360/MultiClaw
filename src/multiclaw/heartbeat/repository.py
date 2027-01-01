"""Persistence repository for Proactive Heartbeat configs, watches, alerts, and daily budgets."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any, Mapping
from uuid import uuid4

from sqlalchemy import and_, delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from multiclaw.heartbeat.models import (
    HEARTBEAT_ALERT_CATEGORIES,
    HEARTBEAT_ALERT_STATUSES,
    HEARTBEAT_WATCH_TYPES,
    HeartbeatAlertRecord,
    HeartbeatConfigRecord,
    HeartbeatUsageDailyRecord,
    HeartbeatWatchRecord,
)
from multiclaw.storage.dialect import MySQLDialect, SQLiteDialect
from multiclaw.storage.repositories.auth import _ConnectionBoundRepository
from multiclaw.storage.schema import (
    heartbeat_alerts,
    heartbeat_configs,
    heartbeat_usage_daily,
    heartbeat_watches,
)
from multiclaw.tenancy.context import TenantContext

Dialect = SQLiteDialect | MySQLDialect


def utc_day_key(now_ms: int | None = None) -> str:
    ts_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC).date().isoformat()


def _parse_json_dict(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        loaded = json.loads(str(raw))
    except (ValueError, TypeError):
        return {}
    return dict(loaded) if isinstance(loaded, dict) else {}


def _dump_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _config_from_row(row: Mapping[str, Any]) -> HeartbeatConfigRecord:
    return HeartbeatConfigRecord(
        tenant_id=str(row["tenant_id"]),
        workspace_id=str(row["workspace_id"]),
        enabled=bool(int(row["enabled"])),
        interval_minutes=int(row["interval_minutes"]),
        morning_brief_enabled=bool(int(row["morning_brief_enabled"])),
        morning_brief_cron=str(row["morning_brief_cron"]),
        timezone=str(row["timezone"]),
        quiet_hours_start=None if row["quiet_hours_start"] is None else str(row["quiet_hours_start"]),
        quiet_hours_end=None if row["quiet_hours_end"] is None else str(row["quiet_hours_end"]),
        max_notifications_per_day=int(row["max_notifications_per_day"]),
        daily_token_budget=int(row["daily_token_budget"]),
        next_check_at_ms=None if row["next_check_at_ms"] is None else int(row["next_check_at_ms"]),
        last_checked_at_ms=None if row["last_checked_at_ms"] is None else int(row["last_checked_at_ms"]),
        last_morning_brief_day=(
            None if row["last_morning_brief_day"] is None else str(row["last_morning_brief_day"])
        ),
        last_snapshot=_parse_json_dict(row["last_snapshot_json"]),
        version=int(row["version"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
    )


def _watch_from_row(row: Mapping[str, Any]) -> HeartbeatWatchRecord:
    return HeartbeatWatchRecord(
        watch_id=str(row["watch_id"]),
        tenant_id=str(row["tenant_id"]),
        workspace_id=str(row["workspace_id"]),
        name=str(row["name"]),
        watch_type=str(row["watch_type"]),
        target=str(row["target"]),
        criteria=str(row["criteria"]),
        interval_minutes=int(row["interval_minutes"]),
        next_check_at_ms=None if row["next_check_at_ms"] is None else int(row["next_check_at_ms"]),
        last_checked_at_ms=None if row["last_checked_at_ms"] is None else int(row["last_checked_at_ms"]),
        last_content_hash=None if row["last_content_hash"] is None else str(row["last_content_hash"]),
        last_snapshot_excerpt=(
            None if row["last_snapshot_excerpt"] is None else str(row["last_snapshot_excerpt"])
        ),
        enabled=bool(int(row["enabled"])),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
    )


def _alert_from_row(row: Mapping[str, Any]) -> HeartbeatAlertRecord:
    return HeartbeatAlertRecord(
        alert_id=str(row["alert_id"]),
        tenant_id=str(row["tenant_id"]),
        workspace_id=str(row["workspace_id"]),
        category=str(row["category"]),
        dedupe_key=str(row["dedupe_key"]),
        title=str(row["title"]),
        summary=str(row["summary"]),
        evidence=_parse_json_dict(row["evidence_json"]),
        suggested_prompt=str(row["suggested_prompt"]),
        session_id=None if row["session_id"] is None else str(row["session_id"]),
        status=str(row["status"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
    )


def _usage_from_row(row: Mapping[str, Any]) -> HeartbeatUsageDailyRecord:
    return HeartbeatUsageDailyRecord(
        tenant_id=str(row["tenant_id"]),
        workspace_id=str(row["workspace_id"]),
        day_utc=str(row["day_utc"]),
        tokens_used=int(row["tokens_used"]),
        notifications_sent=int(row["notifications_sent"]),
        updated_at=int(row["updated_at"]),
    )


class HeartbeatRepository(_ConnectionBoundRepository):
    def __init__(self, conn: AsyncConnection, context: TenantContext, dialect: Dialect) -> None:
        super().__init__(conn, dialect)
        self._context = context

    def _scope_where(self, table):
        return and_(
            table.c.tenant_id == self._context.tenant_id,
            table.c.workspace_id == self._context.workspace_id,
        )

    # ── Configs ──────────────────────────────────────────────────────────

    async def get_config(self) -> HeartbeatConfigRecord | None:
        row = (
            await self._conn.execute(
                select(heartbeat_configs).where(self._scope_where(heartbeat_configs))
            )
        ).mappings().first()
        return None if row is None else _config_from_row(row)

    async def get_or_create_config(
        self,
        *,
        default_interval_minutes: int = 60,
        default_max_notifications_per_day: int = 5,
        default_daily_token_budget: int = 30000,
    ) -> HeartbeatConfigRecord:
        existing = await self.get_config()
        if existing is not None:
            return existing
        now_ms = self._dialect.db_now_ms()
        values = {
            "tenant_id": self._context.tenant_id,
            "workspace_id": self._context.workspace_id,
            "enabled": 0,
            "interval_minutes": max(5, int(default_interval_minutes)),
            "morning_brief_enabled": 0,
            "morning_brief_cron": "0 8 * * *",
            "timezone": "UTC",
            "quiet_hours_start": None,
            "quiet_hours_end": None,
            "max_notifications_per_day": max(1, int(default_max_notifications_per_day)),
            "daily_token_budget": max(1000, int(default_daily_token_budget)),
            "next_check_at_ms": None,
            "last_checked_at_ms": None,
            "last_morning_brief_day": None,
            "last_snapshot_json": "{}",
            "version": 1,
            "created_at": now_ms,
            "updated_at": now_ms,
        }
        savepoint = await self._conn.begin_nested()
        try:
            await self._conn.execute(insert(heartbeat_configs).values(**values))
            await savepoint.commit()
        except IntegrityError:
            await savepoint.rollback()
        saved = await self.get_config()
        assert saved is not None
        return saved

    async def upsert_config(
        self,
        *,
        enabled: bool | None = None,
        interval_minutes: int | None = None,
        morning_brief_enabled: bool | None = None,
        morning_brief_cron: str | None = None,
        timezone: str | None = None,
        quiet_hours_start: str | None = None,
        quiet_hours_end: str | None = None,
        clear_quiet_hours: bool = False,
        max_notifications_per_day: int | None = None,
        daily_token_budget: int | None = None,
        next_check_at_ms: int | None = None,
        update_next_check: bool = False,
        default_interval_minutes: int = 60,
        default_max_notifications_per_day: int = 5,
        default_daily_token_budget: int = 30000,
    ) -> HeartbeatConfigRecord:
        current = await self.get_or_create_config(
            default_interval_minutes=default_interval_minutes,
            default_max_notifications_per_day=default_max_notifications_per_day,
            default_daily_token_budget=default_daily_token_budget,
        )
        now_ms = self._dialect.db_now_ms()
        next_enabled = current.enabled if enabled is None else bool(enabled)
        next_interval = (
            current.interval_minutes
            if interval_minutes is None
            else max(5, int(interval_minutes))
        )
        computed_next_check = current.next_check_at_ms
        if update_next_check:
            computed_next_check = next_check_at_ms
        elif enabled is True and current.next_check_at_ms is None:
            computed_next_check = int(time.time() * 1000) + next_interval * 60_000
        elif enabled is False:
            computed_next_check = None

        values: dict[str, object] = {
            "enabled": 1 if next_enabled else 0,
            "interval_minutes": next_interval,
            "next_check_at_ms": computed_next_check,
            "version": current.version + 1,
            "updated_at": now_ms,
        }
        if morning_brief_enabled is not None:
            values["morning_brief_enabled"] = 1 if morning_brief_enabled else 0
        if morning_brief_cron is not None:
            values["morning_brief_cron"] = morning_brief_cron
        if timezone is not None:
            values["timezone"] = timezone
        if clear_quiet_hours:
            values["quiet_hours_start"] = None
            values["quiet_hours_end"] = None
        else:
            if quiet_hours_start is not None:
                values["quiet_hours_start"] = quiet_hours_start
            if quiet_hours_end is not None:
                values["quiet_hours_end"] = quiet_hours_end
        if max_notifications_per_day is not None:
            values["max_notifications_per_day"] = max(1, int(max_notifications_per_day))
        if daily_token_budget is not None:
            values["daily_token_budget"] = max(1000, int(daily_token_budget))

        await self._conn.execute(
            update(heartbeat_configs)
            .where(self._scope_where(heartbeat_configs))
            .values(**values)
        )
        updated = await self.get_config()
        assert updated is not None
        return updated

    async def claim_due_config(
        self,
        *,
        expected_version: int,
        next_check_at_ms: int,
    ) -> bool:
        result = await self._conn.execute(
            update(heartbeat_configs)
            .where(
                self._scope_where(heartbeat_configs),
                heartbeat_configs.c.version == expected_version,
                heartbeat_configs.c.enabled == 1,
            )
            .values(
                next_check_at_ms=next_check_at_ms,
                version=expected_version + 1,
                updated_at=self._dialect.db_now_ms(),
            )
        )
        return int(result.rowcount or 0) == 1

    async def record_check_state(
        self,
        *,
        checked_at_ms: int,
        next_check_at_ms: int | None = None,
        snapshot: Mapping[str, Any] | None = None,
        morning_brief_day: str | None = None,
    ) -> None:
        values: dict[str, object] = {
            "last_checked_at_ms": int(checked_at_ms),
            "updated_at": self._dialect.db_now_ms(),
        }
        if next_check_at_ms is not None:
            values["next_check_at_ms"] = int(next_check_at_ms)
        if snapshot is not None:
            values["last_snapshot_json"] = _dump_json(snapshot)
        if morning_brief_day is not None:
            values["last_morning_brief_day"] = morning_brief_day
        await self._conn.execute(
            update(heartbeat_configs)
            .where(self._scope_where(heartbeat_configs))
            .values(**values)
        )

    # ── Watches ──────────────────────────────────────────────────────────

    async def count_watches(self) -> int:
        val = await self._conn.scalar(
            select(func.count())
            .select_from(heartbeat_watches)
            .where(self._scope_where(heartbeat_watches))
        )
        return int(val or 0)

    async def list_watches(self) -> list[HeartbeatWatchRecord]:
        rows = (
            await self._conn.execute(
                select(heartbeat_watches)
                .where(self._scope_where(heartbeat_watches))
                .order_by(heartbeat_watches.c.created_at.desc())
            )
        ).mappings().all()
        return [_watch_from_row(row) for row in rows]

    async def list_due_watches(self, *, now_ms: int, force_all: bool = False) -> list[HeartbeatWatchRecord]:
        filters = [
            self._scope_where(heartbeat_watches),
            heartbeat_watches.c.enabled == 1,
        ]
        if not force_all:
            filters.append(
                (heartbeat_watches.c.next_check_at_ms.is_(None))
                | (heartbeat_watches.c.next_check_at_ms <= now_ms)
            )
        rows = (
            await self._conn.execute(
                select(heartbeat_watches)
                .where(*filters)
                .order_by(heartbeat_watches.c.created_at.asc())
            )
        ).mappings().all()
        return [_watch_from_row(row) for row in rows]

    async def get_watch(self, watch_id: str) -> HeartbeatWatchRecord | None:
        row = (
            await self._conn.execute(
                select(heartbeat_watches).where(
                    self._scope_where(heartbeat_watches),
                    heartbeat_watches.c.watch_id == watch_id,
                )
            )
        ).mappings().first()
        return None if row is None else _watch_from_row(row)

    async def create_watch(
        self,
        *,
        name: str,
        watch_type: str,
        target: str,
        criteria: str = "",
        interval_minutes: int = 60,
        next_check_at_ms: int | None = None,
        enabled: bool = True,
        watch_id: str | None = None,
    ) -> HeartbeatWatchRecord:
        if watch_type not in HEARTBEAT_WATCH_TYPES:
            raise ValueError(f"unsupported watch_type: {watch_type!r}")
        wid = watch_id or str(uuid4())
        now_ms = self._dialect.db_now_ms()
        await self._conn.execute(
            insert(heartbeat_watches).values(
                watch_id=wid,
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
                name=name.strip()[:128],
                watch_type=watch_type,
                target=target.strip()[:1024],
                criteria=criteria.strip()[:512],
                interval_minutes=max(5, int(interval_minutes)),
                next_check_at_ms=next_check_at_ms,
                last_checked_at_ms=None,
                last_content_hash=None,
                last_snapshot_excerpt=None,
                enabled=1 if enabled else 0,
                created_at=now_ms,
                updated_at=now_ms,
            )
        )
        saved = await self.get_watch(wid)
        assert saved is not None
        return saved

    async def update_watch(
        self,
        watch_id: str,
        *,
        name: str | None = None,
        criteria: str | None = None,
        interval_minutes: int | None = None,
        enabled: bool | None = None,
        next_check_at_ms: int | None = None,
        update_next_check: bool = False,
        last_checked_at_ms: int | None = None,
        last_content_hash: str | None = None,
        last_snapshot_excerpt: str | None = None,
    ) -> HeartbeatWatchRecord | None:
        existing = await self.get_watch(watch_id)
        if existing is None:
            return None
        values: dict[str, object] = {"updated_at": self._dialect.db_now_ms()}
        if name is not None:
            values["name"] = name.strip()[:128]
        if criteria is not None:
            values["criteria"] = criteria.strip()[:512]
        if interval_minutes is not None:
            values["interval_minutes"] = max(5, int(interval_minutes))
        if enabled is not None:
            values["enabled"] = 1 if enabled else 0
        if update_next_check:
            values["next_check_at_ms"] = next_check_at_ms
        if last_checked_at_ms is not None:
            values["last_checked_at_ms"] = int(last_checked_at_ms)
        if last_content_hash is not None:
            values["last_content_hash"] = last_content_hash[:64]
        if last_snapshot_excerpt is not None:
            values["last_snapshot_excerpt"] = last_snapshot_excerpt
        await self._conn.execute(
            update(heartbeat_watches)
            .where(
                self._scope_where(heartbeat_watches),
                heartbeat_watches.c.watch_id == watch_id,
            )
            .values(**values)
        )
        return await self.get_watch(watch_id)

    async def delete_watch(self, watch_id: str) -> bool:
        result = await self._conn.execute(
            delete(heartbeat_watches).where(
                self._scope_where(heartbeat_watches),
                heartbeat_watches.c.watch_id == watch_id,
            )
        )
        return int(result.rowcount or 0) == 1

    # ── Alerts ───────────────────────────────────────────────────────────

    async def create_alert(
        self,
        *,
        category: str,
        dedupe_key: str,
        title: str,
        summary: str,
        evidence: Mapping[str, Any] | None = None,
        suggested_prompt: str = "",
        session_id: str | None = None,
        alert_id: str | None = None,
        created_at_ms: int | None = None,
    ) -> HeartbeatAlertRecord:
        if category not in HEARTBEAT_ALERT_CATEGORIES:
            raise ValueError(f"unsupported alert category: {category!r}")
        aid = alert_id or str(uuid4())
        now_ms = int(created_at_ms) if created_at_ms is not None else self._dialect.db_now_ms()
        await self._conn.execute(
            insert(heartbeat_alerts).values(
                alert_id=aid,
                tenant_id=self._context.tenant_id,
                workspace_id=self._context.workspace_id,
                category=category,
                dedupe_key=dedupe_key[:191],
                title=title.strip()[:255] or "Proactive Update",
                summary=summary.strip(),
                evidence_json=_dump_json(evidence or {}),
                suggested_prompt=suggested_prompt.strip(),
                session_id=session_id,
                status="unread",
                created_at=now_ms,
                updated_at=now_ms,
            )
        )
        saved = await self.get_alert(aid)
        assert saved is not None
        return saved

    async def get_alert(self, alert_id: str) -> HeartbeatAlertRecord | None:
        row = (
            await self._conn.execute(
                select(heartbeat_alerts).where(
                    self._scope_where(heartbeat_alerts),
                    heartbeat_alerts.c.alert_id == alert_id,
                )
            )
        ).mappings().first()
        return None if row is None else _alert_from_row(row)

    async def list_alerts(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[HeartbeatAlertRecord]:
        filters = [self._scope_where(heartbeat_alerts)]
        if status is not None:
            if status not in HEARTBEAT_ALERT_STATUSES:
                raise ValueError(f"invalid status filter: {status!r}")
            filters.append(heartbeat_alerts.c.status == status)
        rows = (
            await self._conn.execute(
                select(heartbeat_alerts)
                .where(*filters)
                .order_by(heartbeat_alerts.c.created_at.desc())
                .limit(max(1, min(limit, 200)))
            )
        ).mappings().all()
        return [_alert_from_row(row) for row in rows]

    async def count_unread_alerts(self) -> int:
        val = await self._conn.scalar(
            select(func.count())
            .select_from(heartbeat_alerts)
            .where(
                self._scope_where(heartbeat_alerts),
                heartbeat_alerts.c.status == "unread",
            )
        )
        return int(val or 0)

    async def has_recent_dedupe(self, dedupe_key: str, *, since_ms: int) -> bool:
        row = (
            await self._conn.execute(
                select(heartbeat_alerts.c.alert_id)
                .where(
                    self._scope_where(heartbeat_alerts),
                    heartbeat_alerts.c.dedupe_key == dedupe_key[:191],
                    heartbeat_alerts.c.created_at >= int(since_ms),
                )
                .limit(1)
            )
        ).first()
        return row is not None

    async def update_alert_status(
        self,
        alert_id: str,
        *,
        status: str,
        session_id: str | None = None,
    ) -> HeartbeatAlertRecord | None:
        if status not in HEARTBEAT_ALERT_STATUSES:
            raise ValueError(f"invalid alert status: {status!r}")
        existing = await self.get_alert(alert_id)
        if existing is None:
            return None
        values: dict[str, object] = {
            "status": status,
            "updated_at": self._dialect.db_now_ms(),
        }
        if session_id is not None:
            values["session_id"] = session_id
        await self._conn.execute(
            update(heartbeat_alerts)
            .where(
                self._scope_where(heartbeat_alerts),
                heartbeat_alerts.c.alert_id == alert_id,
            )
            .values(**values)
        )
        return await self.get_alert(alert_id)

    # ── Daily usage / budget ─────────────────────────────────────────────

    async def get_daily_usage(self, day_utc: str | None = None) -> HeartbeatUsageDailyRecord:
        day = day_utc or utc_day_key()
        row = (
            await self._conn.execute(
                select(heartbeat_usage_daily).where(
                    self._scope_where(heartbeat_usage_daily),
                    heartbeat_usage_daily.c.day_utc == day,
                )
            )
        ).mappings().first()
        if row is not None:
            return _usage_from_row(row)
        return HeartbeatUsageDailyRecord(
            tenant_id=self._context.tenant_id,
            workspace_id=self._context.workspace_id,
            day_utc=day,
            tokens_used=0,
            notifications_sent=0,
            updated_at=0,
        )

    async def add_daily_usage(
        self,
        *,
        tokens_delta: int = 0,
        notifications_delta: int = 0,
        day_utc: str | None = None,
    ) -> HeartbeatUsageDailyRecord:
        day = day_utc or utc_day_key()
        now_ms = self._dialect.db_now_ms()
        tok_inc = max(0, int(tokens_delta))
        notif_inc = max(0, int(notifications_delta))
        res = await self._conn.execute(
            update(heartbeat_usage_daily)
            .where(
                self._scope_where(heartbeat_usage_daily),
                heartbeat_usage_daily.c.day_utc == day,
            )
            .values(
                tokens_used=heartbeat_usage_daily.c.tokens_used + tok_inc,
                notifications_sent=heartbeat_usage_daily.c.notifications_sent + notif_inc,
                updated_at=now_ms,
            )
        )
        if int(res.rowcount or 0) == 0:
            savepoint = await self._conn.begin_nested()
            try:
                await self._conn.execute(
                    insert(heartbeat_usage_daily).values(
                        tenant_id=self._context.tenant_id,
                        workspace_id=self._context.workspace_id,
                        day_utc=day,
                        tokens_used=tok_inc,
                        notifications_sent=notif_inc,
                        updated_at=now_ms,
                    )
                )
                await savepoint.commit()
            except IntegrityError:
                await savepoint.rollback()
                await self._conn.execute(
                    update(heartbeat_usage_daily)
                    .where(
                        self._scope_where(heartbeat_usage_daily),
                        heartbeat_usage_daily.c.day_utc == day,
                    )
                    .values(
                        tokens_used=heartbeat_usage_daily.c.tokens_used + tok_inc,
                        notifications_sent=heartbeat_usage_daily.c.notifications_sent + notif_inc,
                        updated_at=now_ms,
                    )
                )
        return await self.get_daily_usage(day)


async def list_due_heartbeat_configs(
    conn: AsyncConnection,
    *,
    now_ms: int | None = None,
    limit: int = 20,
) -> list[HeartbeatConfigRecord]:
    cutoff = int(time.time() * 1000) if now_ms is None else int(now_ms)
    rows = (
        await conn.execute(
            select(heartbeat_configs)
            .where(
                heartbeat_configs.c.enabled == 1,
                (heartbeat_configs.c.next_check_at_ms.is_(None))
                | (heartbeat_configs.c.next_check_at_ms <= cutoff),
            )
            .order_by(heartbeat_configs.c.next_check_at_ms.asc())
            .limit(max(1, limit))
        )
    ).mappings().all()
    return [_config_from_row(row) for row in rows]
