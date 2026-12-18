"""add scenario_id and manifest_hash to agent_runs

Revision ID: f2a3b4c5d6e7
Revises: e8f9a0b1c2d3
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f2a3b4c5d6e7"
down_revision: str | None = "e8f9a0b1c2d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agent_runs", sa.Column("scenario_id", sa.String(length=64), nullable=True))
    op.add_column("agent_runs", sa.Column("manifest_hash", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_runs", "manifest_hash")
    op.drop_column("agent_runs", "scenario_id")
