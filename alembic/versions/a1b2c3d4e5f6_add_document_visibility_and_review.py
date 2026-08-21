"""add document visibility and direction review

Revision ID: a1b2c3d4e5f6
Revises: f4a5b6c7d8e9
Create Date: 2026-08-21 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a1b2c3d4e5f6"
down_revision: str | None = "f4a5b6c7d8e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("visibility", sa.String(20), nullable=False, server_default="shared"),
    )
    op.create_index("ix_documents_visibility", "documents", ["visibility"])
    op.add_column("documents", sa.Column("review_status", sa.String(20), nullable=True))
    op.add_column("documents", sa.Column("review_reason", sa.Text(), nullable=True))
    op.add_column(
        "documents",
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
    )
    # 存量共享文献视为已过审（祖父条款），个人/临时文档无需审核保持 NULL
    op.execute(
        "UPDATE documents SET review_status = 'auto_approved' "
        "WHERE visibility = 'shared' AND is_temporary = false"
    )


def downgrade() -> None:
    op.drop_column("documents", "reviewed_at")
    op.drop_column("documents", "review_reason")
    op.drop_column("documents", "review_status")
    op.drop_index("ix_documents_visibility", table_name="documents")
    op.drop_column("documents", "visibility")
