"""文献库共享服务：库级实时共享的授权与查询。

共享语义：owner 把「整个文献库」实时共享给 grantee（只读、单向、可撤销）。
grantee 在列表/检索/精读里立刻看到 owner 名下全部非临时文献，
owner 后续新增的文献也自动可见（查询时按关系表实时判断，不复制数据）。
"""

import logging
from uuid import UUID

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.library_share import LibraryShare
from app.models.user import User

logger = logging.getLogger(__name__)


async def list_granted_shares(
    db: AsyncSession, owner_user_id: UUID
) -> list[LibraryShare]:
    """列出我共享出去的授权（含 grantee 信息，用于管理页展示）。"""
    result = await db.execute(
        select(LibraryShare)
        .where(LibraryShare.owner_user_id == owner_user_id)
        .options(selectinload(LibraryShare.grantee))
        .order_by(LibraryShare.created_at.desc())
    )
    return list(result.scalars().all())


async def list_received_shares(
    db: AsyncSession, grantee_user_id: UUID
) -> list[LibraryShare]:
    """列出别人共享给我的库（含 owner 信息）。"""
    result = await db.execute(
        select(LibraryShare)
        .where(LibraryShare.grantee_user_id == grantee_user_id)
        .options(selectinload(LibraryShare.owner))
        .order_by(LibraryShare.created_at.desc())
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


async def grant_share(
    db: AsyncSession, owner_user_id: UUID, grantee_user_id: UUID
) -> bool:
    """授权共享（幂等）：已存在则直接返回 True。不允许共享给自己。"""
    if owner_user_id == grantee_user_id:
        return False
    existing = await db.scalar(
        select(LibraryShare.id).where(
            LibraryShare.owner_user_id == owner_user_id,
            LibraryShare.grantee_user_id == grantee_user_id,
        )
    )
    if existing is not None:
        return True
    db.add(LibraryShare(owner_user_id=owner_user_id, grantee_user_id=grantee_user_id))
    await db.commit()
    logger.info("library share granted: owner=%s grantee=%s", owner_user_id, grantee_user_id)
    return True


async def revoke_share(
    db: AsyncSession, owner_user_id: UUID, grantee_user_id: UUID
) -> bool:
    """撤销共享（幂等）：不存在也返回 True。"""
    result = await db.execute(
        sa_delete(LibraryShare).where(
            LibraryShare.owner_user_id == owner_user_id,
            LibraryShare.grantee_user_id == grantee_user_id,
        )
    )
    await db.commit()
    if result.rowcount:
        logger.info(
            "library share revoked: owner=%s grantee=%s", owner_user_id, grantee_user_id
        )
    return True
