"""Add mobile_push_devices for per-device push notification registrations.

Revision ID: 20261231_0009
Revises: 20261231_0008
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "20261231_0009"
down_revision = "20261231_0008"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mobile_push_devices",
        sa.Column("device_id", sa.CHAR(36), nullable=False),
        sa.Column("user_id", sa.CHAR(36), nullable=False),
        sa.Column("mobile_session_id", sa.CHAR(36), nullable=False),
        sa.Column("platform", sa.String(16), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("events_json", sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql"), nullable=False),
        sa.Column("enabled", sa.Integer(), server_default="1", nullable=False),
        sa.Column("token_digest", sa.CHAR(64), nullable=False),
        sa.Column("secret_id", sa.CHAR(36), nullable=False),
        sa.Column("key_provider_name", sa.String(128), nullable=False),
        sa.Column("format_version", sa.Integer(), nullable=False),
        sa.Column("algorithm", sa.String(32), nullable=False),
        sa.Column("key_version", sa.Integer(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(12).with_variant(mysql.VARBINARY(12), "mysql"), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.BIGINT(), nullable=False),
        sa.Column("updated_at", sa.BIGINT(), nullable=False),
        sa.CheckConstraint(
            "platform IN ('ios', 'android')",
            name=op.f("ck_mobile_push_devices_platform_valid"),
        ),
        sa.CheckConstraint(
            "provider IN ('expo')",
            name=op.f("ck_mobile_push_devices_provider_valid"),
        ),
        sa.CheckConstraint(
            "enabled IN (0, 1)",
            name=op.f("ck_mobile_push_devices_enabled_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_mobile_push_devices_user_id_users"),
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["mobile_session_id"],
            ["mobile_sessions.session_id"],
            name=op.f("fk_mobile_push_devices_mobile_session_id_mobile_sessions"),
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("device_id", name=op.f("pk_mobile_push_devices")),
        sa.UniqueConstraint("mobile_session_id", name=op.f("uq_mobile_push_devices_mobile_session_id")),
        sa.UniqueConstraint("token_digest", name=op.f("uq_mobile_push_devices_token_digest")),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )
    op.create_index("ix_mobile_push_devices_user_id", "mobile_push_devices", ["user_id"])


def downgrade():
    op.drop_index("ix_mobile_push_devices_user_id", table_name="mobile_push_devices")
    op.drop_table("mobile_push_devices")
