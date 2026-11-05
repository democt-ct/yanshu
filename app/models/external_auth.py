"""外部来源登录态模型（批次 6a-2）。

用户在自己的浏览器会话里完成 X-MOL 登录后，服务端导出 Playwright
`storage_state`（cookie + localStorage），用 SECRET_KEY 派生的密钥加密后存这里。
一个用户对一个来源只有一条记录；解绑即删行。

注意：这里只存"已经登录"的凭证密文，不存账号密码；解密入口仅在服务端检索时使用。
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import BaseModel


class UserExternalAuth(BaseModel):
    """用户与外部学术来源（当前为 X-MOL）的登录态绑定。"""

    __tablename__ = "user_external_auth"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
    )
    # xmol；后续如接入其他来源按同一张表扩展
    source: Mapped[str] = mapped_column(String(32))
    # Fernet 密文（JSON 序列化后的 storage_state），不落明文
    storage_state_enc: Mapped[str] = mapped_column(Text)
    # active | expired（失效检测在 6a-3 接入）
    status: Mapped[str] = mapped_column(String(20), default="active")
    bound_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id", "source", name="uq_user_external_auth_user_source"
        ),
    )

    def __repr__(self) -> str:
        return f"<UserExternalAuth {self.source} {self.status}>"
