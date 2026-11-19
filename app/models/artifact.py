"""生成产物登记表。

沙箱产物此前只落盘（uploads/sandbox/<user>/<run>/），数据库没有记录：
模型无法"找到上次生成的 PPT"，删会话也不会清理文件。本表把产物与
用户/会话/请求关联起来，供 list_artifacts、read_artifact 和删除会话
级联清理使用。
"""

from sqlalchemy import BigInteger, Column, ForeignKey, Index, String

from app.models.base import BaseModel


class Artifact(BaseModel):
    """一次沙箱执行产出的文件（pptx/docx/xlsx/pdf/图片/文本等）。"""

    __tablename__ = "artifacts"

    user_id = Column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # 会话删除时登记随之删除；/agent/run 等非会话入口允许为空
    conversation_id = Column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    # 生成它的助手消息：消息删除时置空（文件生命周期随会话，不随单条消息）
    message_id = Column(
        ForeignKey("messages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # 本次聊天请求 ID：消息落库后用于回填 message_id（工具执行时消息还没创建）
    request_id = Column(String(64), nullable=True, index=True)
    filename = Column(String(255), nullable=False)
    artifact_type = Column(String(20), nullable=False)
    size_bytes = Column(BigInteger, nullable=False, default=0)
    # 下载地址（/agent/artifacts/<user>/<run>/<file>）
    url = Column(String(500), nullable=False)
    # 相对 upload_dir 的落盘路径：删会话/过期清理据此删文件
    storage_path = Column(String(500), nullable=False)
    run_id = Column(String(64), nullable=True)

    __table_args__ = (
        Index("ix_artifacts_user_conversation", "user_id", "conversation_id"),
    )
