"""add structured document version and category metadata

Revision ID: d7e8f9a0b1c2
Revises: c6d7e8f9a0b1
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d7e8f9a0b1c2"
down_revision: str | None = "c6d7e8f9a0b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("doc_version", sa.String(length=40), nullable=True))
    op.add_column("documents", sa.Column("doc_category", sa.String(length=40), nullable=True))

    # 兼容未结构化版本曾写入 description 的 `[版本:x][类型:y]` 前缀。
    op.execute(
        r"""
        UPDATE documents
        SET doc_version = NULLIF(substring(description from '\[版本:([^\]]{1,40})\]'), ''),
            doc_category = NULLIF(substring(description from '\[类型:([^\]]{1,40})\]'), '')
        WHERE description LIKE '%[版本:%]%' OR description LIKE '%[类型:%]%'
        """
    )
    op.execute(
        r"""
        UPDATE documents
        SET description = NULLIF(
            btrim(regexp_replace(
                description,
                '^\s*(\[版本:[^\]]{0,40}\])?(\[类型:[^\]]{0,40}\])?\s*',
                ''
            )),
            ''
        )
        WHERE description ~ '^\s*(\[版本:|\[类型:)'
        """
    )


def downgrade() -> None:
    op.drop_column("documents", "doc_category")
    op.drop_column("documents", "doc_version")
