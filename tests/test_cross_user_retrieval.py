"""跨用户检索隔离回归：前端传入 document_ids 时也必须按 owner 过滤。

个人知识库模式下，文档详情/工作台会暴露文献 UUID；如果检索层只信
document_ids 而不校验归属，任何登录用户都能用别人的文献 ID 读出分块正文。
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from app.services import rag_service


def _db_with_empty_rows() -> AsyncMock:
    db = AsyncMock()
    result = MagicMock()
    result.all.return_value = []
    result.scalars.return_value.all.return_value = []
    db.execute.return_value = result
    return db


def _sql(call) -> str:
    return str(call.args[0])


async def test_vector_retrieval_with_document_ids_filters_owner():
    db = _db_with_empty_rows()
    user_id = uuid4()
    with patch.object(rag_service, "embed_text", AsyncMock(return_value=[0.1] * 8)):
        await rag_service.retrieve_chunks(
            db,
            "目标检测的创新点",
            document_ids=[uuid4()],
            user_id=user_id,
        )

    assert db.execute.await_count >= 1
    for call in db.execute.await_args_list:
        assert "documents.user_id" in _sql(call)


async def test_keyword_retrieval_with_document_ids_filters_owner():
    db = _db_with_empty_rows()
    user_id = uuid4()
    await rag_service.retrieve_chunks_keyword(
        db,
        "transformer defect detection",
        document_ids=[uuid4()],
        user_id=user_id,
    )

    assert db.execute.await_count >= 1
    for call in db.execute.await_args_list:
        assert "documents.user_id" in _sql(call)


async def test_vector_retrieval_without_document_ids_keeps_personal_scope():
    db = _db_with_empty_rows()
    user_id = uuid4()
    with patch.object(rag_service, "embed_text", AsyncMock(return_value=[0.1] * 8)):
        await rag_service.retrieve_chunks(db, "目标检测", user_id=user_id)

    for call in db.execute.await_args_list:
        assert "documents.user_id" in _sql(call)
