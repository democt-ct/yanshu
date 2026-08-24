"""add document doi and year metadata

Revision ID: c9e2f3a4b5d6
Revises: b7d1c2e3f4a5
Create Date: 2026-08-23 11:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c9e2f3a4b5d6"
down_revision: str | None = "b7d1c2e3f4a5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("year", sa.Integer(), nullable=True))
    op.add_column("documents", sa.Column("doi", sa.String(255), nullable=True))


def downgrade() -> None:
    op.drop_column("documents", "doi")
    op.drop_column("documents", "year")
