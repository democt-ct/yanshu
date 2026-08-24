"""add document content safety

Revision ID: b7d1c2e3f4a5
Revises: a1b2c3d4e5f6
Create Date: 2026-08-23 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b7d1c2e3f4a5"
down_revision: str | None = "a1b2c3d4e5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("content_safety", sa.String(20), nullable=True),
    )
    op.create_index("ix_documents_content_safety", "documents", ["content_safety"])


def downgrade() -> None:
    op.drop_index("ix_documents_content_safety", table_name="documents")
    op.drop_column("documents", "content_safety")
