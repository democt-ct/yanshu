"""自定义工具与 MCP server（2026-11-20）：工作模式的可扩展工具层。

管理员在设置页注册外部 HTTP 工具或远程 MCP server，智能体运行时动态
合成 ToolSpec 注入注册表——不改代码即可扩展智能体能力（平台化）。

设计要点：
- name 全局唯一且做前缀（custom_/mcp_），避免与内置工具冲突；
- headers 里可能存鉴权令牌：接口响应永远脱敏，只有调用时用原文；
- MCP server 只存连接信息，工具列表在连接时动态发现（不落库缓存，
  每次 agent 请求刷新一次 schema）。
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class CustomTool(Base):
    """一条自定义 HTTP 工具：管理员配置的外部接口，智能体可调用。"""

    __tablename__ = "custom_tools"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # 注册名（智能体可见）：custom_<slug>，全局唯一
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    endpoint_url: Mapped[str] = mapped_column(String(1000), nullable=False)
    method: Mapped[str] = mapped_column(String(10), nullable=False, default="POST")
    # 请求头（含鉴权）：JSON 对象，键值均为字符串；接口响应脱敏 value
    headers: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # 参数 JSON Schema（透传给模型的 function calling 定义）
    parameters_schema: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    timeout_s: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    # 归属（2026-11-20 账号绑定）：NULL=管理员装的全局工具（全员可见）；
    # 非 NULL=个人工具，只注入该用户的智能体——普通用户可自由接入自己的工具。
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class McpServer(Base):
    """一条远程 MCP server 配置：Streamable HTTP / SSE 端点。"""

    __tablename__ = "mcp_servers"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    endpoint_url: Mapped[str] = mapped_column(String(1000), nullable=False)
    # 请求头（鉴权）：JSON 对象
    headers: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    timeout_s: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
