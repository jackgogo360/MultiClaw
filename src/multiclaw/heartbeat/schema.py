"""SQLAlchemy table definitions for Proactive Heartbeat persistence."""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy.sql.elements import conv

HEARTBEAT_TABLES: frozenset[str] = frozenset(
    {
        "heartbeat_configs",
        "heartbeat_watches",
        "heartbeat_alerts",
        "heartbeat_usage_daily",
    }
)


def define_tables(
    metadata: MetaData,
    uuid_type: Any,
    payload_type: Any,
) -> dict[str, Table]:
    configs = Table(
        "heartbeat_configs",
        metadata,
        Column("tenant_id", uuid_type, primary_key=True),
        Column("workspace_id", uuid_type, primary_key=True),
        Column("enabled", Integer, nullable=False, server_default="0"),
        Column("interval_minutes", Integer, nullable=False, server_default="60"),
        Column("morning_brief_enabled", Integer, nullable=False, server_default="0"),
        Column("morning_brief_cron", String(128), nullable=False, server_default="0 8 * * *"),
        Column("timezone", String(64), nullable=False, server_default="UTC"),
        Column("quiet_hours_start", String(5), nullable=True),
        Column("quiet_hours_end", String(5), nullable=True),
        Column("max_notifications_per_day", Integer, nullable=False, server_default="5"),
        Column("daily_token_budget", Integer, nullable=False, server_default="30000"),
        Column("next_check_at_ms", BigInteger, nullable=True),
        Column("last_checked_at_ms", BigInteger, nullable=True),
        Column("last_morning_brief_day", String(16), nullable=True),
        Column("last_snapshot_json", payload_type, nullable=False),
        Column("version", BigInteger, nullable=False, server_default="1"),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        CheckConstraint(
            "enabled IN (0, 1)",
            name=conv("ck_heartbeat_configs_enabled_valid"),
        ),
        CheckConstraint(
            "morning_brief_enabled IN (0, 1)",
            name=conv("ck_heartbeat_configs_morning_brief_enabled_valid"),
        ),
        CheckConstraint(
            "interval_minutes >= 5",
            name=conv("ck_heartbeat_configs_interval_valid"),
        ),
        CheckConstraint(
            "max_notifications_per_day >= 1",
            name=conv("ck_heartbeat_configs_max_notifications_valid"),
        ),
        CheckConstraint(
            "daily_token_budget >= 1000",
            name=conv("ck_heartbeat_configs_daily_budget_valid"),
        ),
        Index("ix_heartbeat_configs_due", "enabled", "next_check_at_ms"),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            name="fk_heartbeat_configs_workspaces",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    watches = Table(
        "heartbeat_watches",
        metadata,
        Column("watch_id", uuid_type, primary_key=True),
        Column("tenant_id", uuid_type, nullable=False),
        Column("workspace_id", uuid_type, nullable=False),
        Column("name", String(128), nullable=False),
        Column("watch_type", String(16), nullable=False),
        Column("target", String(1024), nullable=False),
        Column("criteria", String(512), nullable=False, server_default=""),
        Column("interval_minutes", Integer, nullable=False, server_default="60"),
        Column("next_check_at_ms", BigInteger, nullable=True),
        Column("last_checked_at_ms", BigInteger, nullable=True),
        Column("last_content_hash", String(64), nullable=True),
        Column("last_snapshot_excerpt", payload_type, nullable=True),
        Column("enabled", Integer, nullable=False, server_default="1"),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        UniqueConstraint(
            "tenant_id",
            "workspace_id",
            "watch_id",
            name="uq_heartbeat_watches_scope",
        ),
        CheckConstraint(
            "watch_type IN ('url', 'topic')",
            name=conv("ck_heartbeat_watches_type_valid"),
        ),
        CheckConstraint(
            "enabled IN (0, 1)",
            name=conv("ck_heartbeat_watches_enabled_valid"),
        ),
        CheckConstraint(
            "interval_minutes >= 5",
            name=conv("ck_heartbeat_watches_interval_valid"),
        ),
        Index("ix_heartbeat_watches_tenant_ws", "tenant_id", "workspace_id"),
        Index("ix_heartbeat_watches_due", "enabled", "next_check_at_ms"),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            name="fk_heartbeat_watches_workspaces",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    alerts = Table(
        "heartbeat_alerts",
        metadata,
        Column("alert_id", uuid_type, primary_key=True),
        Column("tenant_id", uuid_type, nullable=False),
        Column("workspace_id", uuid_type, nullable=False),
        Column("category", String(32), nullable=False),
        Column("dedupe_key", String(191), nullable=False),
        Column("title", String(255), nullable=False),
        Column("summary", payload_type, nullable=False),
        Column("evidence_json", payload_type, nullable=False),
        Column("suggested_prompt", payload_type, nullable=False),
        Column("session_id", uuid_type, nullable=True),
        Column("status", String(16), nullable=False, server_default="unread"),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        UniqueConstraint(
            "tenant_id",
            "workspace_id",
            "alert_id",
            name="uq_heartbeat_alerts_scope",
        ),
        CheckConstraint(
            "category IN ('morning_brief', 'watch_update', 'memory_reminder', 'workspace_digest')",
            name=conv("ck_heartbeat_alerts_category_valid"),
        ),
        CheckConstraint(
            "status IN ('unread', 'acted', 'dismissed')",
            name=conv("ck_heartbeat_alerts_status_valid"),
        ),
        Index(
            "ix_heartbeat_alerts_tenant_ws_created",
            "tenant_id",
            "workspace_id",
            "created_at",
        ),
        Index(
            "ix_heartbeat_alerts_dedupe",
            "tenant_id",
            "workspace_id",
            "dedupe_key",
            "created_at",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            name="fk_heartbeat_alerts_workspaces",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "session_id"],
            ["chat_sessions.tenant_id", "chat_sessions.workspace_id", "chat_sessions.id"],
            name="fk_heartbeat_alerts_session",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    usage_daily = Table(
        "heartbeat_usage_daily",
        metadata,
        Column("tenant_id", uuid_type, primary_key=True),
        Column("workspace_id", uuid_type, primary_key=True),
        Column("day_utc", String(16), primary_key=True),
        Column("tokens_used", Integer, nullable=False, server_default="0"),
        Column("notifications_sent", Integer, nullable=False, server_default="0"),
        Column("updated_at", BigInteger, nullable=False),
        CheckConstraint(
            "tokens_used >= 0",
            name=conv("ck_heartbeat_usage_daily_tokens_valid"),
        ),
        CheckConstraint(
            "notifications_sent >= 0",
            name=conv("ck_heartbeat_usage_daily_notifications_valid"),
        ),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            name="fk_heartbeat_usage_daily_workspaces",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    return {
        table.name: table
        for table in (configs, watches, alerts, usage_daily)
    }
