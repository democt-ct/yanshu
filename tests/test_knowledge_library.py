"""知识库分组服务测试：建库校验、归置文献、删库语义。"""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.services import library_service


@pytest.mark.asyncio
async def test_create_library_rejects_blank_name():
    db = MagicMock()
    with pytest.raises(library_service.LibraryError):
        await library_service.create_library(db, uuid4(), "   ")
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_library_rejects_duplicate_name():
    db = MagicMock()
    db.scalar = AsyncMock(return_value=uuid4())  # 已存在同名库
    with pytest.raises(library_service.LibraryError):
        await library_service.create_library(db, uuid4(), "目标检测")
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_library_ok():
    db = MagicMock()
    db.scalar = AsyncMock(return_value=None)
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    library = await library_service.create_library(db, uuid4(), " 目标检测 ", "PCB")
    assert library.name == "目标检测"
    db.add.assert_called_once()


@pytest.mark.asyncio
async def test_assign_documents_rejects_foreign_library():
    """不能把文献移进别人的库。"""
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=result)
    with pytest.raises(library_service.LibraryError):
        await library_service.assign_documents(db, uuid4(), [uuid4()], uuid4())


@pytest.mark.asyncio
async def test_assign_documents_moves_owned_documents():
    db = MagicMock()
    lib = MagicMock()
    lib.id = uuid4()
    lib_result = MagicMock()
    lib_result.scalar_one_or_none.return_value = lib
    doc = MagicMock()
    doc.library_id = None
    docs_result = MagicMock()
    docs_result.scalars.return_value.all.return_value = [doc]
    db.execute = AsyncMock(side_effect=[lib_result, docs_result])
    db.commit = AsyncMock()

    moved = await library_service.assign_documents(db, uuid4(), [uuid4()], lib.id)
    assert moved == 1
    assert doc.library_id == lib.id
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_count_documents_by_library_maps_none_to_unclassified():
    db = MagicMock()
    lib_id = uuid4()
    result = MagicMock()
    result.all.return_value = [(lib_id, 9), (None, 2)]
    db.execute = AsyncMock(return_value=result)
    counts = await library_service.count_documents_by_library(db, uuid4())
    assert counts[lib_id] == 9
    assert counts[None] == 2


@pytest.mark.asyncio
async def test_delete_library_returns_false_when_not_owned():
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=result)
    assert await library_service.delete_library(db, uuid4(), uuid4()) is False
