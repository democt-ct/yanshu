"""unify roles and optional research direction

Revision ID: f0a1b2c3d4e5
Revises: e9f0a1b2c3d4
Create Date: 2026-11-13 20:30:00.000000

A期（角色统一/方向可选）：
1) users.role：student/teacher 统一为 user（admin 保留）；
2) documents / wiki_pages 的 research_direction 改为可空（不选方向也能用）。
"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = 'f0a1b2c3d4e5'
down_revision: str | None = 'e9f0a1b2c3d4'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE users SET role = 'user' WHERE role IN ('student', 'teacher')")
    op.alter_column(
        'documents', 'research_direction',
        existing_type=sa.String(length=50), nullable=True,
    )
    op.alter_column(
        'wiki_pages', 'research_direction',
        existing_type=sa.String(length=50), nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        'documents', 'research_direction',
        existing_type=sa.String(length=50), nullable=False,
    )
    op.alter_column(
        'wiki_pages', 'research_direction',
        existing_type=sa.String(length=50), nullable=False,
    )
