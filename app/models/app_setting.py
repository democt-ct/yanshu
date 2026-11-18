"""全局键值设置（运行时可变配置的持久化层）。

为什么独立一张 KV 表：模型档案的"生效指针"这类运行时设置，
改 `.env` 要重建容器，放 Redis 重启会丢——只有落库才能既持久又免重启。
表刻意保持极简（key 主键 + value + 更新人/时间），后续其他运行时设置可复用，
不要把复杂业务状态塞进来。
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AppSetting(Base):
    """一条全局设置：key 唯一，value 为字符串。"""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )
