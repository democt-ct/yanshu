"""add knowledge_libraries and documents.library_id

按领域分库：同一用户可建多个库（目标检测 / Agent …），文献通过
documents.library_id 归属；删除库时文献回到未分类（SET NULL），不删文献。

Revision ID: d9e0f1a2b3c4
Revises: c8d9e0f1a2b3
Create Date: 2026-11-17
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers
revision = "d9e0f1a2b3c4"
down_revision = "c8d9e0f1a2b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "knowledge_libraries",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "name", name="uq_knowledge_libraries_user_name"
        ),
    )
    op.create_index(
        "ix_knowledge_libraries_user_id", "knowledge_libraries", ["user_id"]
    )

    op.add_column(
        "documents",
        sa.Column("library_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_index("ix_documents_library_id", "documents", ["library_id"])
    op.create_foreign_key(
        "fk_documents_library_id",
        "documents",
        "knowledge_libraries",
        ["library_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_documents_library_id", "documents", type_="foreignkey")
    op.drop_index("ix_documents_library_id", table_name="documents")
    op.drop_column("documents", "library_id")
    op.drop_index("ix_knowledge_libraries_user_id", table_name="knowledge_libraries")
    op.drop_table("knowledge_libraries")
