"""Add bidirectional IM gateway tables."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import MEDIUMTEXT, VARBINARY
from sqlalchemy.sql.elements import conv

revision = "20261231_0011"
down_revision = "20261231_0010"
branch_labels = None
depends_on = None


def _define_tables(metadata: sa.MetaData, uuid_type, payload_type) -> dict[str, sa.Table]:
    gateways = sa.Table(
        "im_gateways",
        metadata,
        sa.Column("gateway_id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, nullable=False),
        sa.Column("workspace_id", uuid_type, nullable=False),
        sa.Column("platform", sa.String(16), nullable=False),
        sa.Column("transport_mode", sa.String(16), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("enabled", sa.Integer, nullable=False, server_default="1"),
        sa.Column("allow_group_mentions", sa.Integer, nullable=False, server_default="0"),
        sa.Column("config_json", payload_type, nullable=False),
        sa.Column("secret_id", uuid_type, nullable=False),
        sa.Column("key_provider_name", sa.String(128), nullable=False),
        sa.Column("format_version", sa.Integer, nullable=False),
        sa.Column("algorithm", sa.String(32), nullable=False),
        sa.Column("key_version", sa.Integer, nullable=False),
        sa.Column("nonce", sa.LargeBinary(12).with_variant(VARBINARY(12), "mysql"), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary, nullable=False),
        sa.Column("credential_preview", sa.String(128), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.Column("updated_at", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("tenant_id", "workspace_id", "gateway_id", name="uq_im_gateways_scope"),
        sa.CheckConstraint(
            "platform IN ('feishu', 'wecom', 'slack')",
            name=conv("ck_im_gateways_platform_valid"),
        ),
        sa.CheckConstraint(
            "transport_mode IN ('long_conn', 'webhook')",
            name=conv("ck_im_gateways_transport_mode_valid"),
        ),
        sa.CheckConstraint(
            "enabled IN (0, 1)",
            name=conv("ck_im_gateways_enabled_valid"),
        ),
        sa.CheckConstraint(
            "allow_group_mentions IN (0, 1)",
            name=conv("ck_im_gateways_allow_group_mentions_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('disconnected', 'connecting', 'connected', 'error')",
            name=conv("ck_im_gateways_status_valid"),
        ),
        sa.Index("ix_im_gateways_tenant_ws", "tenant_id", "workspace_id"),
        sa.Index("ix_im_gateways_enabled_transport", "enabled", "transport_mode"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            name="fk_im_gateways_workspaces",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    pairing_codes = sa.Table(
        "im_pairing_codes",
        metadata,
        sa.Column("pairing_id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, nullable=False),
        sa.Column("workspace_id", uuid_type, nullable=False),
        sa.Column("gateway_id", uuid_type, nullable=False),
        sa.Column("code_digest", sa.String(128), nullable=False),
        sa.Column("expires_at", sa.BigInteger, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("consumed_at", sa.BigInteger, nullable=True),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.CheckConstraint(
            "attempts >= 0",
            name=conv("ck_im_pairing_codes_attempts_valid"),
        ),
        sa.Index("ix_im_pairing_codes_gateway_created", "gateway_id", "created_at"),
        sa.Index("ix_im_pairing_codes_tenant_ws", "tenant_id", "workspace_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "gateway_id"],
            [
                "im_gateways.tenant_id",
                "im_gateways.workspace_id",
                "im_gateways.gateway_id",
            ],
            name="fk_im_pairing_codes_gateway",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    bindings = sa.Table(
        "im_bindings",
        metadata,
        sa.Column("binding_id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, nullable=False),
        sa.Column("workspace_id", uuid_type, nullable=False),
        sa.Column("gateway_id", uuid_type, nullable=False),
        sa.Column("platform", sa.String(16), nullable=False),
        sa.Column("external_user_id", sa.String(191), nullable=False),
        sa.Column("external_chat_id", sa.String(191), nullable=False),
        sa.Column("chat_scope", sa.String(16), nullable=False),
        sa.Column("active_session_id", uuid_type, nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.Column("updated_at", sa.BigInteger, nullable=False),
        sa.UniqueConstraint(
            "gateway_id",
            "external_chat_id",
            "external_user_id",
            name="uq_im_bindings_gateway_chat_user",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "workspace_id",
            "binding_id",
            name="uq_im_bindings_scope",
        ),
        sa.CheckConstraint(
            "platform IN ('feishu', 'wecom', 'slack')",
            name=conv("ck_im_bindings_platform_valid"),
        ),
        sa.CheckConstraint(
            "chat_scope IN ('dm', 'group')",
            name=conv("ck_im_bindings_chat_scope_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('active', 'revoked')",
            name=conv("ck_im_bindings_status_valid"),
        ),
        sa.Index("ix_im_bindings_tenant_ws", "tenant_id", "workspace_id"),
        sa.Index("ix_im_bindings_gateway_status", "gateway_id", "status"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "gateway_id"],
            [
                "im_gateways.tenant_id",
                "im_gateways.workspace_id",
                "im_gateways.gateway_id",
            ],
            name="fk_im_bindings_gateway",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "active_session_id"],
            [
                "chat_sessions.tenant_id",
                "chat_sessions.workspace_id",
                "chat_sessions.id",
            ],
            name="fk_im_bindings_session",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    inbound_events = sa.Table(
        "im_inbound_events",
        metadata,
        sa.Column("id", uuid_type, primary_key=True),
        sa.Column("gateway_id", uuid_type, nullable=False),
        sa.Column("tenant_id", uuid_type, nullable=False),
        sa.Column("workspace_id", uuid_type, nullable=False),
        sa.Column("external_event_id", sa.String(191), nullable=False),
        sa.Column("external_message_id", sa.String(191), nullable=True),
        sa.Column("session_id", uuid_type, nullable=True),
        sa.Column("run_id", uuid_type, nullable=True),
        sa.Column("reply_message_id", sa.String(191), nullable=True),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.UniqueConstraint(
            "gateway_id",
            "external_event_id",
            name="uq_im_inbound_events_gateway_event",
        ),
        sa.Index("ix_im_inbound_events_tenant_ws", "tenant_id", "workspace_id"),
        sa.Index("ix_im_inbound_events_gateway_created", "gateway_id", "created_at"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "gateway_id"],
            [
                "im_gateways.tenant_id",
                "im_gateways.workspace_id",
                "im_gateways.gateway_id",
            ],
            name="fk_im_inbound_events_gateway",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "session_id"],
            [
                "chat_sessions.tenant_id",
                "chat_sessions.workspace_id",
                "chat_sessions.id",
            ],
            name="fk_im_inbound_events_session",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    short_approvals = sa.Table(
        "im_short_approvals",
        metadata,
        sa.Column("challenge_id", uuid_type, primary_key=True),
        sa.Column("tenant_id", uuid_type, nullable=False),
        sa.Column("workspace_id", uuid_type, nullable=False),
        sa.Column("gateway_id", uuid_type, nullable=False),
        sa.Column("binding_id", uuid_type, nullable=False),
        sa.Column("short_code", sa.String(16), nullable=False),
        sa.Column("target_kind", sa.String(16), nullable=False),
        sa.Column("target_id", uuid_type, nullable=False),
        sa.Column("target_version", sa.Integer, nullable=False),
        sa.Column("session_id", uuid_type, nullable=False),
        sa.Column("run_id", uuid_type, nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.BigInteger, nullable=False),
        sa.Column("created_at", sa.BigInteger, nullable=False),
        sa.UniqueConstraint(
            "binding_id",
            "short_code",
            name="uq_im_short_approvals_binding_code",
        ),
        sa.CheckConstraint(
            "target_kind IN ('approval', 'plan')",
            name=conv("ck_im_short_approvals_kind_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'consumed', 'expired')",
            name=conv("ck_im_short_approvals_status_valid"),
        ),
        sa.Index(
            "ix_im_short_approvals_binding_status",
            "binding_id",
            "status",
            "expires_at",
        ),
        sa.Index("ix_im_short_approvals_tenant_ws", "tenant_id", "workspace_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "binding_id"],
            [
                "im_bindings.tenant_id",
                "im_bindings.workspace_id",
                "im_bindings.binding_id",
            ],
            name="fk_im_short_approvals_binding",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    return {
        table.name: table
        for table in (gateways, pairing_codes, bindings, inbound_events, short_approvals)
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
