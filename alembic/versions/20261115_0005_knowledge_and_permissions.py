"""Knowledge base collections/documents/chunks and declarative permission rules.

Revision ID: 20261115_0005
Revises: 20261101_0004
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.sql.naming import conv

revision = "20261115_0005"
down_revision = "20261101_0004"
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

    knowledge_collections = Table(
        "knowledge_collections",
        metadata,
        Column("collection_id", sa.CHAR(36), primary_key=True),
        Column("tenant_id", sa.CHAR(36), nullable=False),
        Column("workspace_id", sa.CHAR(36), nullable=False),
        Column("name", String(128), nullable=False),
        Column("description", String(512), nullable=False),
        Column("source_type", String(32), nullable=False),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        UniqueConstraint("tenant_id", "workspace_id", "name"),
        UniqueConstraint("tenant_id", "workspace_id", "collection_id"),
        CheckConstraint(
            "source_type IN ('text', 'workspace')",
            name=conv("ck_knowledge_collections_source_type_valid"),
        ),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id"],
            ["workspaces.tenant_id", "workspaces.id"],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    knowledge_documents = Table(
        "knowledge_documents",
        metadata,
        Column("document_id", sa.CHAR(36), primary_key=True),
        Column("collection_id", sa.CHAR(36), nullable=False),
        Column("tenant_id", sa.CHAR(36), nullable=False),
        Column("workspace_id", sa.CHAR(36), nullable=False),
        Column("title", String(255), nullable=False),
        Column("source_path", String(512), nullable=True),
        Column("content_sha256", CHAR(64), nullable=False),
        Column("chunk_count", Integer, nullable=False),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        UniqueConstraint("tenant_id", "workspace_id", "collection_id", "document_id"),
        CheckConstraint(
            "chunk_count >= 0",
            name=conv("ck_knowledge_documents_chunk_count_valid"),
        ),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "collection_id"],
            [
                "knowledge_collections.tenant_id",
                "knowledge_collections.workspace_id",
                "knowledge_collections.collection_id",
            ],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    knowledge_chunks = Table(
        "knowledge_chunks",
        metadata,
        Column("chunk_id", sa.CHAR(36), primary_key=True),
        Column("collection_id", sa.CHAR(36), nullable=False),
        Column("document_id", sa.CHAR(36), nullable=False),
        Column("tenant_id", sa.CHAR(36), nullable=False),
        Column("workspace_id", sa.CHAR(36), nullable=False),
        Column("chunk_index", Integer, nullable=False),
        Column("content", payload_type, nullable=False),
        Column("embedding_json", payload_type, nullable=True),
        Column("embedding_dim", Integer, nullable=True),
        Column("created_at", BigInteger, nullable=False),
        UniqueConstraint("tenant_id", "workspace_id", "document_id", "chunk_index"),
        Index(
            "ix_knowledge_chunks_tenant_ws_collection",
            "tenant_id",
            "workspace_id",
            "collection_id",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "collection_id", "document_id"],
            [
                "knowledge_documents.tenant_id",
                "knowledge_documents.workspace_id",
                "knowledge_documents.collection_id",
                "knowledge_documents.document_id",
            ],
            ondelete="RESTRICT",
            onupdate="RESTRICT",
        ),
    )

    permission_rules = Table(
        "permission_rules",
        metadata,
        Column("rule_id", sa.CHAR(36), primary_key=True),
        Column("tenant_id", sa.CHAR(36), nullable=False),
        Column("workspace_id", sa.CHAR(36), nullable=False),
        Column("session_id", sa.CHAR(36), nullable=True),
        Column("tool_name", String(128), nullable=False),
        Column("pattern_json", payload_type, nullable=False),
        Column("effect", String(16), nullable=False),
        Column("priority", Integer, nullable=False),
        Column("created_at", BigInteger, nullable=False),
        CheckConstraint(
            "effect IN ('allow', 'deny', 'ask')",
            name=conv("ck_permission_rules_effect_valid"),
        ),
        Index(
            "ix_permission_rules_tenant_ws_tool",
            "tenant_id",
            "workspace_id",
            "tool_name",
        ),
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

    return {
        knowledge_collections.name: knowledge_collections,
        knowledge_documents.name: knowledge_documents,
        knowledge_chunks.name: knowledge_chunks,
        permission_rules.name: permission_rules,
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
