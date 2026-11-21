"""add custom_tools and mcp_servers

Revision ID: b5c6d7e8f9a0
Revises: a7b8c9d0e1f2
Create Date: 2026-11-20 10:00:00.000000

自定义工具与 MCP server（2026-11-20）：工作模式可扩展工具层的持久化。
管理员在设置页注册外部 HTTP 工具 / 远程 MCP server，智能体运行时动态注入。
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b5c6d7e8f9a0'
down_revision: str | None = 'a7b8c9d0e1f2'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns(created_by_fk: str) -> list[sa.Column]:
    return [
        sa.Column('id', UUID(as_uuid=True), primary_key=True),
        sa.Column('name', sa.String(80), nullable=False, unique=True),
        sa.Column('label', sa.String(120), nullable=False, server_default=''),
        sa.Column('description', sa.Text(), nullable=False, server_default=''),
        sa.Column('endpoint_url', sa.String(1000), nullable=False),
        sa.Column('headers', JSONB, nullable=False, server_default='{}'),
        sa.Column('enabled', sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column('timeout_s', sa.Integer, nullable=False, server_default='30'),
        sa.Column(
            'created_by',
            UUID(as_uuid=True),
            sa.ForeignKey(created_by_fk, ondelete='SET NULL'),
            nullable=True,
        ),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            'updated_at',
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    ]


def upgrade() -> None:
    op.create_table('custom_tools', *_columns('users.id'))
    # HTTP 工具独有：请求方法与参数 JSON Schema
    op.add_column(
        'custom_tools',
        sa.Column('method', sa.String(10), nullable=False, server_default='POST'),
    )
    op.add_column(
        'custom_tools',
        sa.Column('parameters_schema', JSONB, nullable=False, server_default='{}'),
    )
    op.create_table('mcp_servers', *_columns('users.id'))
    # MCP server 独有：调用超时上限更高
    op.alter_column(
        'mcp_servers', 'timeout_s', existing_type=sa.Integer(), server_default='60'
    )


def downgrade() -> None:
    op.drop_table('mcp_servers')
    op.drop_table('custom_tools')
