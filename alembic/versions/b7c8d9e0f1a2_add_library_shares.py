"""add library_shares for realtime library sharing

owner 把整个文献库实时共享给 grantee（只读）。检索与列表通过
document_service.visibility_gate_clause 统一按「本人 + 被共享库」过滤。

Revision ID: b7c8d9e0f1a2
Revises: e5f6a7b8c9d0
Create Date: 2026-11-17
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers
revision = "b7c8d9e0f1a2"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "library_shares",
        sa.Column("owner_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("grantee_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["grantee_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "owner_user_id", "grantee_user_id", name="uq_library_shares_pair"
        ),
    )
    op.create_index(
        "ix_library_shares_owner_user_id", "library_shares", ["owner_user_id"]
    )
    op.create_index(
        "ix_library_shares_grantee_user_id", "library_shares", ["grantee_user_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_library_shares_grantee_user_id", table_name="library_shares")
    op.drop_index("ix_library_shares_owner_user_id", table_name="library_shares")
    op.drop_table("library_shares")
