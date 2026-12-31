"""Scheduled triggers, trigger deliveries, webhook triggers, and notification channels.

Revision ID: 20261201_0006
Revises: 20261115_0005
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import MEDIUMTEXT, VARBINARY
from sqlalchemy.sql.naming import conv

revision = "20261201_0006"
down_revision = "20261115_0005"
branch_labels = None
depends_on = None


def _tables():
    metadata = sa.MetaData(
        naming_convention={
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
        }
    )
    sa.Table(
        "workspaces",
        metadata,
        sa.Column("tenant_id", sa.CHAR(36)),
        sa.Column("id", sa.CHAR(36)),
    )
    sa.Table(
        "chat_sessions",
        metadata,
        sa.Column("tenant_id", sa.CHAR(36)),
        sa.Column("workspace_id", sa.CHAR(36)),
        sa.Column("id", sa.CHAR(36)),
    )
    payload_type = sa.Text().with_variant(MEDIUMTEXT(), "mysql")

    scheduled_triggers = Table(
        "scheduled_triggers",
        metadata,
        Column("trigger_id", sa.CHAR(36), primary_key=True),
        Column("tenant_id", sa.CHAR(36), nullable=False),
        Column("workspace_id", sa.CHAR(36), nullable=False),
        Column("session_id", sa.CHAR(36), nullable=True),
        Column("name", String(128), nullable=False),
        Column("schedule_type", String(16), nullable=False),
        Column("cron_expr", String(128), nullable=True),
        Column("timezone", String(64), nullable=False, server_default="UTC"),
        Column("next_fire_at_ms", BigInteger, nullable=True),
        Column("prompt_template", payload_type, nullable=False),
        Column("planning_mode", String(16), nullable=False, server_default="auto"),
        Column("enabled", Integer, nullable=False, server_default="1"),
        Column("last_run_id", sa.CHAR(36), nullable=True),
        Column("last_status", String(32), nullable=True),
        Column("version", BigInteger, nullable=False, server_default="1"),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        UniqueConstraint("tenant_id", "workspace_id", "trigger_id"),
        CheckConstraint(
            "schedule_type IN ('cron', 'one_off')",
            name=conv("ck_scheduled_triggers_schedule_type_valid"),
        ),
        CheckConstraint(
            "planning_mode IN ('auto', 'never', 'always')",
            name=conv("ck_scheduled_triggers_planning_mode_valid"),
        ),
        CheckConstraint(
            "enabled IN (0, 1)",
            name=conv("ck_scheduled_triggers_enabled_valid"),
        ),
        Index("ix_scheduled_triggers_due", "enabled", "next_fire_at_ms"),
        Index("ix_scheduled_triggers_tenant_ws", "tenant_id", "workspace_id"),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "session_id"],
            [
                "chat_sessions.tenant_id",
                "chat_sessions.workspace_id",
                "chat_sessions.id",
            ],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    trigger_deliveries = Table(
        "trigger_deliveries",
        metadata,
        Column("delivery_id", sa.CHAR(36), primary_key=True),
        Column("tenant_id", sa.CHAR(36), nullable=False),
        Column("workspace_id", sa.CHAR(36), nullable=False),
        Column("trigger_id", sa.CHAR(36), nullable=True),
        Column("webhook_id", sa.CHAR(36), nullable=True),
        Column("scheduled_slot_ms", BigInteger, nullable=True),
        Column("idempotency_key", String(160), nullable=False),
        Column("session_id", sa.CHAR(36), nullable=True),
        Column("run_id", sa.CHAR(36), nullable=True),
        Column("status", String(32), nullable=False),
        Column("error_detail", payload_type, nullable=True),
        Column("created_at", BigInteger, nullable=False),
        UniqueConstraint("tenant_id", "workspace_id", "idempotency_key"),
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'awaiting_user', 'failed', 'skipped')",
            name=conv("ck_trigger_deliveries_status_valid"),
        ),
        Index("ix_trigger_deliveries_trigger_created", "trigger_id", "created_at"),
        Index("ix_trigger_deliveries_tenant_ws", "tenant_id", "workspace_id"),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    webhook_triggers = Table(
        "webhook_triggers",
        metadata,
        Column("webhook_id", sa.CHAR(36), primary_key=True),
        Column("tenant_id", sa.CHAR(36), nullable=False),
        Column("workspace_id", sa.CHAR(36), nullable=False),
        Column("session_id", sa.CHAR(36), nullable=True),
        Column("name", String(128), nullable=False),
        Column("prompt_template", payload_type, nullable=False),
        Column("planning_mode", String(16), nullable=False, server_default="auto"),
        Column("enabled", Integer, nullable=False, server_default="1"),
        Column("secret_id", sa.CHAR(36), nullable=False),
        Column("key_provider_name", String(128), nullable=False),
        Column("format_version", Integer, nullable=False),
        Column("algorithm", String(32), nullable=False),
        Column("key_version", Integer, nullable=False),
        Column("nonce", LargeBinary(12).with_variant(VARBINARY(12), "mysql"), nullable=False),
        Column("ciphertext", LargeBinary, nullable=False),
        Column("last_triggered_at", BigInteger, nullable=True),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        CheckConstraint(
            "planning_mode IN ('auto', 'never', 'always')",
            name=conv("ck_webhook_triggers_planning_mode_valid"),
        ),
        CheckConstraint(
            "enabled IN (0, 1)",
            name=conv("ck_webhook_triggers_enabled_valid"),
        ),
        Index("ix_webhook_triggers_tenant_ws", "tenant_id", "workspace_id"),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "session_id"],
            [
                "chat_sessions.tenant_id",
                "chat_sessions.workspace_id",
                "chat_sessions.id",
            ],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    notification_channels = Table(
        "notification_channels",
        metadata,
        Column("channel_id", sa.CHAR(36), primary_key=True),
        Column("tenant_id", sa.CHAR(36), nullable=False),
        Column("workspace_id", sa.CHAR(36), nullable=False),
        Column("name", String(128), nullable=False),
        Column("channel_type", String(32), nullable=False),
        Column("events_json", payload_type, nullable=False),
        Column("enabled", Integer, nullable=False, server_default="1"),
        Column("secret_id", sa.CHAR(36), nullable=False),
        Column("key_provider_name", String(128), nullable=False),
        Column("format_version", Integer, nullable=False),
        Column("algorithm", String(32), nullable=False),
        Column("key_version", Integer, nullable=False),
        Column("nonce", LargeBinary(12).with_variant(VARBINARY(12), "mysql"), nullable=False),
        Column("ciphertext", LargeBinary, nullable=False),
        Column("url_preview", String(128), nullable=False),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        CheckConstraint(
            "channel_type IN ('slack', 'discord', 'feishu', 'wecom', 'webhook')",
            name=conv("ck_notification_channels_type_valid"),
        ),
        CheckConstraint(
            "enabled IN (0, 1)",
            name=conv("ck_notification_channels_enabled_valid"),
        ),
        Index("ix_notification_channels_tenant_ws", "tenant_id", "workspace_id"),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    return {
        scheduled_triggers.name: scheduled_triggers,
        trigger_deliveries.name: trigger_deliveries,
        webhook_triggers.name: webhook_triggers,
        notification_channels.name: notification_channels,
    }


def upgrade():
    for table in _tables().values():
        if op.get_context().dialect.name == "mysql":
            table.dialect_options["mysql"]["engine"] = "InnoDB"
            table.dialect_options["mysql"]["charset"] = "utf8mb4"
        table.create(op.get_bind())


def downgrade():
    for name in reversed(list(_tables())):
        op.drop_table(name)
