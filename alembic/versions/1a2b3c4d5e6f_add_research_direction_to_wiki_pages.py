"""add research_direction to wiki_pages

Revision ID: 1a2b3c4d5e6f
Revises: f1a2b3c4d5e6
Create Date: 2026-07-09 15:00:00.000000

"""

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '1a2b3c4d5e6f'
down_revision = 'f1a2b3c4d5e6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. 添加研究方向列，允许为空，便于后续回填
    op.add_column(
        'wiki_pages',
        sa.Column('research_direction', sa.String(length=50), nullable=True),
    )

    # 2. 根据来源文献的研究方向回填已有 wiki 页面
    op.execute(
        """
        UPDATE wiki_pages
        SET research_direction = documents.research_direction
        FROM documents
        WHERE wiki_pages.document_id = documents.id
        """
    )

    # 3. 对没有关联文献的页面（理论上不应出现，防御性处理）赋予默认方向
    op.execute(
        """
        UPDATE wiki_pages
        SET research_direction = 'object_detection'
        WHERE research_direction IS NULL
        """
    )

    # 4. 设置为非空并建立索引
    op.alter_column(
        'wiki_pages',
        'research_direction',
        existing_type=sa.String(length=50),
        nullable=False,
        server_default=sa.text("'object_detection'"),
    )
    op.create_index(
        op.f('ix_wiki_pages_research_direction'),
        'wiki_pages',
        ['research_direction'],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_wiki_pages_research_direction'), table_name='wiki_pages')
    op.alter_column(
        'wiki_pages',
        'research_direction',
        existing_type=sa.String(length=50),
        nullable=True,
        server_default=None,
    )
    op.drop_column('wiki_pages', 'research_direction')
