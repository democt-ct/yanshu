"""document-level sharing replaces library-level sharing

按篇共享取代整库共享：整库共享会把不同领域的文献一起带给对方（跨领域
污染），改成 owner 勾选具体文献授权。迁移时把已有整库授权转成该 owner
当前全部非临时文献的按篇授权，保证已共享的内容不丢。

Revision ID: c8d9e0f1a2b3
Revises: b7c8d9e0f1a2
Create Date: 2026-11-17
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers
revision = "c8d9e0f1a2b3"
down_revision = "b7c8d9e0f1a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_shares",
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("grantee_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["grantee_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "document_id", "grantee_user_id", name="uq_document_shares_pair"
        ),
    )
    op.create_index(
        "ix_document_shares_document_id", "document_shares", ["document_id"]
    )
    op.create_index(
        "ix_document_shares_grantee_user_id", "document_shares", ["grantee_user_id"]
    )

    # 数据迁移：已有整库授权 → 该 owner 当前全部非临时文献的按篇授权
    op.execute(
        """
        INSERT INTO document_shares (id, document_id, grantee_user_id, created_at, updated_at)
        SELECT gen_random_uuid(), d.id, ls.grantee_user_id, now(), now()
        FROM library_shares ls
        JOIN documents d
          ON d.user_id = ls.owner_user_id
         AND d.is_temporary = false
        ON CONFLICT (document_id, grantee_user_id) DO NOTHING
        """
    )

    op.drop_index("ix_library_shares_grantee_user_id", table_name="library_shares")
    op.drop_index("ix_library_shares_owner_user_id", table_name="library_shares")
    op.drop_table("library_shares")


def downgrade() -> None:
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
    # 回退只恢复表结构：按篇授权无法无损还原为整库授权
    op.drop_index("ix_document_shares_grantee_user_id", table_name="document_shares")
    op.drop_index("ix_document_shares_document_id", table_name="document_shares")
    op.drop_table("document_shares")
