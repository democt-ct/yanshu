"""文献库共享模型：owner 把整个文献库实时共享给 grantee（只读）。"""

from sqlalchemy import Column, ForeignKey, UniqueConstraint
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class LibraryShare(BaseModel):
    """文献库共享关系。

    owner 把「整个文献库」共享给 grantee：grantee 在文献列表、检索与精读里
    实时看到 owner 名下全部非临时文献（只读，不能删除/编辑/导出）。
    关系单向、可随时撤销；grantee 不能再转发。
    """

    __tablename__ = "library_shares"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "grantee_user_id", name="uq_library_shares_pair"),
    )

    owner_user_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    grantee_user_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )

    owner = relationship(
        "User", foreign_keys=[owner_user_id], backref="library_shares_granted"
    )
    grantee = relationship(
        "User", foreign_keys=[grantee_user_id], backref="library_shares_received"
    )
