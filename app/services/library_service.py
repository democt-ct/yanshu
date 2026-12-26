"""知识库分组服务：按领域建库、归置文献、删除库。"""

import logging
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document
from app.models.document_share import DocumentShare
from app.models.knowledge_library import KnowledgeLibrary

logger = logging.getLogger(__name__)


class LibraryError(Exception):
    """知识库操作失败（重名/不存在等）。"""


async def list_libraries(db: AsyncSession, user_id: UUID) -> list[KnowledgeLibrary]:
    """我建的库（按创建时间）。"""
    result = await db.execute(
        select(KnowledgeLibrary)
        .where(KnowledgeLibrary.user_id == user_id)
        .order_by(KnowledgeLibrary.created_at)
    )
    return list(result.scalars().all())


async def get_library(
    db: AsyncSession, library_id: UUID, user_id: UUID
) -> KnowledgeLibrary | None:
    """取本人的库；别人的库一律当不存在。"""
    result = await db.execute(
        select(KnowledgeLibrary).where(
            KnowledgeLibrary.id == library_id,
            KnowledgeLibrary.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def create_library(
    db: AsyncSession, user_id: UUID, name: str, description: str | None = None
) -> KnowledgeLibrary:
    """新建库；同名库直接报错（库名是用户级唯一）。"""
    clean = (name or "").strip()
    if not clean:
        raise LibraryError("库名不能为空")
    existing = await db.scalar(
        select(KnowledgeLibrary.id).where(
            KnowledgeLibrary.user_id == user_id, KnowledgeLibrary.name == clean
        )
    )
    if existing is not None:
        raise LibraryError("已存在同名库")
    library = KnowledgeLibrary(
        user_id=user_id, name=clean[:100], description=(description or "").strip() or None
    )
    db.add(library)
    await db.commit()
    await db.refresh(library)
    logger.info("knowledge library created: user=%s name=%s", user_id, clean)
    return library


async def delete_library(db: AsyncSession, library_id: UUID, user_id: UUID) -> bool:
    """删除库；库里文献回到未分类（FK SET NULL），不删文献。"""
    library = await get_library(db, library_id, user_id)
    if library is None:
        return False
    await db.delete(library)
    await db.commit()
    logger.info("knowledge library deleted: user=%s name=%s", user_id, library.name)
    return True


async def count_documents_by_library(
    db: AsyncSession, user_id: UUID
) -> dict[UUID | None, int]:
    """各库文献数（key=None 表示未分类），用于库管理页展示（仅本人文档）。"""
    result = await db.execute(
        select(Document.library_id, func.count(Document.id))
        .where(Document.user_id == user_id, Document.is_temporary.is_(False))
        .group_by(Document.library_id)
    )
    return {row[0]: row[1] for row in result.all()}


async def count_visible_documents_by_library(
    db: AsyncSession, viewer_user_id: UUID
) -> dict[UUID | None, int]:
    """知识库列表页左侧计数：本人文档 + 共享给我的可见文档，与 list_documents 口径完全一致。"""
    shared_doc_ids = select(DocumentShare.document_id).where(
        DocumentShare.grantee_user_id == viewer_user_id
    )
    result = await db.execute(
        select(Document.library_id, func.count(Document.id))
        .where(
            Document.is_temporary.is_(False),
            or_(
                Document.user_id == viewer_user_id,
                Document.id.in_(shared_doc_ids),
            ),
        )
        .group_by(Document.library_id)
    )
    return {row[0]: row[1] for row in result.all()}


async def assign_documents(
    db: AsyncSession,
    user_id: UUID,
    document_ids: list[UUID],
    library_id: UUID | None,
) -> int:
    """把本人文献移动到指定库（library_id=None 表示移回未分类）。"""
    if not document_ids:
        return 0
    if library_id is not None and await get_library(db, library_id, user_id) is None:
        raise LibraryError("库不存在或无权访问")
    result = await db.execute(
        select(Document).where(
            Document.id.in_(document_ids),
            Document.user_id == user_id,
            Document.is_temporary.is_(False),
        )
    )
    documents = list(result.scalars().all())
    for document in documents:
        document.library_id = library_id
    await db.commit()
    return len(documents)


async def list_visible_libraries(
    db: AsyncSession, viewer_user_id: UUID
) -> list[KnowledgeLibrary]:
    """列表页筛选用：我建的库 + 共享给我的文献所属的库。"""
    shared_doc_ids = select(DocumentShare.document_id).where(
        DocumentShare.grantee_user_id == viewer_user_id
    )
    result = await db.execute(
        select(KnowledgeLibrary)
        .join(Document, Document.library_id == KnowledgeLibrary.id)
        .where(
            or_(
                Document.user_id == viewer_user_id,
                Document.id.in_(shared_doc_ids),
            )
        )
        .distinct()
        .order_by(KnowledgeLibrary.name)
    )
    return list(result.scalars().all())
