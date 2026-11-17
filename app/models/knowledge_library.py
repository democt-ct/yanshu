"""文献库分组模型：按领域/类型把文献分到不同的库。"""

from sqlalchemy import Column, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class KnowledgeLibrary(BaseModel):
    """知识库分组（同一用户下按领域划分）。

    例：目标检测库、Agent 工程库。文献通过 documents.library_id 归属；
    未归属的文献显示为「未分类」。删除库时文献回到未分类（FK SET NULL），
    不会连带删除文献。
    """

    __tablename__ = "knowledge_libraries"
    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_knowledge_libraries_user_name"),
    )

    user_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name = Column(String(100), nullable=False)
    description = Column(Text, nullable=True)

    user = relationship("User", backref="knowledge_libraries")
