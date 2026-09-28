"""qa_runs 增加 retrieval_degraded 检索降级标记

Revision ID: b7d8e9f0a1c2
Revises: e6f7a8b9c0d1
Create Date: 2026-09-28

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b7d8e9f0a1c2"
down_revision: Union[str, None] = "e6f7a8b9c0d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "qa_runs",
        sa.Column(
            "retrieval_degraded",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("qa_runs", "retrieval_degraded")
