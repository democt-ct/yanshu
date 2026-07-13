"""change embedding dimension to 1024

Revision ID: b8ae1e4fbf6a
Revises: 8a3c2d1e5f6b
Create Date: 2026-07-02 02:04:26.934329

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b8ae1e4fbf6a'
down_revision = '8a3c2d1e5f6b'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # pgvector Vector 类型维度变更需要手动执行 ALTER COLUMN TYPE
    op.execute('ALTER TABLE document_chunks ALTER COLUMN embedding TYPE vector(1024)')


def downgrade() -> None:
    op.execute('ALTER TABLE document_chunks ALTER COLUMN embedding TYPE vector(1536)')
