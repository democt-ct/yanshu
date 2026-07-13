"""文献分块模型。"""

from pgvector.sqlalchemy import Vector
from sqlalchemy import Column, ForeignKey, Integer, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from app.config import get_settings
from app.models.base import BaseModel

settings = get_settings()


class AsyncVector(Vector):
    """适配 asyncpg 的 Vector 类型。

    pgvector.sqlalchemy.Vector 的 bind_processor 默认将列表序列化为字符串，
    这在 asyncpg + 二进制 vector codec 下会导致类型转换失败。对于 asyncpg
    方言，直接传递原始列表，由已注册的 pgvector codec 完成二进制编码。
    """

    def bind_processor(self, dialect):
        # 通过检查 dialect 的类名来识别 asyncpg
        if "asyncpg" in dialect.__class__.__name__.lower():
            return None
        return super().bind_processor(dialect)


class DocumentChunk(BaseModel):
    """文献分块表，存储文本片段与向量。"""

    __tablename__ = "document_chunks"

    document_id = Column(
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    chunk_index = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    embedding = Column(AsyncVector(settings.embedding_dimension), nullable=False)
    chunk_metadata = Column(JSONB, nullable=False, default=dict)

    document = relationship("Document", backref="chunks")
