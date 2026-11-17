"""文献共享服务：按篇共享的授权与查询。

共享语义：owner 勾选具体文献共享给 grantee（只读、单向、可撤销）。
按篇授权而不是整库共享——避免把不同领域的文献一起带给对方（跨领域污染）。
grantee 在列表/检索/精读里立刻看到被共享的文献，不复制数据。
"""

import logging
from uuid import UUID

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.document import Document
from app.models.document_share import DocumentShare
from app.models.user import User

logger = logging.getLogger(__name__)


async def list_my_documents(db: AsyncSession, owner_user_id: UUID) -> list[Document]:
    """我库里可共享的文献（非临时，按创建时间倒序）。"""
    result = await db.execute(
        select(Document)
        .where(
            Document.user_id == owner_user_id,
            Document.is_temporary.is_(False),
        )
        .order_by(Document.created_at.desc())
    )
    return list(result.scalars().all())


async def list_granted_shares(
    db: AsyncSession, owner_user_id: UUID
) -> list[DocumentShare]:
    """我共享出去的授权（含文献与 grantee，用于管理页展示）。"""
    result = await db.execute(
        select(DocumentShare)
        .join(Document, Document.id == DocumentShare.document_id)
        .where(Document.user_id == owner_user_id)
        .options(
            selectinload(DocumentShare.document),
            selectinload(DocumentShare.grantee),
        )
        .order_by(DocumentShare.created_at.desc())
    )
    return list(result.scalars().all())


async def list_received_shares(
    db: AsyncSession, grantee_user_id: UUID
) -> list[DocumentShare]:
    """别人共享给我的文献（含文献信息）。"""
    result = await db.execute(
        select(DocumentShare)
        .where(DocumentShare.grantee_user_id == grantee_user_id)
        .options(selectinload(DocumentShare.document).selectinload(Document.user))
        .order_by(DocumentShare.created_at.desc())
    )
    return list(result.scalars().all())


async def list_share_candidates(db: AsyncSession, owner_user_id: UUID) -> list[User]:
    """可授权的用户列表：除自己以外的全部启用用户。"""
    result = await db.execute(
        select(User)
        .where(User.id != owner_user_id, User.is_active.is_(True))
        .order_by(User.created_at)
    )
    return list(result.scalars().all())


async def grant_documents(
    db: AsyncSession,
    owner_user_id: UUID,
    grantee_user_id: UUID,
    document_ids: list[UUID],
) -> int:
    """把若干篇本人文献共享给 grantee（幂等），返回新增条数。

    只接受本人非临时文献：前端传来的 document_ids 必须按 owner 过滤，
    否则等于允许拿别人的文献 ID 去授权（越权）。
    """
    if not document_ids or owner_user_id == grantee_user_id:
        return 0

    owned = list(
        (
            await db.execute(
                select(Document.id).where(
                    Document.id.in_(document_ids),
                    Document.user_id == owner_user_id,
                    Document.is_temporary.is_(False),
                )
            )
        )
        .scalars()
        .all()
    )
    if not owned:
        return 0

    existing = set(
        (
            await db.execute(
                select(DocumentShare.document_id).where(
                    DocumentShare.grantee_user_id == grantee_user_id,
                    DocumentShare.document_id.in_(owned),
                )
            )
        )
        .scalars()
        .all()
    )

    added = 0
    for doc_id in owned:
        if doc_id in existing:
            continue
        db.add(DocumentShare(document_id=doc_id, grantee_user_id=grantee_user_id))
        added += 1
    await db.commit()
    if added:
        logger.info(
            "document shares granted: owner=%s grantee=%s added=%s",
            owner_user_id,
            grantee_user_id,
            added,
        )
    return added


async def revoke_documents(
    db: AsyncSession,
    owner_user_id: UUID,
    grantee_user_id: UUID,
    document_ids: list[UUID] | None = None,
) -> int:
    """撤销共享（幂等）：给 document_ids 时只撤销这些篇，否则撤销该 grantee 的全部。

    只允许撤销本人文献的授权（join documents 校验 owner）。
    """
    stmt = sa_delete(DocumentShare).where(
        DocumentShare.grantee_user_id == grantee_user_id,
        DocumentShare.document_id.in_(
            select(Document.id).where(Document.user_id == owner_user_id)
        ),
    )
    if document_ids:
        stmt = stmt.where(DocumentShare.document_id.in_(document_ids))
    result = await db.execute(stmt)
    await db.commit()
    removed = result.rowcount or 0
    if removed:
        logger.info(
            "document shares revoked: owner=%s grantee=%s removed=%s",
            owner_user_id,
            grantee_user_id,
            removed,
        )
    return removed
