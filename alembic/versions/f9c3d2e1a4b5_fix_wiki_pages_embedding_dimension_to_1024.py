"""fix wiki_pages embedding dimension to 1024

原迁移 b8ae1e4fbf6a 只修改了 document_chunks.embedding 的向量维度（1536→1024），
漏掉了 wiki_pages.embedding，导致使用 DashScope text-embedding-v4（1024维）时
写入 wiki_pages 报 "expected 1536 dimensions, not 1024" 错误，
Celery 任务因此重试失败，文献一直停留在"处理中"状态。

Revision ID: f9c3d2e1a4b5
Revises: e2f4a8b6c0d1
Create Date: 2026-07-15
"""

from alembic import op

# revision identifiers
revision = "f9c3d2e1a4b5"
down_revision = "e2f4a8b6c0d1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # wiki_pages.embedding: 1536 → 1024，与 document_chunks 保持一致
    op.execute("ALTER TABLE wiki_pages ALTER COLUMN embedding TYPE vector(1024)")


def downgrade() -> None:
    op.execute("ALTER TABLE wiki_pages ALTER COLUMN embedding TYPE vector(1536)")
