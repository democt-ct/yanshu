"""检索块类型过滤（kind）单元测试：默认排除参考文献、按类型精检索。"""

from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.models.document_chunk import DocumentChunk
from app.services.rag_service import _chunk_kind_clause


def _render(clause) -> str:
    stmt = select(DocumentChunk).where(clause)
    return str(
        stmt.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


class TestChunkKindClause:
    def test_exclude_ref_by_default(self):
        sql = _render(_chunk_kind_clause(None, True))
        # JSONB 的 kind 字段
        assert "->> 'kind'" in sql
        assert "'ref'" in sql
        # 老数据无 kind → NULL，按非 ref 保留
        assert "IS NULL" in sql

    def test_kind_whitelist(self):
        sql = _render(_chunk_kind_clause(["table", "figure"], True))
        assert "table" in sql
        assert "figure" in sql

    def test_no_filter_returns_none(self):
        assert _chunk_kind_clause(None, False) is None
