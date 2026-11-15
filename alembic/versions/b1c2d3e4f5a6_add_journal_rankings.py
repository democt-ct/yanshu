"""add journal_rankings (CAS zone + JCR)

Revision ID: b1c2d3e4f5a6
Revises: f5a6b7c8d9e1
Create Date: 2026-11-15 10:00:00.000000

期刊分区表：中科院分区升级版（大类/小类、Top）+ JCR（Q1-Q4、影响因子），
用于推荐默认只推一二区与论文卡片展示。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "b1c2d3e4f5a6"
down_revision: str | None = "f5a6b7c8d9e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "journal_rankings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(length=400), nullable=False),
        sa.Column("name_norm", sa.String(length=400), nullable=False),
        sa.Column("issn", sa.String(length=20), nullable=True),
        sa.Column("eissn", sa.String(length=20), nullable=True),
        sa.Column("wos_index", sa.String(length=20), nullable=True),
        sa.Column("category_major", sa.String(length=100), nullable=True),
        sa.Column("cas_zone", sa.Integer(), nullable=True),
        sa.Column("cas_top", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "cas_minor",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("jcr_quartile", sa.String(length=5), nullable=True),
        sa.Column("impact_factor", sa.Float(), nullable=True),
        sa.Column("data_year", sa.Integer(), nullable=False, server_default="2025"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_journal_rankings_name", "journal_rankings", ["name"])
    op.create_index(
        "ix_journal_rankings_name_norm", "journal_rankings", ["name_norm"], unique=True
    )
    op.create_index("ix_journal_rankings_issn", "journal_rankings", ["issn"])
    op.create_index("ix_journal_rankings_cas_zone", "journal_rankings", ["cas_zone"])


def downgrade() -> None:
    op.drop_index("ix_journal_rankings_cas_zone", table_name="journal_rankings")
    op.drop_index("ix_journal_rankings_issn", table_name="journal_rankings")
    op.drop_index("ix_journal_rankings_name_norm", table_name="journal_rankings")
    op.drop_index("ix_journal_rankings_name", table_name="journal_rankings")
    op.drop_table("journal_rankings")
