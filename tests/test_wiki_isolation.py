"""Wiki 检索的个人隔离回归测试。

WikiPage 现在自带 user_id（来源文档 owner）；检索必须按页面 owner 过滤，
不能再用 document_id join——否则笔记/消息沉淀的 analysis 页（document_id 为空）
会被静默排除，而历史共享页也可能跨用户可见。
"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from app.services import rag_service


def _db_with_empty_rows() -> AsyncMock:
    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    db.execute.return_value = result
    return db


def _sql(call) -> str:
    return str(call.args[0])


async def test_wiki_retrieval_filters_by_page_owner():
    db = _db_with_empty_rows()
    user_id = uuid4()
    with patch.object(rag_service, "embed_text", AsyncMock(return_value=[0.1] * 8)):
        await rag_service.retrieve_wiki_pages(
            db,
            "目标检测的创新点",
            user_id=user_id,
            research_direction="object_detection",
        )

    # 向量检索与关键词回退两条路径都必须带 owner 过滤
    assert db.execute.await_count >= 1
    for call in db.execute.await_args_list:
        sql = _sql(call)
        assert "wiki_pages.user_id = :" in sql
        # 不再依赖来源文档 join，保证无 document_id 的 analysis 页也能检索
        assert "JOIN documents" not in sql.upper()


async def test_wiki_retrieval_without_user_keeps_unfiltered():
    db = _db_with_empty_rows()
    with patch.object(rag_service, "embed_text", AsyncMock(return_value=[0.1] * 8)):
        await rag_service.retrieve_wiki_pages(db, "目标检测", user_id=None)

    for call in db.execute.await_args_list:
        assert "wiki_pages.user_id = :" not in _sql(call)
