"""Tenant preferences for model routing, planning mode, and runtime capabilities.

Revision ID: 20261101_0004
Revises: 20261002_0003
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import BigInteger, CheckConstraint, Column, ForeignKeyConstraint, String, Table
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.sql.naming import conv

revision = "20261101_0004"
down_revision = "20261002_0003"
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
    payload_type = sa.Text().with_variant(MEDIUMTEXT(), "mysql")
    tenant_preferences = Table(
        "tenant_preferences",
        metadata,
        Column("tenant_id", sa.CHAR(36), primary_key=True),
        Column("workspace_id", sa.CHAR(36), primary_key=True),
        Column("default_model", String(128), nullable=True),
        Column("default_planning_mode", String(16), nullable=True),
        Column("fallback_models_json", payload_type, nullable=False),
        Column("disabled_mcp_servers_json", payload_type, nullable=False),
        Column("disabled_skills_json", payload_type, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        CheckConstraint(
            "default_planning_mode IS NULL OR default_planning_mode IN ('auto', 'always', 'never')",
            name=conv("ck_tenant_preferences_default_planning_mode_valid"),
        ),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )
    return {tenant_preferences.name: tenant_preferences}


def upgrade():
    for table in _tables().values():
        if op.get_context().dialect.name == "mysql":
            table.dialect_options["mysql"]["engine"] = "InnoDB"
            table.dialect_options["mysql"]["charset"] = "utf8mb4"
        table.create(op.get_bind())


def downgrade():
    for name in reversed(list(_tables())):
        op.drop_table(name)
