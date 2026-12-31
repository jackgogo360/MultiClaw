"""Add mobile_sessions for revocable per-device bearer sessions.

Revision ID: 20261231_0008
Revises: 20261221_0007
"""

import sqlalchemy as sa
from alembic import op

revision = "20261231_0008"
down_revision = "20261221_0007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mobile_sessions",
        sa.Column("session_id", sa.CHAR(36), nullable=False),
        sa.Column("user_id", sa.CHAR(36), nullable=False),
        sa.Column("device_name", sa.String(128), nullable=False),
        sa.Column("platform", sa.String(16), nullable=False),
        sa.Column("created_at", sa.BIGINT(), nullable=False),
        sa.Column("expires_at", sa.BIGINT(), nullable=False),
        sa.Column("revoked_at", sa.BIGINT(), nullable=True),
        sa.CheckConstraint(
            "platform IN ('ios', 'android')",
            name=op.f("ck_mobile_sessions_mobile_sessions_platform_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_mobile_sessions_user_id_users"),
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("session_id", name=op.f("pk_mobile_sessions")),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )
    op.create_index("ix_mobile_sessions_user_id", "mobile_sessions", ["user_id"])


def downgrade():
    op.drop_index("ix_mobile_sessions_user_id", table_name="mobile_sessions")
    op.drop_table("mobile_sessions")
