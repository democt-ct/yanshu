"""merge wiki and recommended_papers branches

Revision ID: 59ea1777b89e
Revises: 1a2b3c4d5e6f, a3b7c9d1e5f2
Create Date: 2026-07-09 17:42:43.386932

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '59ea1777b89e'
down_revision = ('1a2b3c4d5e6f', 'a3b7c9d1e5f2')
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
