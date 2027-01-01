from __future__ import annotations

from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import VARBINARY
from sqlalchemy.sql.elements import conv

IM_TABLES: frozenset[str] = frozenset(
    {
        "im_gateways",
        "im_pairing_codes",
        "im_bindings",
        "im_inbound_events",
        "im_short_approvals",
    }
)


def define_tables(
    metadata: MetaData,
    uuid_type: Any,
    payload_type: Any,
) -> dict[str, Table]:
    gateways = Table(
        "im_gateways",
        metadata,
        Column("gateway_id", uuid_type, primary_key=True),
        Column("tenant_id", uuid_type, nullable=False),
        Column("workspace_id", uuid_type, nullable=False),
        Column("platform", String(16), nullable=False),
        Column("transport_mode", String(16), nullable=False),
        Column("name", String(128), nullable=False),
        Column("enabled", Integer, nullable=False, server_default="1"),
        Column("allow_group_mentions", Integer, nullable=False, server_default="0"),
        Column("config_json", payload_type, nullable=False),
        Column("secret_id", uuid_type, nullable=False),
        Column("key_provider_name", String(128), nullable=False),
        Column("format_version", Integer, nullable=False),
        Column("algorithm", String(32), nullable=False),
        Column("key_version", Integer, nullable=False),
        Column("nonce", LargeBinary(12).with_variant(VARBINARY(12), "mysql"), nullable=False),
        Column("ciphertext", LargeBinary, nullable=False),
        Column("credential_preview", String(128), nullable=False),
        Column("status", String(32), nullable=False),
        Column("last_error_code", String(64), nullable=True),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        UniqueConstraint("tenant_id", "workspace_id", "gateway_id", name="uq_im_gateways_scope"),
        CheckConstraint(
            "platform IN ('feishu', 'wecom', 'slack')",
            name=conv("ck_im_gateways_platform_valid"),
        ),
        CheckConstraint(
            "transport_mode IN ('long_conn', 'webhook')",
            name=conv("ck_im_gateways_transport_mode_valid"),
        ),
        CheckConstraint(
            "enabled IN (0, 1)",
            name=conv("ck_im_gateways_enabled_valid"),
        ),
        CheckConstraint(
            "allow_group_mentions IN (0, 1)",
            name=conv("ck_im_gateways_allow_group_mentions_valid"),
        ),
        CheckConstraint(
            "status IN ('disconnected', 'connecting', 'connected', 'error')",
            name=conv("ck_im_gateways_status_valid"),
        ),
        Index("ix_im_gateways_tenant_ws", "tenant_id", "workspace_id"),
        Index("ix_im_gateways_enabled_transport", "enabled", "transport_mode"),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            name="fk_im_gateways_workspaces",
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    pairing_codes = Table(
        "im_pairing_codes",
        metadata,
        Column("pairing_id", uuid_type, primary_key=True),
        Column("tenant_id", uuid_type, nullable=False),
        Column("workspace_id", uuid_type, nullable=False),
        Column("gateway_id", uuid_type, nullable=False),
        Column("code_digest", String(128), nullable=False),
        Column("expires_at", BigInteger, nullable=False),
        Column("attempts", Integer, nullable=False, server_default="0"),
        Column("consumed_at", BigInteger, nullable=True),
        Column("created_at", BigInteger, nullable=False),
        CheckConstraint(
            "attempts >= 0",
            name=conv("ck_im_pairing_codes_attempts_valid"),
        ),
        Index("ix_im_pairing_codes_gateway_created", "gateway_id", "created_at"),
        Index("ix_im_pairing_codes_tenant_ws", "tenant_id", "workspace_id"),
        ForeignKeyConstraint(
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

    bindings = Table(
        "im_bindings",
        metadata,
        Column("binding_id", uuid_type, primary_key=True),
        Column("tenant_id", uuid_type, nullable=False),
        Column("workspace_id", uuid_type, nullable=False),
        Column("gateway_id", uuid_type, nullable=False),
        Column("platform", String(16), nullable=False),
        Column("external_user_id", String(191), nullable=False),
        Column("external_chat_id", String(191), nullable=False),
        Column("chat_scope", String(16), nullable=False),
        Column("active_session_id", uuid_type, nullable=True),
        Column("status", String(16), nullable=False),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        UniqueConstraint(
            "gateway_id",
            "external_chat_id",
            "external_user_id",
            name="uq_im_bindings_gateway_chat_user",
        ),
        UniqueConstraint(
            "tenant_id",
            "workspace_id",
            "binding_id",
            name="uq_im_bindings_scope",
        ),
        CheckConstraint(
            "platform IN ('feishu', 'wecom', 'slack')",
            name=conv("ck_im_bindings_platform_valid"),
        ),
        CheckConstraint(
            "chat_scope IN ('dm', 'group')",
            name=conv("ck_im_bindings_chat_scope_valid"),
        ),
        CheckConstraint(
            "status IN ('active', 'revoked')",
            name=conv("ck_im_bindings_status_valid"),
        ),
        Index("ix_im_bindings_tenant_ws", "tenant_id", "workspace_id"),
        Index("ix_im_bindings_gateway_status", "gateway_id", "status"),
        ForeignKeyConstraint(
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
        ForeignKeyConstraint(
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

    inbound_events = Table(
        "im_inbound_events",
        metadata,
        Column("id", uuid_type, primary_key=True),
        Column("gateway_id", uuid_type, nullable=False),
        Column("tenant_id", uuid_type, nullable=False),
        Column("workspace_id", uuid_type, nullable=False),
        Column("external_event_id", String(191), nullable=False),
        Column("external_message_id", String(191), nullable=True),
        Column("session_id", uuid_type, nullable=True),
        Column("run_id", uuid_type, nullable=True),
        Column("reply_message_id", String(191), nullable=True),
        Column("created_at", BigInteger, nullable=False),
        UniqueConstraint(
            "gateway_id",
            "external_event_id",
            name="uq_im_inbound_events_gateway_event",
        ),
        Index("ix_im_inbound_events_tenant_ws", "tenant_id", "workspace_id"),
        Index("ix_im_inbound_events_gateway_created", "gateway_id", "created_at"),
        ForeignKeyConstraint(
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
        ForeignKeyConstraint(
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

    short_approvals = Table(
        "im_short_approvals",
        metadata,
        Column("challenge_id", uuid_type, primary_key=True),
        Column("tenant_id", uuid_type, nullable=False),
        Column("workspace_id", uuid_type, nullable=False),
        Column("gateway_id", uuid_type, nullable=False),
        Column("binding_id", uuid_type, nullable=False),
        Column("short_code", String(16), nullable=False),
        Column("target_kind", String(16), nullable=False),
        Column("target_id", uuid_type, nullable=False),
        Column("target_version", Integer, nullable=False),
        Column("session_id", uuid_type, nullable=False),
        Column("run_id", uuid_type, nullable=True),
        Column("status", String(16), nullable=False),
        Column("expires_at", BigInteger, nullable=False),
        Column("created_at", BigInteger, nullable=False),
        UniqueConstraint(
            "binding_id",
            "short_code",
            name="uq_im_short_approvals_binding_code",
        ),
        CheckConstraint(
            "target_kind IN ('approval', 'plan')",
            name=conv("ck_im_short_approvals_kind_valid"),
        ),
        CheckConstraint(
            "status IN ('pending', 'consumed', 'expired')",
            name=conv("ck_im_short_approvals_status_valid"),
        ),
        Index(
            "ix_im_short_approvals_binding_status",
            "binding_id",
            "status",
            "expires_at",
        ),
        Index("ix_im_short_approvals_tenant_ws", "tenant_id", "workspace_id"),
        ForeignKeyConstraint(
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
