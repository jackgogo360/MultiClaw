"""Add custom instructions and prompt templates to tenant_preferences.

Revision ID: 20261221_0007
Revises: 20261201_0006
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import MEDIUMTEXT

revision = "20261221_0007"
down_revision = "20261201_0006"
branch_labels = None
depends_on = None


def upgrade():
    payload_type = sa.Text().with_variant(MEDIUMTEXT(), "mysql")
    op.add_column("tenant_preferences", sa.Column("custom_instructions", payload_type, nullable=True))
    op.add_column("tenant_preferences", sa.Column("prompt_templates_json", payload_type, nullable=True))


def downgrade():
    op.drop_column("tenant_preferences", "prompt_templates_json")
    op.drop_column("tenant_preferences", "custom_instructions")
