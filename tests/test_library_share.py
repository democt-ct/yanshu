"""文献库共享：可见性闸门、授权服务与只读权限测试。"""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.models.document import Document
from app.services import document_service, share_service


def test_gate_clause_includes_shared_library():
    """可见性闸门必须是「本人 OR 被共享库」的 OR 结构。"""
    clause = document_service.visibility_gate_clause(None, uuid4())
    sql = str(clause.compile())
    assert "library_shares" in sql
    assert " OR " in sql.upper()


@pytest.mark.asyncio
async def test_grant_share_rejects_self():
    """不能把库共享给自己。"""
    db = MagicMock()
    uid = uuid4()
    assert await share_service.grant_share(db, uid, uid) is False
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_grant_share_is_idempotent():
    """重复授权不重复插入。"""
    db = MagicMock()
    db.scalar = AsyncMock(return_value=uuid4())  # 已存在
    db.add = MagicMock()
    db.commit = AsyncMock()
    assert await share_service.grant_share(db, uuid4(), uuid4()) is True
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_grant_share_inserts_when_missing():
    db = MagicMock()
    db.scalar = AsyncMock(return_value=None)
    db.add = MagicMock()
    db.commit = AsyncMock()
    assert await share_service.grant_share(db, uuid4(), uuid4()) is True
    db.add.assert_called_once()


@pytest.mark.asyncio
async def test_revoke_share_is_idempotent():
    db = MagicMock()
    result = MagicMock()
    result.rowcount = 0
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    assert await share_service.revoke_share(db, uuid4(), uuid4()) is True


@pytest.mark.asyncio
async def test_get_document_by_id_allows_shared_read():
    """被共享库里的非临时文献：允许读取。"""
    db = MagicMock()
    document = MagicMock(spec=Document)
    document.user_id = uuid4()
    document.is_temporary = False
    result = MagicMock()
    result.scalar_one_or_none.return_value = document
    db.execute = AsyncMock(return_value=result)
    db.scalar = AsyncMock(return_value=uuid4())  # 存在共享关系

    viewer_id = uuid4()
    got = await document_service.get_document_by_id(
        db, uuid4(), user_id=viewer_id, role="user"
    )
    assert got is document


@pytest.mark.asyncio
async def test_get_document_by_id_rejects_without_share():
    """没有共享关系：非本人文献一律不可读（跨用户泄露防线）。"""
    db = MagicMock()
    document = MagicMock(spec=Document)
    document.user_id = uuid4()
    document.is_temporary = False
    document.research_direction = None
    document.visibility = "personal"
    document.review_status = None
    result = MagicMock()
    result.scalar_one_or_none.return_value = document
    db.execute = AsyncMock(return_value=result)
    db.scalar = AsyncMock(return_value=None)  # 无共享

    got = await document_service.get_document_by_id(
        db, uuid4(), user_id=uuid4(), role="user"
    )
    assert got is None
