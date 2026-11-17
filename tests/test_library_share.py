"""文献共享：可见性闸门、按篇授权服务与只读权限测试。"""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.models.document import Document
from app.services import document_service, share_service


def test_gate_clause_includes_document_shares():
    """可见性闸门必须是「本人 OR 被按篇共享」的 OR 结构。"""
    clause = document_service.visibility_gate_clause(None, uuid4())
    sql = str(clause.compile())
    assert "document_shares" in sql
    assert " OR " in sql.upper()


@pytest.mark.asyncio
async def test_grant_documents_rejects_self():
    """不能把文献共享给自己。"""
    db = MagicMock()
    uid = uuid4()
    assert await share_service.grant_documents(db, uid, uid, [uuid4()]) == 0
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_grant_documents_filters_owned_and_skips_existing():
    """只接受本人文献；已共享的跳过（幂等）。"""
    db = MagicMock()
    doc_id = uuid4()
    owned_result = MagicMock()
    owned_result.scalars.return_value.all.return_value = [doc_id]
    existing_result = MagicMock()
    existing_result.scalars.return_value.all.return_value = [doc_id]  # 已存在
    db.execute = AsyncMock(side_effect=[owned_result, existing_result])
    db.add = MagicMock()
    db.commit = AsyncMock()

    added = await share_service.grant_documents(db, uuid4(), uuid4(), [doc_id])
    assert added == 0
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_grant_documents_adds_missing():
    """未共享过的文献会新增授权。"""
    db = MagicMock()
    doc_id = uuid4()
    owned_result = MagicMock()
    owned_result.scalars.return_value.all.return_value = [doc_id]
    existing_result = MagicMock()
    existing_result.scalars.return_value.all.return_value = []
    db.execute = AsyncMock(side_effect=[owned_result, existing_result])
    db.add = MagicMock()
    db.commit = AsyncMock()

    added = await share_service.grant_documents(db, uuid4(), uuid4(), [doc_id])
    assert added == 1
    db.add.assert_called_once()


@pytest.mark.asyncio
async def test_grant_documents_ignores_foreign_documents():
    """他人文献 ID 不会被授权（越权防线）。"""
    db = MagicMock()
    owned_result = MagicMock()
    owned_result.scalars.return_value.all.return_value = []  # 无本人文献命中
    db.execute = AsyncMock(return_value=owned_result)
    db.add = MagicMock()
    db.commit = AsyncMock()

    added = await share_service.grant_documents(db, uuid4(), uuid4(), [uuid4()])
    assert added == 0
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_revoke_documents_is_idempotent():
    db = MagicMock()
    result = MagicMock()
    result.rowcount = 0
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    assert await share_service.revoke_documents(db, uuid4(), uuid4(), [uuid4()]) == 0


@pytest.mark.asyncio
async def test_get_document_by_id_allows_shared_read():
    """被按篇共享的非临时文献：允许读取。"""
    db = MagicMock()
    document = MagicMock(spec=Document)
    document.user_id = uuid4()
    document.is_temporary = False
    result = MagicMock()
    result.scalar_one_or_none.return_value = document
    db.execute = AsyncMock(return_value=result)
    db.scalar = AsyncMock(return_value=uuid4())  # 存在共享关系

    got = await document_service.get_document_by_id(
        db, uuid4(), user_id=uuid4(), role="user"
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
