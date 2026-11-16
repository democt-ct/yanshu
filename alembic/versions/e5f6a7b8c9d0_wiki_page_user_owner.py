"""wiki_pages 按用户归属（个人知识库隔离）

Revision ID: e5f6a7b8c9d0
Revises: c2d3e4f5a6b7
Create Date: 2026-11-16 20:00:00.000000

Wiki 页从“方向共享”改为“个人所有”：
- 新增 user_id（来源文档 owner），回填已有 source/analysis 页；
- 唯一键从 (page_type, slug) 改为 (user_id, page_type, slug)；
- 没有来源文档的历史 entity/topic 页保持 user_id=NULL，不再参与检索/展示。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "e5f6a7b8c9d0"
down_revision: str | None = "c2d3e4f5a6b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "wiki_pages",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_wiki_pages_user_id",
        "wiki_pages",
        "users",
        ["user_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_wiki_pages_user_id", "wiki_pages", ["user_id"])

    # 已关联来源文档的页面归属该文档 owner
    op.execute(
        """
        UPDATE wiki_pages AS wp
        SET user_id = d.user_id
        FROM documents AS d
        WHERE wp.document_id = d.id
        """
    )

    op.drop_constraint("uix_wiki_page_type_slug", "wiki_pages", type_="unique")
    op.create_unique_constraint(
        "uix_wiki_page_user_type_slug",
        "wiki_pages",
        ["user_id", "page_type", "slug"],
    )


def downgrade() -> None:
    # 回退到全局唯一键前，先清理跨用户重名的页面（保留最早一条）
    op.execute(
        """
        DELETE FROM wiki_pages AS a
        USING wiki_pages AS b
        WHERE a.id > b.id
          AND a.page_type = b.page_type
          AND a.slug = b.slug
        """
    )
    op.drop_constraint("uix_wiki_page_user_type_slug", "wiki_pages", type_="unique")
    op.create_unique_constraint(
        "uix_wiki_page_type_slug", "wiki_pages", ["page_type", "slug"]
    )
    op.drop_index("ix_wiki_pages_user_id", table_name="wiki_pages")
    op.drop_constraint("fk_wiki_pages_user_id", "wiki_pages", type_="foreignkey")
    op.drop_column("wiki_pages", "user_id")
