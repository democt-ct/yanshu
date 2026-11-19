"""会话与消息服务。"""

from typing import Any
from uuid import UUID

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation
from app.models.message import Message


async def create_conversation(
    db: AsyncSession,
    user_id: UUID,
    title: str | None = None,
    document_ids: list[UUID] | None = None,
) -> Conversation:
    """创建新会话。"""
    conversation = Conversation(
        user_id=user_id,
        title=title or "新对话",
        document_ids=list(document_ids) if document_ids else [],
    )
    db.add(conversation)
    await db.commit()
    await db.refresh(conversation)
    return conversation


async def get_conversation(
    db: AsyncSession,
    conversation_id: UUID,
    user_id: UUID,
) -> Conversation | None:
    """获取指定用户的会话，同时校验所有权。"""
    result = await db.execute(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def list_conversations(
    db: AsyncSession,
    user_id: UUID,
    limit: int = 100,
    exclude_modes: list[str] | None = None,
) -> list[Conversation]:
    """列出用户的最近会话。

    Args:
        exclude_modes: 需要排除的会话类型（如洞察会话不进聊天侧边栏）。
    """
    stmt = select(Conversation).where(Conversation.user_id == user_id)
    if exclude_modes:
        stmt = stmt.where(Conversation.mode.notin_(exclude_modes))
    result = await db.execute(
        stmt.order_by(Conversation.updated_at.desc()).limit(limit)
    )
    return list(result.scalars().all())



async def delete_conversation(
    db: AsyncSession,
    conversation_id: UUID,
    user_id: UUID,
) -> bool:
    """删除指定会话，级联删除其消息。返回是否成功删除。"""
    result = await db.execute(
        delete(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
    )
    await db.commit()
    return result.rowcount > 0


async def add_message(
    db: AsyncSession,
    conversation_id: UUID,
    role: str,
    content: str,
    citations: list[dict[str, Any]] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    request_id: str | None = None,
    meta: dict[str, Any] | None = None,
) -> Message:
    """向会话添加一条消息。request_id 关联问答观测；meta 存研究过程等附加数据。"""
    message = Message(
        conversation_id=conversation_id,
        role=role,
        content=content,
        citations=list(citations) if citations else [],
        attachments=list(attachments) if attachments else [],
        request_id=request_id,
        meta=dict(meta) if meta else {},
    )
    db.add(message)
    await db.commit()
    await db.refresh(message)
    return message


async def set_conversation_mode(
    db: AsyncSession,
    conversation_id: UUID,
    mode: str,
) -> None:
    """标记会话类型（chat / deep_research），供历史列表区分展示。"""
    conversation = await db.get(Conversation, conversation_id)
    if conversation is None or conversation.mode == mode:
        return
    conversation.mode = mode
    await db.commit()


async def get_messages(
    db: AsyncSession,
    conversation_id: UUID,
    user_id: UUID,
    limit: int = 100,
    offset: int = 0,
) -> list[Message]:
    """获取会话中的消息，并校验会话所有权。

    Args:
        db: 数据库会话
        conversation_id: 会话 ID
        user_id: 用户 ID（用于校验所有权）
        limit: 最大返回条数，默认 100
        offset: 偏移量，默认 0

    Returns:
        消息列表
    """
    conversation = await get_conversation(db, conversation_id, user_id)
    if conversation is None:
        return []
    # 重新生成后旧答案会被标记 meta.superseded=true：默认不再返回给界面/上下文，
    # 但记录仍留在库里（审计痕迹），需要时可直接查库。
    superseded_flag = Message.meta.op("->>")("superseded")
    result = await db.execute(
        select(Message)
        .where(
            Message.conversation_id == conversation_id,
            or_(superseded_flag.is_(None), superseded_flag != "true"),
        )
        .order_by(Message.created_at.asc())
        .offset(offset)
        .limit(limit)
    )
    return list(result.scalars().all())


async def supersede_last_assistant_message(
    db: AsyncSession,
    conversation_id: UUID,
    user_id: UUID,
) -> UUID | None:
    """把会话里最后一条助手回答标记为已废弃（重新生成时用）。

    只改 meta 不动内容：旧答案与引用仍可查（审计痕迹），但读取接口不再返回，
    后续生成的历史上下文也不会带上被替换的那一版。
    """
    messages = await get_messages(db, conversation_id, user_id)
    for message in reversed(messages):
        if message.role != "assistant":
            continue
        message.meta = {**(message.meta or {}), "superseded": True}
        await db.commit()
        return message.id
    return None
