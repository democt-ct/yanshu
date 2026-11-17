"""文献级共享模型：owner 把单篇文献共享给 grantee（只读）。"""

from sqlalchemy import Column, ForeignKey, UniqueConstraint
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class DocumentShare(BaseModel):
    """单篇文献共享关系。

    owner 勾选若干文献共享给 grantee：grantee 在列表/检索/精读里实时看到
    这些文献（只读，不能删除/编辑/导出）。按篇授权避免整库共享把不同领域
    的文献一起带过去；关系单向、可随时撤销。
    """

    __tablename__ = "document_shares"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "grantee_user_id", name="uq_document_shares_pair"
        ),
    )

    document_id = Column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    grantee_user_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )

    document = relationship("Document", backref="shares")
    grantee = relationship(
        "User", foreign_keys=[grantee_user_id], backref="document_shares_received"
    )
