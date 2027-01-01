"""Add proactive heartbeat tables."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.sql.elements import conv

revision = "20261231_0012"
down_revision = "20261231_0011"
branch_labels = None
depends_on = None


def _define_tables(metadata: sa.MetaData, uuid_type, payload_type) -> dict[str, sa.Table]:
    configs = sa.Table(
        "heartbeat_configs",
        metadata,
        sa.Column("tenant_id", uuid_type, primary_key=True),
        sa.Column("workspace_id", uuid_type, primary_key=True),
        sa.Column("enabled", sa.Integer, nullable=False, server_default="0"),
        sa.Column("interval_minutes", sa.Integer, nullable=False, server_default="60"),
        sa.Column("morning_brief_enabled", sa.Integer, nullable=False, server_default="0"),
        sa.Column("morning_brief_cron", sa.String(128), nullable=False, server_default="0 8 * * *"),
        sa.Column("timezone", sa.String(64), nullable=False, server_default="UTC"),
        sa.Column("quiet_hours_start", sa.String(5), nullable=True),
        sa.Column("quiet_hours_end", sa.String(5), nullable=True),
        sa.Column("max_notifications_per_day", sa.Integer, nullable=False, server_default="5"),
        sa.Column("daily_token_budget", sa.Integer, nullable=False, server_default="30000"),
        sa.Column("next_check_at_ms", sa.BigInteger, nullable=True),
        sa.Column("last_checked_at_ms", sa.BigInteger, nullable=True),
        sa.Column("last_morning_brief_day", sa.String(16), nullable=True),
        sa.Column("last_snapshot_json", payload_type, nullable=False),
        sa.Column("version", sa.BigInteger, nullable=False, server_default="1"),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.Column("updated_at", sa.BigInteger, nullable=False),
        sa.CheckConstraint(
            "enabled IN (0, 1)",
            name=conv("ck_heartbeat_configs_enabled_valid"),
        ),
        sa.CheckConstraint(
            "morning_brief_enabled IN (0, 1)",
            name=conv("ck_heartbeat_configs_morning_brief_enabled_valid"),
        ),
        sa.CheckConstraint(
            "interval_minutes >= 5",
            name=conv("ck_heartbeat_configs_interval_valid"),
        ),
        sa.CheckConstraint(
            "max_notifications_per_day >= 1",
            name=conv("ck_heartbeat_configs_max_notifications_valid"),
        ),
        sa.CheckConstraint(
            "daily_token_budget >= 1000",
            name=conv("ck_heartbeat_configs_daily_budget_valid"),
        ),
        sa.Index("ix_heartbeat_configs_due", "enabled", "next_check_at_ms"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            name="fk_heartbeat_configs_workspaces",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    watches = sa.Table(
        "heartbeat_watches",
        metadata,
        sa.Column("watch_id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, nullable=False),
        sa.Column("workspace_id", uuid_type, nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("watch_type", sa.String(16), nullable=False),
        sa.Column("target", sa.String(1024), nullable=False),
        sa.Column("criteria", sa.String(512), nullable=False, server_default=""),
        sa.Column("interval_minutes", sa.Integer, nullable=False, server_default="60"),
        sa.Column("next_check_at_ms", sa.BigInteger, nullable=True),
        sa.Column("last_checked_at_ms", sa.BigInteger, nullable=True),
        sa.Column("last_content_hash", sa.String(64), nullable=True),
        sa.Column("last_snapshot_excerpt", payload_type, nullable=True),
        sa.Column("enabled", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.Column("updated_at", sa.BigInteger, nullable=False),
        sa.UniqueConstraint(
            "tenant_id",
            "workspace_id",
            "watch_id",
            name="uq_heartbeat_watches_scope",
        ),
        sa.CheckConstraint(
            "watch_type IN ('url', 'topic')",
            name=conv("ck_heartbeat_watches_type_valid"),
        ),
        sa.CheckConstraint(
            "enabled IN (0, 1)",
            name=conv("ck_heartbeat_watches_enabled_valid"),
        ),
        sa.CheckConstraint(
            "interval_minutes >= 5",
            name=conv("ck_heartbeat_watches_interval_valid"),
        ),
        sa.Index("ix_heartbeat_watches_tenant_ws", "tenant_id", "workspace_id"),
        sa.Index("ix_heartbeat_watches_due", "enabled", "next_check_at_ms"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            name="fk_heartbeat_watches_workspaces",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    alerts = sa.Table(
        "heartbeat_alerts",
        metadata,
        sa.Column("alert_id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, nullable=False),
        sa.Column("workspace_id", uuid_type, nullable=False),
        sa.Column("category", sa.String(32), nullable=False),
        sa.Column("dedupe_key", sa.String(191), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("summary", payload_type, nullable=False),
        sa.Column("evidence_json", payload_type, nullable=False),
        sa.Column("suggested_prompt", payload_type, nullable=False),
        sa.Column("session_id", uuid_type, nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="unread"),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.Column("updated_at", sa.BigInteger, nullable=False),
        sa.UniqueConstraint(
            "tenant_id",
            "workspace_id",
            "alert_id",
            name="uq_heartbeat_alerts_scope",
        ),
        sa.CheckConstraint(
            "category IN ('morning_brief', 'watch_update', 'memory_reminder', 'workspace_digest')",
            name=conv("ck_heartbeat_alerts_category_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('unread', 'acted', 'dismissed')",
            name=conv("ck_heartbeat_alerts_status_valid"),
        ),
        sa.Index(
            "ix_heartbeat_alerts_tenant_ws_created",
            "tenant_id",
            "workspace_id",
            "created_at",
        ),
        sa.Index(
            "ix_heartbeat_alerts_dedupe",
            "tenant_id",
            "workspace_id",
            "dedupe_key",
            "created_at",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            name="fk_heartbeat_alerts_workspaces",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "session_id"],
            ["chat_sessions.tenant_id", "chat_sessions.workspace_id", "chat_sessions.id"],
            name="fk_heartbeat_alerts_session",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    usage_daily = sa.Table(
        "heartbeat_usage_daily",
        metadata,
        sa.Column("tenant_id", uuid_type, primary_key=True),
        sa.Column("workspace_id", uuid_type, primary_key=True),
        sa.Column("day_utc", sa.String(16), primary_key=True),
        sa.Column("tokens_used", sa.Integer, nullable=False, server_default="0"),
        sa.Column("notifications_sent", sa.Integer, nullable=False, server_default="0"),
        sa.Column("updated_at", sa.BigInteger, nullable=False),
        sa.CheckConstraint(
            "tokens_used >= 0",
            name=conv("ck_heartbeat_usage_daily_tokens_valid"),
        ),
        sa.CheckConstraint(
            "notifications_sent >= 0",
            name=conv("ck_heartbeat_usage_daily_notifications_valid"),
        ),
        sa.ForeignKeyConstraint(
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


def _tables() -> dict[str, sa.Table]:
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
        *[sa.Column(name, sa.CHAR(36)) for name in ("tenant_id", "id")],
    )
    sa.Table(
        "chat_sessions",
        metadata,
        *[sa.Column(name, sa.CHAR(36)) for name in ("tenant_id", "workspace_id", "id")],
    )
    return _define_tables(
        metadata,
        sa.CHAR(36),
        sa.Text().with_variant(MEDIUMTEXT(), "mysql"),
    )


def upgrade() -> None:
    for table in _tables().values():
        if op.get_context().dialect.name == "mysql":
            table.dialect_options["mysql"]["engine"] = "InnoDB"
            table.dialect_options["mysql"]["charset"] = "utf8mb4"
        table.create(op.get_bind())


def downgrade() -> None:
    for name in reversed(list(_tables())):
        op.drop_table(name)
