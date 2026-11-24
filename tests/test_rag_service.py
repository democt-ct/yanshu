"""RAG 服务单元测试（无需数据库）."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from app.services.rag_service import (
    LLMStreamError,
    _format_general_web_context,
    _format_local_context,
    _format_web_context,
    _limit_context_text,
    _paper_url,
    _rank_fused_context,
    _safe_url,
    _stream_llm_with_retry,
    build_citations_list,
    retrieve_chunks,
    retrieve_chunks_keyword,
    retrieve_context,
    retrieve_general_web_results,
    retrieve_web_papers,
    rewrite_query_for_rag,
    stream_answer,
    validate_answer_with_context,
)

# 测试用占位密钥（拼接写法，避免被凭据扫描误报为真实凭据）
_MOCK_KEY = "test-" + "key"


def _make_chunk(content: str, metadata: dict) -> MagicMock:
    """创建 spec=DocumentChunk 的 mock 实例用于测试."""
    chunk = MagicMock(spec=DocumentChunk)
    chunk.content = content
    chunk.chunk_metadata = metadata
    chunk.id = "test-id"
    chunk.document_id = metadata.get("document_id", "doc-1")
    return chunk


def _make_wiki_page(title: str, content: str) -> MagicMock:
    """创建 spec=WikiPage 的 mock 实例用于测试."""
    page = MagicMock(spec=WikiPage)
    page.title = title
    page.content = content
    page.id = "wiki-id"
    return page


class TestFormatLocalContext:
    def test_format_empty(self):
        result, next_idx = _format_local_context([])
        assert result == ""
        assert next_idx == 1

    def test_format_document_chunk(self):
        chunk = _make_chunk(
            "这是测试内容", {"doc_title": "测试文献", "page": 3, "document_id": "doc-1"}
        )
        result, next_idx = _format_local_context([chunk])
        assert "测试文献" in result
        assert "第3页" in result
        assert "这是测试内容" in result
        assert next_idx == 2

    def test_format_wiki_page(self):
        page = _make_wiki_page("机器学习", "机器学习是...")
        result, next_idx = _format_local_context([page])
        assert "[Wiki]" in result
        assert "机器学习" in result
        assert next_idx == 2

    def test_format_multiple_chunks_same_doc(self):
        """同一文献的多个 chunk 应合并到同一来源编号下."""
        chunk1 = _make_chunk("内容1", {"doc_title": "文献A", "page": 1, "document_id": "doc-1"})
        chunk2 = _make_chunk("内容2", {"doc_title": "文献A", "page": 2, "document_id": "doc-1"})
        result, next_idx = _format_local_context([chunk1, chunk2])
        assert result.count("[1]") == 1
        assert "内容1" in result
        assert "内容2" in result
        assert next_idx == 2

    def test_limit_context_text_marks_truncation(self):
        result = _limit_context_text("a" * 100, 30)
        assert len(result) <= 30
        assert result.endswith("[上下文已截断]")


class TestRankFusedContext:
    def test_repeated_high_rank_item_is_prioritized(self):
        first = _make_chunk("first", {"document_id": "doc-1"})
        second = _make_chunk("second", {"document_id": "doc-2"})
        first.id = "chunk-1"
        second.id = "chunk-2"

        local_items, web_papers = _rank_fused_context(
            [([first, second], [], []), ([first], [], [])],
            local_limit=1,
            web_limit=1,
        )

        assert local_items == [first]
        assert web_papers == []

    def test_dual_channel_chunk_prioritized(self):
        """同时命中向量与关键词通道的分块获得更高融合分。"""
        first = _make_chunk("first", {"document_id": "doc-1"})
        second = _make_chunk("second", {"document_id": "doc-2"})
        first.id = "chunk-1"
        second.id = "chunk-2"

        local_items, _ = _rank_fused_context(
            [([first, second], [], [])],
            keyword_results=[[second]],
            local_limit=2,
            web_limit=1,
        )
        # second 在向量第 2、关键词第 1：融合分高于只在向量第 1 的 first
        assert local_items == [second, first]

    def test_keyword_only_chunk_not_injected(self):
        """v2：关键词独有（向量未召回）的条目不注入最终上下文。"""
        first = _make_chunk("first", {"document_id": "doc-1"})
        kw_only = _make_chunk("keyword-only", {"document_id": "doc-9"})
        first.id = "chunk-1"
        kw_only.id = "chunk-9"

        local_items, _ = _rank_fused_context(
            [([first], [], [])],
            keyword_results=[[kw_only, first]],
            local_limit=2,
            web_limit=1,
        )

        assert local_items == [first]


class TestRetrieveChunksKeyword:
    """关键词检索通道：边缘停用字清理、命中计数排序、逐篇去重。"""

    @staticmethod
    def _make_chunk(content: str, document_id: str, chunk_index: int) -> MagicMock:
        chunk = _make_chunk(content, {"document_id": document_id})
        chunk.id = f"{document_id}-{chunk_index}"
        chunk.chunk_index = chunk_index
        return chunk

    @pytest.mark.asyncio
    async def test_no_keywords_returns_empty(self):
        db = AsyncMock()
        result = await retrieve_chunks_keyword(db, "hi")
        assert result == []
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_edge_stop_words_stripped_from_chinese_keyword(self):
        """'的消融实验中' 应清理为 '消融实验' 参与匹配。"""
        db = AsyncMock()
        hit = self._make_chunk("本文在DCM-RTDETR消融实验中的FPS计算如下", "doc-1", 0)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [hit]
        db.execute.return_value = mock_result

        result = await retrieve_chunks_keyword(
            db, "在DCM-RTDETR的消融实验中，FPS是如何计算的？"
        )
        assert result == [hit]

    @pytest.mark.asyncio
    async def test_ranks_by_hit_count_and_dedupes_per_doc(self):
        db = AsyncMock()
        c1 = self._make_chunk("消融实验 消融实验 消融实验 FPS FPS", "doc-1", 0)
        c2 = self._make_chunk("消融实验 FPS", "doc-1", 1)
        c3 = self._make_chunk("消融实验 消融实验 FPS", "doc-2", 0)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [c1, c2, c3]
        db.execute.return_value = mock_result

        result = await retrieve_chunks_keyword(
            db, "消融实验 FPS", top_k=5, max_chunks_per_doc=1
        )

        assert result == [c1, c3]


class TestFormatWebContext:
    def test_format_empty(self):
        result, next_idx = _format_web_context([])
        assert result == ""
        assert next_idx == 1

    def test_format_papers(self):
        papers = [
            {
                "title": "Web Paper",
                "authors": "A, B",
                "abstract": "Abstract text",
                "url": "http://example.com",
            }
        ]
        result, next_idx = _format_web_context(papers, start=2)
        assert "[2]" in result
        assert "Web Paper" in result
        assert next_idx == 3


class TestBuildCitationsList:
    def test_empty_items(self):
        assert build_citations_list([]) == []

    def test_document_chunk_citations(self):
        chunk = _make_chunk("内容", {"doc_title": "文献A", "page": 1, "document_id": "doc-1"})
        result = build_citations_list([chunk])
        assert len(result) == 1
        assert result[0]["type"] == "local"
        assert result[0]["evidence_level"] == "full_text"
        assert result[0]["title"] == "文献A"
        assert result[0]["page"] == 1
        assert result[0]["number"] == 1

    def test_deduplication(self):
        """同一文献的多个 chunk 应去重."""
        chunk1 = _make_chunk("内容1", {"doc_title": "文献A", "page": 1, "document_id": "doc-1"})
        chunk2 = _make_chunk("内容2", {"doc_title": "文献A", "page": 2, "document_id": "doc-1"})
        result = build_citations_list([chunk1, chunk2])
        assert len(result) == 1

    def test_wiki_page_citations(self):
        page = _make_wiki_page("深度学习", "深度学习是...")
        page.slug = "deep-learning"
        page.page_type = "concept"
        result = build_citations_list([page])
        assert len(result) == 1
        assert result[0]["type"] == "wiki"
        assert result[0]["evidence_level"] == "curated_summary"
        assert result[0]["title"] == "深度学习"
        # 详情路由必须是 /wiki/pages/{slug}；旧拼接 /wiki/{type}/{slug} 点开 404
        assert result[0]["url"] == "/wiki/pages/deep-learning"
        from app.routers import wiki as wiki_router

        known_paths = {getattr(r, "path", "") for r in wiki_router.router.routes}
        assert "/wiki/pages/{slug}" in known_paths

    def test_web_paper_citations(self):
        paper = {
            "title": "Web Paper",
            "url": "http://example.com",
        }
        result = build_citations_list([], [paper])
        assert len(result) == 1
        assert result[0]["type"] == "web"
        assert result[0]["evidence_level"] == "metadata"
        assert result[0]["title"] == "Web Paper"
        assert result[0]["url"] == "http://example.com"


class TestRetrieveChunks:
    @pytest.mark.asyncio
    async def test_user_id_filter_passed(self):
        """验证 retrieve_chunks 会将 user_id 传入 SQL 查询."""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_db.execute.return_value = mock_result

        with patch("app.services.rag_service.embed_text", new_callable=AsyncMock) as mock_embed:
            mock_embed.return_value = [0.1] * 1024
            await retrieve_chunks(
                mock_db,
                query="test",
                user_id="550e8400-e29b-41d4-a716-446655440000",
                top_k=5,
            )

        # 验证 execute 被调用
        assert mock_db.execute.called
        # 验证 embed_text 被调用
        assert mock_embed.called

    @pytest.mark.asyncio
    async def test_document_ids_filter(self):
        """验证 document_ids 范围限定被传入查询."""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_db.execute.return_value = mock_result

        doc_ids = ["550e8400-e29b-41d4-a716-446655440001"]

        with patch("app.services.rag_service.embed_text", new_callable=AsyncMock) as mock_embed:
            mock_embed.return_value = [0.1] * 1024
            await retrieve_chunks(
                mock_db,
                query="test",
                user_id="550e8400-e29b-41d4-a716-446655440000",
                document_ids=doc_ids,
                top_k=5,
            )

        assert mock_db.execute.called


class TestRAGIntegration:
    """RAG 端到端流程测试（mock 外部依赖）."""

    @pytest.mark.asyncio
    async def test_stream_answer_demo_mode(self):
        """测试 LLM_API_KEY 为空时的伪流式回答."""
        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.llm_api_key = ""
            tokens = []
            async for token in stream_answer("测试问题", [], []):
                tokens.append(token)
            full_text = "".join(tokens)
            assert "本地演示模式" in full_text
            assert "测试问题" in full_text

    @pytest.mark.asyncio
    async def test_stream_answer_with_citations(self):
        """测试流式回答结束后附加引用信息."""
        chunk = _make_chunk("内容", {"doc_title": "测试文献", "page": 2, "document_id": "doc-1"})

        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.llm_api_key = ""
            tokens = []
            async for token in stream_answer("问题", [chunk], []):
                tokens.append(token)
            full_text = "".join(tokens)
            # demo 模式下不输出引用，但完整文本应包含演示模式信息
            assert "本地演示模式" in full_text
            assert "1 段本地文献" in full_text

    @pytest.mark.asyncio
    async def test_stream_answer_ignores_reasoning_content(self):
        """供应商推理字段不得进入面向用户的流式回答。"""

        class FakeResponse:
            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"reasoning_content":"internal reasoning"}}]}'
                yield 'data: {"choices":[{"delta":{"content":"visible answer"}}]}'
                yield "data: [DONE]"

        @asynccontextmanager
        async def fake_stream(*args, **kwargs):
            yield FakeResponse()

        fake_client = MagicMock()
        fake_client.stream = fake_stream
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            mock_settings.llm_api_key = _MOCK_KEY
            mock_settings.llm_base_url = "https://api.example.com"
            mock_settings.llm_model = "test-model"
            mock_settings.rag_max_tokens = 100
            tokens = [token async for token in stream_answer("test", [], [])]

        assert tokens == ["visible answer"]

    @pytest.mark.asyncio
    async def test_stream_answer_sends_memory_card_to_model(self):
        """压缩历史的记忆卡（system 角色）必须进入模型消息，不能被过滤掉。"""

        captured: dict = {}

        class FakeResponse:
            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"ok"}}]}'
                yield "data: [DONE]"

        @asynccontextmanager
        async def fake_stream(*args, **kwargs):
            captured["payload"] = kwargs.get("json")
            yield FakeResponse()

        fake_client = MagicMock()
        fake_client.stream = fake_stream
        previous_messages = [
            {"role": "system", "content": "【记忆卡】早期对话摘要"},
            {"role": "user", "content": "早期问题"},
            {"role": "assistant", "content": "早期回答"},
        ]
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            mock_settings.llm_api_key = _MOCK_KEY
            mock_settings.llm_base_url = "https://api.example.com"
            mock_settings.llm_model = "test-model"
            mock_settings.rag_max_tokens = 100
            tokens = [
                token
                async for token in stream_answer(
                    "当前问题", [], [], previous_messages=previous_messages
                )
            ]

        assert tokens == ["ok"]
        messages = captured["payload"]["messages"]
        # 第 1 条是基础系统指令，第 2 条必须是记忆卡；随后是历史轮次与当前问题
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "system"
        assert "记忆卡" in messages[1]["content"]
        assert [m["role"] for m in messages[2:4]] == ["user", "assistant"]
        assert messages[-1]["role"] == "user"
        assert "当前问题" in messages[-1]["content"]

    @pytest.mark.asyncio
    async def test_retrieve_academic_uses_full_time_range(self):
        """问答的学术检索不再默认近 2 年（2026-11-19 决定）：老论文也能进证据。"""
        from app.services import rag_service

        calls: dict = {}

        async def fake_search(*args, **kwargs):
            calls.update(kwargs)
            return {"papers": [{"title": "2015 年的基础论文", "year": 2015}]}

        with patch.object(
            rag_service.search_service, "search_academic", new=fake_search
        ):
            papers = await rag_service._retrieve_academic("q", limit=3)

        assert calls["time_range"] == "all"
        assert papers[0]["title"] == "2015 年的基础论文"


class TestRewriteQueryForRag:
    """RAG 查询改写测试."""

    @pytest.mark.asyncio
    async def test_rewrite_returns_variants(self):
        """成功时返回多个查询变体."""
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": "anchor-free detector\nYOLO without anchors\nreal-time object detection"
                    }
                }
            ]
        }

        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.llm_api_key = _MOCK_KEY
            mock_settings.llm_base_url = "https://api.example.com"
            mock_settings.llm_model = "test-model"
            mock_settings.rag_rewrite_temperature = 0.3

            with patch("httpx.AsyncClient") as mock_client_class:
                mock_client = MagicMock()
                mock_client.__aenter__ = AsyncMock(return_value=mock_client)
                mock_client.__aexit__ = AsyncMock(return_value=False)
                mock_client.post = AsyncMock(return_value=mock_response)
                mock_client_class.return_value = mock_client

                variants = await rewrite_query_for_rag("无锚框检测器", count=3)
                assert len(variants) == 3
                assert "anchor-free detector" in variants

    @pytest.mark.asyncio
    async def test_rewrite_falls_back_on_empty_response(self):
        """改写返回空内容时回退到原始查询."""
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"choices": [{"message": {"content": ""}}]}

        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.llm_api_key = _MOCK_KEY
            mock_settings.llm_base_url = "https://api.example.com"
            mock_settings.llm_model = "test-model"
            mock_settings.rag_rewrite_temperature = 0.3

            with patch("httpx.AsyncClient") as mock_client_class:
                mock_client = MagicMock()
                mock_client.__aenter__ = AsyncMock(return_value=mock_client)
                mock_client.__aexit__ = AsyncMock(return_value=False)
                mock_client.post = AsyncMock(return_value=mock_response)
                mock_client_class.return_value = mock_client

                variants = await rewrite_query_for_rag("原始问题")
                assert variants == ["原始问题"]

    @pytest.mark.asyncio
    async def test_rewrite_disabled_without_api_key(self):
        """没有 API Key 时直接返回原始查询."""
        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.llm_api_key = ""
            variants = await rewrite_query_for_rag("原始问题")
            assert variants == ["原始问题"]


class TestRetrieveContextWithRewrite:
    """retrieve_context 查询改写集成测试."""

    @pytest.mark.asyncio
    async def test_retrieve_context_without_rewrite(self):
        """rewrite_query=False 时只检索原始查询."""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_db.execute.return_value = mock_result

        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.top_k = 5
            with patch(
                "app.services.rag_service.embed_texts", new_callable=AsyncMock
            ) as mock_embed:
                mock_embed.return_value = [[0.1] * 1024]
                with patch(
                    "app.services.rag_service.retrieve_web_papers",
                    new_callable=AsyncMock,
                ) as mock_web:
                    mock_web.return_value = []
                    local_items, web_papers = await retrieve_context(
                        mock_db,
                        query="test",
                        user_id="550e8400-e29b-41d4-a716-446655440000",
                        rewrite_query=False,
                    )

        assert local_items == []
        assert web_papers == []
        assert mock_embed.call_count == 1
        assert mock_embed.call_args[0][0] == ["test"]

    @pytest.mark.asyncio
    async def test_retrieve_context_with_rewrite_disabled_globally(self):
        """全局开关关闭时，即使 rewrite_query=True 也不改写."""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_db.execute.return_value = mock_result

        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.rag_query_rewrite_enabled = False
            mock_settings.top_k = 5
            with patch(
                "app.services.rag_service.embed_texts", new_callable=AsyncMock
            ) as mock_embed:
                mock_embed.return_value = [[0.1] * 1024]
                with patch(
                    "app.services.rag_service.retrieve_web_papers",
                    new_callable=AsyncMock,
                ) as mock_web:
                    mock_web.return_value = []
                    await retrieve_context(
                        mock_db,
                        query="test",
                        user_id="550e8400-e29b-41d4-a716-446655440000",
                        rewrite_query=True,
                    )

        assert mock_embed.call_count == 1
        assert mock_embed.call_args[0][0] == ["test"]

    @pytest.mark.asyncio
    async def test_retrieve_context_with_rewrite_uses_original_first(self):
        """改写后原始查询仍排在第一位参与检索."""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_db.execute.return_value = mock_result

        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.rag_query_rewrite_enabled = True
            mock_settings.rag_rewrite_variants = 2
            mock_settings.llm_api_key = _MOCK_KEY
            mock_settings.top_k = 5

            with patch(
                "app.services.rag_service.rewrite_query_for_rag",
                new_callable=AsyncMock,
            ) as mock_rewrite:
                mock_rewrite.return_value = ["variant1"]

                with patch(
                    "app.services.rag_service.embed_texts", new_callable=AsyncMock
                ) as mock_embed:
                    mock_embed.return_value = [[0.1] * 1024, [0.2] * 1024]
                    with patch(
                        "app.services.rag_service.retrieve_web_papers",
                        new_callable=AsyncMock,
                    ) as mock_web:
                        mock_web.return_value = []
                        await retrieve_context(
                            mock_db,
                            query="original",
                            user_id="550e8400-e29b-41d4-a716-446655440000",
                            rewrite_query=True,
                        )

        # embed_texts 一次性批量处理所有查询变体
        assert mock_embed.call_count == 1
        # 第一个查询永远是原始问题
        assert mock_embed.call_args[0][0][0] == "original"

    @pytest.mark.asyncio
    async def test_retrieve_context_respects_include_web_false(self):
        """include_web=False 时，即使本地无结果也不执行联网搜索。"""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_db.execute.return_value = mock_result

        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.top_k = 5
            with patch(
                "app.services.rag_service.embed_texts", new_callable=AsyncMock
            ) as mock_embed:
                mock_embed.return_value = [[0.1] * 1024]
                with patch(
                    "app.services.rag_service.retrieve_web_papers",
                    new_callable=AsyncMock,
                ) as mock_web:
                    mock_web.return_value = [
                        {
                            "source": "semantic_scholar",
                            "paper_id": "test-paper",
                            "title": "Test Paper",
                            "url": "http://example.com/paper",
                        }
                    ]
                    local_items, web_papers = await retrieve_context(
                        mock_db,
                        query="test",
                        user_id="550e8400-e29b-41d4-a716-446655440000",
                        include_web=False,
                        rewrite_query=False,
                    )

        assert local_items == []
        assert web_papers == []
        mock_web.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_retrieve_context_include_web_true_searches_web(self):
        """include_web=True 时，本地无结果会执行联网搜索。"""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_db.execute.return_value = mock_result

        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.top_k = 5
            with patch(
                "app.services.rag_service.embed_texts", new_callable=AsyncMock
            ) as mock_embed:
                mock_embed.return_value = [[0.1] * 1024]
                with patch(
                    "app.services.rag_service.retrieve_web_papers",
                    new_callable=AsyncMock,
                ) as mock_web:
                    mock_web.return_value = [
                        {
                            "source": "semantic_scholar",
                            "paper_id": "test-paper",
                            "title": "Test Paper",
                            "url": "http://example.com/paper",
                        }
                    ]
                    local_items, web_papers = await retrieve_context(
                        mock_db,
                        query="test",
                        user_id="550e8400-e29b-41d4-a716-446655440000",
                        include_web=True,
                        rewrite_query=False,
                    )

        assert local_items == []
        assert len(web_papers) == 1
        assert web_papers[0]["title"] == "Test Paper"
        mock_web.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_retrieve_context_include_wiki_false_skips_wiki(self):
        """include_wiki=False 时跳过知识库 Wiki 检索（评测对比用）。"""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_db.execute.return_value = mock_result

        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.top_k = 5
            with patch(
                "app.services.rag_service.embed_texts", new_callable=AsyncMock
            ) as mock_embed:
                mock_embed.return_value = [[0.1] * 1024]
                with patch(
                    "app.services.rag_service.retrieve_wiki_pages",
                    new_callable=AsyncMock,
                ) as mock_wiki:
                    local_items, web_papers = await retrieve_context(
                        mock_db,
                        query="test",
                        user_id="550e8400-e29b-41d4-a716-446655440000",
                        include_web=False,
                        include_wiki=False,
                        rewrite_query=False,
                    )

        assert local_items == []
        assert web_papers == []
        mock_wiki.assert_not_awaited()


class TestDegradedRetrieval:
    """embedding 故障降级模式：关键词分块必须进入最终上下文，状态传出。"""

    def _base_patches(self, *, rerank_enabled: bool, keyword_chunks, wiki_pages):
        """构造降级测试通用 patch 上下文（embedding 恒失败）。"""
        mock_settings = MagicMock()
        mock_settings.top_k = 5
        mock_settings.rag_hybrid_keyword_enabled = False
        mock_settings.rag_rerank_enabled = rerank_enabled
        embed_mock = AsyncMock(side_effect=RuntimeError("embedding service down"))
        vector_mock = AsyncMock()
        keyword_mock = AsyncMock(return_value=keyword_chunks)
        wiki_mock = AsyncMock(return_value=wiki_pages)
        web_mock = AsyncMock(return_value=[])
        return {
            "settings": patch("app.services.rag_service.settings", new=mock_settings),
            "embed": patch("app.services.rag_service.embed_texts", new=embed_mock),
            "vector": patch(
                "app.services.rag_service.retrieve_chunks", new=vector_mock
            ),
            "keyword": patch(
                "app.services.rag_service.retrieve_chunks_keyword", new=keyword_mock
            ),
            "wiki": patch(
                "app.services.rag_service.retrieve_wiki_pages", new=wiki_mock
            ),
            "web": patch(
                "app.services.rag_service.retrieve_web_papers", new=web_mock
            ),
        }

    @pytest.mark.asyncio
    async def test_embedding_failure_injects_keyword_chunks(self):
        """降级模式下关键词分块作为一等候选进入最终上下文（而非被融合丢弃）。"""
        kw1 = _make_chunk("keyword hit one", {"document_id": "doc-1"})
        kw1.id = "kw-1"
        kw2 = _make_chunk("keyword hit two", {"document_id": "doc-1"})
        kw2.id = "kw-2"
        wiki = _make_wiki_page("知识库页", "wiki content")
        patches = self._base_patches(
            rerank_enabled=False, keyword_chunks=[kw1, kw2], wiki_pages=[wiki]
        )
        with patches["settings"], patches["embed"], patches["vector"], patches[
            "keyword"
        ], patches["wiki"], patches["web"]:
            status: dict = {}
            local_items, web_papers = await retrieve_context(
                AsyncMock(),
                query="LGP-DETR 指标",
                user_id="550e8400-e29b-41d4-a716-446655440000",
                include_wiki=True,
                retrieval_status=status,
            )

        non_wiki = [i for i in local_items if not isinstance(i, WikiPage)]
        assert kw1 in non_wiki and kw2 in non_wiki
        assert wiki in local_items  # Wiki 关键词兜底仍生效
        assert web_papers == []
        assert status.get("embedding_degraded") is True
        patches["vector"].new.assert_not_awaited()  # 向量通道不再调用

    @pytest.mark.asyncio
    async def test_embedding_failure_reranks_keyword_candidates(self):
        """降级模式下开启 rerank 时，关键词候选交由精排（失败回退原顺序）。"""
        kw1 = _make_chunk("keyword hit one", {"document_id": "doc-1"})
        kw1.id = "kw-1"
        patches = self._base_patches(
            rerank_enabled=True, keyword_chunks=[kw1], wiki_pages=[]
        )
        with patch(
            "app.services.rag_service.rerank_chunks", new_callable=AsyncMock
        ) as mock_rerank, patches["settings"], patches["embed"], patches["vector"], patches[
            "keyword"
        ], patches["wiki"], patches["web"]:
            mock_rerank.side_effect = (
                lambda q, chunks, top_n=None, **kwargs: chunks[:top_n]
            )
            local_items, _ = await retrieve_context(
                AsyncMock(),
                query="LGP-DETR 指标",
                user_id="550e8400-e29b-41d4-a716-446655440000",
            )

        assert kw1 in local_items
        mock_rerank.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_normal_mode_does_not_set_degraded_status(self):
        """embedding 正常时状态字典不携带降级标记。"""
        kw1 = _make_chunk("keyword hit", {"document_id": "doc-1"})
        kw1.id = "kw-1"
        wiki = _make_wiki_page("知识库页", "wiki content")
        mock_settings = MagicMock()
        mock_settings.top_k = 5
        mock_settings.rag_hybrid_keyword_enabled = False
        mock_settings.rag_rerank_enabled = False
        with patch("app.services.rag_service.settings", mock_settings), patch(
            "app.services.rag_service.embed_texts",
            new_callable=AsyncMock,
            return_value=[[0.1] * 1024],
        ), patch(
            "app.services.rag_service.retrieve_chunks",
            new_callable=AsyncMock,
            return_value=[],
        ), patch(
            "app.services.rag_service.retrieve_wiki_pages",
            new_callable=AsyncMock,
            return_value=[wiki],
        ), patch(
            "app.services.rag_service.retrieve_web_papers",
            new_callable=AsyncMock,
            return_value=[],
        ):
            status: dict = {}
            await retrieve_context(
                AsyncMock(),
                query="test",
                user_id="550e8400-e29b-41d4-a716-446655440000",
                retrieval_status=status,
            )

        assert "embedding_degraded" not in status

    @pytest.mark.asyncio
    async def test_retrieve_context_filters_dangerous_web_urls(self):
        """build_citations_list 应对危险 URL 进行过滤，防止 XSS。"""
        unsafe_papers = [
            {
                "source": "semantic_scholar",
                "paper_id": "unsafe-1",
                "title": "Unsafe Paper",
                "url": "javascript:alert(1)",
            },
            {
                "source": "semantic_scholar",
                "paper_id": "safe-1",
                "title": "Safe Paper",
                "url": "http://example.com/paper",
            },
        ]
        citations = build_citations_list([], unsafe_papers)
        assert len(citations) == 2
        assert citations[0]["url"] == ""
        assert citations[1]["url"] == "http://example.com/paper"


class TestRerankLocking:
    """精排是外部 HTTP，不能占用数据库锁（并发回归）。"""

    @pytest.mark.asyncio
    async def test_rerank_runs_outside_db_lock(self):
        """两个改写变体的精排必须能时间重叠；锁内串行会退化成先后执行。"""
        import time

        mock_settings = MagicMock()
        mock_settings.top_k = 5
        mock_settings.rag_hybrid_keyword_enabled = False
        mock_settings.rag_rerank_enabled = True
        mock_settings.rag_rerank_candidates = 15
        mock_settings.rag_rerank_top_n = 6
        mock_settings.rag_query_rewrite_enabled = True
        mock_settings.rag_rewrite_variants = 2

        chunk = _make_chunk("命中段落", {"document_id": "doc-1"})
        chunk.id = "chunk-1"
        timeline: list[tuple[str, float]] = []

        async def fake_rewrite(*args, **kwargs):
            return ["改写一", "改写二"]

        async def fake_rerank(q, chunks, top_n=None, **kwargs):
            timeline.append(("start", time.monotonic()))
            await asyncio.sleep(0.15)
            timeline.append(("end", time.monotonic()))
            return list(chunks)

        with patch("app.services.rag_service.settings", mock_settings), patch(
            "app.services.rag_service.rewrite_query_for_rag", new=fake_rewrite
        ), patch(
            "app.services.rag_service.embed_texts",
            new_callable=AsyncMock,
            return_value=[[0.1] * 1024, [0.1] * 1024, [0.1] * 1024],
        ), patch(
            "app.services.rag_service.retrieve_chunks",
            new_callable=AsyncMock,
            return_value=[chunk],
        ), patch(
            "app.services.rag_service.retrieve_wiki_pages",
            new_callable=AsyncMock,
            return_value=[],
        ), patch(
            "app.services.rag_service.retrieve_chunks_keyword",
            new_callable=AsyncMock,
            return_value=[],
        ), patch(
            "app.services.rag_service.retrieve_web_papers",
            new_callable=AsyncMock,
            return_value=[],
        ), patch(
            "app.services.rag_service.rerank_chunks", new=fake_rerank
        ):
            await retrieve_context(
                AsyncMock(),
                query="原始问题",
                user_id="550e8400-e29b-41d4-a716-446655440000",
                rewrite_query=True,
                include_web=False,
                include_wiki=False,
            )

        starts = [ts for kind, ts in timeline if kind == "start"]
        ends = [ts for kind, ts in timeline if kind == "end"]
        assert len(starts) >= 2, timeline
        intervals = sorted(zip(starts, ends, strict=True))
        # 任意两段精排时间区间有重叠 → 没有在数据库锁内被串行化
        assert any(b_start < a_end for (a_start, a_end), (b_start, _) in zip(intervals, intervals[1:], strict=False))


class TestSafeUrl:
    """测试 URL 安全过滤辅助函数。"""

    def test_safe_url_allows_http(self):
        assert _safe_url("http://example.com") == "http://example.com"

    def test_safe_url_allows_https(self):
        assert _safe_url("https://example.com") == "https://example.com"

    def test_safe_url_allows_relative_path(self):
        assert _safe_url("/documents/123") == "/documents/123"

    def test_safe_url_rejects_javascript(self):
        assert _safe_url("javascript:alert(1)") == ""

    def test_safe_url_rejects_data_uri(self):
        assert _safe_url("data:text/html,<script>alert(1)</script>") == ""

    def test_paper_url_uses_safe_url_and_fallbacks(self):
        assert _paper_url({"url": "javascript:alert(1)"}) == ""
        assert _paper_url({
            "doi": "10.1000/example",
            "url": "https://openalex.org/works/W123",
        }) == "https://doi.org/10.1000/example"
        assert _paper_url({"source": "arxiv", "paper_id": "123"}) == "https://arxiv.org/abs/123"
        assert _paper_url({"source": "semantic_scholar", "paper_id": "456"}) == "https://www.semanticscholar.org/paper/456"
        assert _paper_url({"source": "openalex", "paper_id": "W123"}) == "https://openalex.org/works/W123"
        assert _paper_url({"title": "No ID"}) == ""


class TestWebRetrievalPriority:
    @pytest.mark.asyncio
    async def test_general_web_is_not_used_when_academic_results_are_sufficient(self):
        academic = [{"paper_id": "a1", "title": "Academic"}]
        with patch(
            "app.services.rag_service._retrieve_academic", new_callable=AsyncMock
        ) as mock_academic, patch(
            "app.services.rag_service.search_service.search_web_general", new_callable=AsyncMock
        ) as mock_general:
            mock_academic.return_value = academic
            result = await retrieve_web_papers("query", limit=1)

        assert result == academic
        mock_general.assert_not_awaited()


class TestGeneralWebRetrieval:
    def test_format_general_web_context_does_not_use_paper_fields(self):
        context, next_idx = _format_general_web_context(
            [
                {
                    "title": "FastAPI release notes",
                    "url": "https://example.com/fastapi",
                    "snippet": "FastAPI current release information.",
                    "source": "example.com",
                    "published_at": "2026-07-14",
                }
            ],
            start=3,
        )

        assert "[3] FastAPI release notes" in context
        assert "来源：example.com；2026-07-14" in context
        assert "作者：" not in context
        assert "摘要：FastAPI current release information." in context
        assert next_idx == 4

    @pytest.mark.asyncio
    async def test_retrieve_general_web_results_normalizes_and_deduplicates(self):
        with patch(
            "app.services.rag_service.search_service.search_web_general",
            new_callable=AsyncMock,
        ) as mock_search:
            mock_search.return_value = [
                {"title": "A", "url": "https://example.com/a", "snippet": "one"},
                {"title": "A duplicate", "url": "https://example.com/a", "snippet": "two"},
                {"title": "B", "link": "https://example.com/b", "content": "three"},
            ]

            results = await retrieve_general_web_results("FastAPI 最新版本", limit=3)

        assert len(results) == 2
        assert results[0]["title"] == "A"
        assert results[0]["snippet"] == "one"
        assert results[1]["url"] == "https://example.com/b"
        assert results[1]["snippet"] == "three"

    @pytest.mark.asyncio
    async def test_retrieve_general_web_results_accepts_legacy_abstract_field(self):
        """网页搜索服务的 abstract 字段也必须能进入 RAG 上下文。"""
        with patch(
            "app.services.rag_service.search_service.search_web_general",
            new_callable=AsyncMock,
        ) as mock_search:
            mock_search.return_value = [
                {
                    "title": "Result",
                    "url": "https://example.com/result",
                    "abstract": "Search result summary",
                }
            ]

            results = await retrieve_general_web_results("query", limit=3)

        assert results[0]["snippet"] == "Search result summary"

    @pytest.mark.asyncio
    async def test_retrieve_general_web_results_fails_softly(self):
        with patch(
            "app.services.rag_service.search_service.search_web_general",
            new_callable=AsyncMock,
        ) as mock_search:
            mock_search.side_effect = TimeoutError("timeout")

            results = await retrieve_general_web_results("当前政策", limit=3)

        assert results == []

class TestGeneralWebCitationUrlSafety:
    """普通网页引用的 URL 协议白名单（防存储型 XSS）。"""

    def test_javascript_url_is_dropped(self):
        citations = build_citations_list(
            [], [], [{"title": "evil", "url": "javascript:alert(1)"}]
        )
        assert len(citations) == 1
        assert citations[0]["type"] == "web_page"
        assert citations[0]["url"] == ""

    def test_http_url_is_kept(self):
        citations = build_citations_list(
            [], [], [{"title": "ok", "url": "https://example.com/a"}]
        )
        assert citations[0]["url"] == "https://example.com/a"


class TestStreamLlmWithRetry:
    """_stream_llm_with_retry 的错误传播与重试边界。"""

    @staticmethod
    def _payload() -> dict:
        return {"model": "m", "messages": [], "stream": True}

    @pytest.mark.asyncio
    async def test_all_attempts_fail_raises_llm_stream_error(self):
        """全部重试失败：抛出 LLMStreamError，不产出错误提示文本。"""
        fake_client = MagicMock()
        fake_client.stream = MagicMock(side_effect=httpx.ConnectError("down"))
        with patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ), patch(
            "app.services.rag_service.asyncio.sleep", new_callable=AsyncMock
        ):
            tokens = []
            with pytest.raises(LLMStreamError):
                async for token in _stream_llm_with_retry(self._payload()):
                    tokens.append(token)

        assert tokens == []
        assert fake_client.stream.call_count == 3

    @pytest.mark.asyncio
    async def test_midstream_failure_does_not_retry(self):
        """已产出 token 后断流：不再整段重试，直接失败且不重复内容。"""

        class FakeResponse:
            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"abc"}}]}'
                raise httpx.ConnectError("boom")

        call_count = 0

        @asynccontextmanager
        async def fake_stream(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            yield FakeResponse()

        fake_client = MagicMock()
        fake_client.stream = fake_stream
        with patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            tokens = []
            with pytest.raises(LLMStreamError):
                async for token in _stream_llm_with_retry(self._payload()):
                    tokens.append(token)

        assert tokens == ["abc"]
        assert call_count == 1

    @pytest.mark.asyncio
    async def test_client_error_status_raises_without_retry(self):
        """4xx 错误：直接失败，不重试。"""
        request = httpx.Request("POST", "http://llm.example.com/chat/completions")
        response = httpx.Response(400, request=request)

        class FakeResponse:
            def raise_for_status(self):
                raise httpx.HTTPStatusError(
                    "bad request", request=request, response=response
                )

        call_count = 0

        @asynccontextmanager
        async def fake_stream(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            yield FakeResponse()

        fake_client = MagicMock()
        fake_client.stream = fake_stream
        with patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ), pytest.raises(LLMStreamError, match="400"):
            async for _ in _stream_llm_with_retry(self._payload()):
                pass

        assert call_count == 1

    @pytest.mark.asyncio
    async def test_empty_content_retries_then_raises(self):
        """只有 reasoning、没有正文时必须重试，不能被当作成功回答。"""

        class FakeResponse:
            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"reasoning_content":"thinking"}}]}'
                yield "data: [DONE]"

        call_count = 0

        @asynccontextmanager
        async def fake_stream(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            yield FakeResponse()

        fake_client = MagicMock()
        fake_client.stream = fake_stream
        with patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ), patch(
            "app.services.rag_service.asyncio.sleep", new_callable=AsyncMock
        ), pytest.raises(LLMStreamError, match="未返回正文"):
            async for _ in _stream_llm_with_retry(self._payload()):
                pass

        assert call_count == 3


class TestStreamUsageCollection:
    """快速问答流式用量采集（stream_options.include_usage）。"""

    @staticmethod
    def _fake_client(usage_payload: dict | None = None):
        """构造假的流式客户端；usage_payload 非空时在流末尾回传 usage 块。"""
        captured: dict = {}

        class FakeResponse:
            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"回答"}}]}'
                if usage_payload is not None:
                    yield "data: " + json.dumps(
                        {"choices": [], "usage": usage_payload}, ensure_ascii=False
                    )
                yield "data: [DONE]"

        @asynccontextmanager
        async def fake_stream(*args, **kwargs):
            captured["payload"] = kwargs.get("json", {})
            yield FakeResponse()

        fake_client = MagicMock()
        fake_client.stream = fake_stream
        return captured, fake_client

    @pytest.mark.asyncio
    async def test_stream_answer_collects_usage_into_validation_out(self):
        """流末尾 usage 块累加进 sink 并写进 validation_out["tokens"]（即 run_info）。"""
        captured, fake_client = self._fake_client(
            {"prompt_tokens": 120, "completion_tokens": 34, "total_tokens": 154}
        )
        validation_out: dict = {}
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            mock_settings.llm_api_key = _MOCK_KEY
            mock_settings.llm_base_url = "https://api.example.com"
            mock_settings.llm_model = "test-model"
            mock_settings.rag_max_tokens = 100
            tokens = [
                token
                async for token in stream_answer(
                    "问题", [], [], validation_out=validation_out
                )
            ]

        assert tokens == ["回答"]
        assert captured["payload"]["stream_options"] == {"include_usage": True}
        assert validation_out["tokens"] == {
            "prompt_tokens": 120,
            "completion_tokens": 34,
        }

    @pytest.mark.asyncio
    async def test_stream_options_unsupported_retries_without_key(self):
        """网关 400 不支持 stream_options：移除该键重试，保留 reasoning_effort。"""
        payload = {
            "model": "m",
            "messages": [],
            "stream": True,
            "reasoning_effort": "medium",
            "stream_options": {"include_usage": True},
        }
        request = httpx.Request("POST", "http://llm.example.com/chat/completions")
        sent_payloads: list[dict] = []

        class FakeResponse:
            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"ok"}}]}'
                yield "data: [DONE]"

        class FakeErrorResponse(FakeResponse):
            def raise_for_status(self):
                response = httpx.Response(400, request=request)
                raise httpx.HTTPStatusError(
                    "bad request", request=request, response=response
                )

        @asynccontextmanager
        async def fake_stream(*args, **kwargs):
            sent_payloads.append(kwargs.get("json", {}))
            if len(sent_payloads) == 1:
                yield FakeErrorResponse()
            else:
                yield FakeResponse()

        fake_client = MagicMock()
        fake_client.stream = fake_stream
        usage_sink: dict = {}
        with patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            tokens = [
                token
                async for token in _stream_llm_with_retry(
                    payload, usage_sink=usage_sink
                )
            ]

        assert tokens == ["ok"]
        assert len(sent_payloads) == 2
        assert "stream_options" not in sent_payloads[1]
        assert sent_payloads[1]["reasoning_effort"] == "medium"
        # 网关不支持用量参数时 sink 保持空（不伪造用量）
        assert usage_sink == {}


class TestRetrieveContextFailure:
    """检索失败不再静默降级为空上下文。"""

    @pytest.mark.asyncio
    async def test_db_retrieval_error_propagates(self):
        """数据库检索抛异常时应向上传播，由上层走 [ERROR] 协议。"""
        mock_db = AsyncMock()
        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.top_k = 5
            with patch(
                "app.services.rag_service.embed_texts", new_callable=AsyncMock
            ) as mock_embed, patch(
                "app.services.rag_service.retrieve_chunks", new_callable=AsyncMock
            ) as mock_chunks:
                mock_embed.return_value = [[0.1] * 1024]
                mock_chunks.side_effect = RuntimeError("db down")
                with pytest.raises(RuntimeError, match="db down"):
                    await retrieve_context(
                        mock_db,
                        query="test",
                        user_id="550e8400-e29b-41d4-a716-446655440000",
                        rewrite_query=False,
                    )

    @pytest.mark.asyncio
    async def test_web_retrieval_error_degrades_to_local_only(self):
        """联网检索失败降级为仅本地结果，不影响数据库检索。"""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_db.execute.return_value = mock_result
        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.top_k = 5
            with patch(
                "app.services.rag_service.embed_texts", new_callable=AsyncMock
            ) as mock_embed, patch(
                "app.services.rag_service.retrieve_web_papers", new_callable=AsyncMock
            ) as mock_web:
                mock_embed.return_value = [[0.1] * 1024]
                mock_web.side_effect = RuntimeError("searxng down")
                local_items, web_papers = await retrieve_context(
                    mock_db,
                    query="test",
                    user_id="550e8400-e29b-41d4-a716-446655440000",
                    include_web=True,
                    rewrite_query=False,
                )

        assert local_items == []
        assert web_papers == []


class TestFormatLocalContextWikiClean:
    """进 prompt 的 Wiki 内容应剥离 frontmatter 与元数据节。"""

    def test_format_wiki_page_strips_frontmatter(self):
        page = _make_wiki_page(
            "YOLO 素材摘要",
            (
                "---\ntags: [素材摘要]\nsource_path: /uploads/a.pdf\n---\n\n"
                "# YOLO 素材摘要\n\n"
                "## 基本信息\n\n- **来源类型**：PDF\n- **原文位置**：/uploads/a.pdf\n\n"
                "## 核心观点\n\n1. **要点1**：单阶段检测"
            ),
        )
        result, _ = _format_local_context([page])
        assert "source_path" not in result
        assert "原文位置" not in result
        assert "---" not in result
        assert "单阶段检测" in result


class TestRankFusedContextWikiQuota:
    """RRF 合并后 Wiki 保底 2 个本地名额。"""

    @staticmethod
    def _make_chunks(n: int) -> list:
        chunks = [
            _make_chunk(f"内容{i}", {"document_id": f"doc-{i}"}) for i in range(n)
        ]
        for i, chunk in enumerate(chunks):
            chunk.id = f"chunk-{i}"
        return chunks

    def test_wiki_pages_get_reserved_slots(self):
        """有合格 Wiki 结果时至少占 2 个名额，且总名额不变。"""
        chunks = self._make_chunks(5)
        wiki1 = _make_wiki_page("知识库1", "内容")
        wiki1.id = "wiki-1"
        wiki2 = _make_wiki_page("知识库2", "内容")
        wiki2.id = "wiki-2"

        local_items, _ = _rank_fused_context(
            [(chunks, [wiki1, wiki2], [])],
            local_limit=6,
            web_limit=1,
        )

        wiki_items = [it for it in local_items if isinstance(it, WikiPage)]
        assert len(local_items) == 6
        assert len(wiki_items) == 2

    def test_no_wiki_results_behavior_unchanged(self):
        """无 Wiki 结果时行为不变，仍按 RRF 顺序取前 local_limit 条。"""
        chunks = self._make_chunks(4)

        local_items, _ = _rank_fused_context(
            [(chunks, [], [])],
            local_limit=3,
            web_limit=1,
        )

        assert local_items == chunks[:3]


class TestStreamAnswerWikiSection:
    """prompt 中 Wiki 独立成段且先于文献区块。"""

    @pytest.mark.asyncio
    async def test_wiki_section_precedes_literature_section(self):
        captured = {}

        class FakeResponse:
            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"ok"}}]}'
                yield "data: [DONE]"

        @asynccontextmanager
        async def fake_stream(*args, **kwargs):
            captured["payload"] = kwargs.get("json", {})
            yield FakeResponse()

        fake_client = MagicMock()
        fake_client.stream = fake_stream
        chunk = _make_chunk(
            "文献片段内容", {"doc_title": "文献A", "page": 1, "document_id": "doc-1"}
        )
        wiki = _make_wiki_page(
            "YOLO 素材摘要",
            (
                "---\ntags: [素材摘要]\nsource_path: /uploads/a.pdf\n---\n\n"
                "# YOLO 素材摘要\n\n## 核心观点\n\n知识库正文"
            ),
        )
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            mock_settings.llm_api_key = _MOCK_KEY
            mock_settings.llm_base_url = "https://api.example.com"
            mock_settings.llm_model = "test-model"
            mock_settings.rag_max_tokens = 100
            tokens = [token async for token in stream_answer("问题", [chunk, wiki], [])]

        assert tokens == ["ok"]
        prompt = captured["payload"]["messages"][-1]["content"]
        assert "【实验室知识库（优先参考）】" in prompt
        assert prompt.index("【实验室知识库（优先参考）】") < prompt.index("【本地文献资料】")
        assert "知识库正文" in prompt
        assert "source_path" not in prompt
        assert "文献片段内容" in prompt

    @pytest.mark.asyncio
    async def test_no_wiki_items_no_wiki_section(self):
        """无 Wiki 结果时不出现知识库区块，行为不变。"""
        captured = {}

        class FakeResponse:
            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"ok"}}]}'
                yield "data: [DONE]"

        @asynccontextmanager
        async def fake_stream(*args, **kwargs):
            captured["payload"] = kwargs.get("json", {})
            yield FakeResponse()

        fake_client = MagicMock()
        fake_client.stream = fake_stream
        chunk = _make_chunk(
            "文献片段内容", {"doc_title": "文献A", "page": 1, "document_id": "doc-1"}
        )
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            mock_settings.llm_api_key = _MOCK_KEY
            mock_settings.llm_base_url = "https://api.example.com"
            mock_settings.llm_model = "test-model"
            mock_settings.rag_max_tokens = 100
            tokens = [token async for token in stream_answer("问题", [chunk], [])]

        assert tokens == ["ok"]
        prompt = captured["payload"]["messages"][-1]["content"]
        assert "【实验室知识库（优先参考）】" not in prompt
        assert "【本地文献资料】" in prompt


class TestStreamAnswerNoContextPrompt:
    """无检索上下文时的 prompt 选择：knowledge 直接回答，literature 柔和说明。"""

    @staticmethod
    def _capture() -> tuple[dict, MagicMock]:
        captured: dict = {}

        class FakeResponse:
            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"ok"}}]}'
                yield "data: [DONE]"

        @asynccontextmanager
        async def fake_stream(*args, **kwargs):
            captured["payload"] = kwargs.get("json", {})
            yield FakeResponse()

        fake_client = MagicMock()
        fake_client.stream = fake_stream
        return captured, fake_client

    @pytest.mark.asyncio
    async def test_knowledge_no_context_uses_general_prompt_without_disclaimer(self):
        """knowledge 类检索无结果时，直接基于模型知识回答，不声明"未检索到来源"。"""
        captured, fake_client = self._capture()
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            mock_settings.llm_api_key = _MOCK_KEY
            mock_settings.llm_base_url = "https://api.example.com"
            mock_settings.llm_model = "test-model"
            mock_settings.rag_max_tokens = 100
            tokens = [
                token
                async for token in stream_answer(
                    "什么是 YOLO",
                    [],
                    [],
                    use_knowledge_base=True,
                    intent_category="knowledge",
                )
            ]

        assert tokens == ["ok"]
        prompt = captured["payload"]["messages"][-1]["content"]
        assert "直接回答用户的问题" in prompt
        assert "未检索到" not in prompt

    @pytest.mark.asyncio
    async def test_literature_no_context_uses_soft_no_context_prompt(self):
        """literature 类检索无结果时，用柔和提示，不再强制开头声明。"""
        captured, fake_client = self._capture()
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            mock_settings.llm_api_key = _MOCK_KEY
            mock_settings.llm_base_url = "https://api.example.com"
            mock_settings.llm_model = "test-model"
            mock_settings.rag_max_tokens = 100
            tokens = [
                token
                async for token in stream_answer(
                    "帮我找相关文献",
                    [],
                    [],
                    use_knowledge_base=True,
                    intent_category="literature",
                )
            ]

        assert tokens == ["ok"]
        prompt = captured["payload"]["messages"][-1]["content"]
        assert "本次未能检索到直接相关的本地文献或联网结果" in prompt
        assert "不要在回答开头" in prompt
        assert "必须在回答开头" not in prompt

    @pytest.mark.asyncio
    async def test_default_category_keeps_literature_behavior(self):
        """未传 intent_category（旧调用方）保持原降级行为：走 NO_CONTEXT_PROMPT。"""
        captured, fake_client = self._capture()
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            mock_settings.llm_api_key = _MOCK_KEY
            mock_settings.llm_base_url = "https://api.example.com"
            mock_settings.llm_model = "test-model"
            mock_settings.rag_max_tokens = 100
            async for _ in stream_answer("问题", [], [], use_knowledge_base=True):
                break

        prompt = captured["payload"]["messages"][-1]["content"]
        assert "本次未能检索到直接相关的本地文献或联网结果" in prompt


class TestBuildCitationsWikiFirst:
    """Wiki 引用编号与 prompt 中知识库区块顺序一致（排在文献前）。"""

    def test_wiki_citation_numbered_before_chunks(self):
        chunk = _make_chunk("内容", {"doc_title": "文献A", "page": 1, "document_id": "doc-1"})
        page = _make_wiki_page("深度学习", "内容")
        result = build_citations_list([chunk, page])
        assert result[0]["type"] == "wiki"
        assert result[0]["number"] == 1
        assert result[1]["type"] == "local"
        assert result[1]["number"] == 2


class TestValidateAnswerWithContext:
    """生成后校验：结论解析与容错。"""

    @staticmethod
    def _mock_response(content: str) -> MagicMock:
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": content}}]}
        return resp

    @staticmethod
    def _settings(mock_settings, enabled=True):
        mock_settings.qa_validation_enabled = enabled
        mock_settings.llm_api_key = _MOCK_KEY
        mock_settings.llm_base_url = "https://api.example.com"
        mock_settings.llm_model = "test-model"

    @pytest.mark.asyncio
    async def test_pass_returns_empty(self):
        chunk = _make_chunk("内容", {"doc_title": "文献A", "document_id": "doc-1"})
        fake_client = MagicMock()
        fake_client.post = AsyncMock(
            return_value=self._mock_response('{"pass": true, "issues": []}')
        )
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            self._settings(mock_settings)
            issues = await validate_answer_with_context("问题", "回答", [chunk], [])

        assert issues == []

    @pytest.mark.asyncio
    async def test_failure_returns_issues_limited_to_three(self):
        chunk = _make_chunk("内容", {"doc_title": "文献A", "document_id": "doc-1"})
        fake_client = MagicMock()
        fake_client.post = AsyncMock(
            return_value=self._mock_response(
                '{"pass": false, "issues": ["编造了来源", "与资料矛盾", "问题三", "问题四"]}'
            )
        )
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            self._settings(mock_settings)
            issues = await validate_answer_with_context("问题", "回答", [chunk], [])

        assert issues == ["编造了来源", "与资料矛盾", "问题三"]

    @pytest.mark.asyncio
    async def test_invalid_json_silent_pass(self):
        chunk = _make_chunk("内容", {"doc_title": "文献A", "document_id": "doc-1"})
        fake_client = MagicMock()
        fake_client.post = AsyncMock(
            return_value=self._mock_response("模型输出了非 JSON 内容")
        )
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            self._settings(mock_settings)
            issues = await validate_answer_with_context("问题", "回答", [chunk], [])

        assert issues == []

    @pytest.mark.asyncio
    async def test_http_error_silent_pass(self):
        chunk = _make_chunk("内容", {"doc_title": "文献A", "document_id": "doc-1"})
        fake_client = MagicMock()
        fake_client.post = AsyncMock(side_effect=httpx.ConnectError("down"))
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            self._settings(mock_settings)
            issues = await validate_answer_with_context("问题", "回答", [chunk], [])

        assert issues == []

    @pytest.mark.asyncio
    async def test_disabled_by_config_no_http_call(self):
        chunk = _make_chunk("内容", {"doc_title": "文献A", "document_id": "doc-1"})
        fake_client = MagicMock()
        fake_client.post = AsyncMock()
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            self._settings(mock_settings, enabled=False)
            issues = await validate_answer_with_context("问题", "回答", [chunk], [])

        assert issues == []
        fake_client.post.assert_not_called()


class TestStreamAnswerPostValidation:
    """stream_answer 生成后校验接入。"""

    @staticmethod
    def _make_fake_client(validation_content: str) -> MagicMock:
        class FakeStreamResponse:
            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"回答正文"}}]}'
                yield "data: [DONE]"

        @asynccontextmanager
        async def fake_stream(*args, **kwargs):
            yield FakeStreamResponse()

        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": validation_content}}]
        }

        fake_client = MagicMock()
        fake_client.stream = fake_stream
        fake_client.post = AsyncMock(return_value=mock_resp)
        return fake_client

    @staticmethod
    def _settings(mock_settings, enabled=True):
        mock_settings.llm_api_key = _MOCK_KEY
        mock_settings.llm_base_url = "https://api.example.com"
        mock_settings.llm_model = "test-model"
        mock_settings.rag_max_tokens = 100
        mock_settings.qa_validation_enabled = enabled

    @pytest.mark.asyncio
    async def test_issues_appended_as_notice(self):
        """校验不通过：回答末尾追加校验提示，issues 出现在最终文本。"""
        chunk = _make_chunk("内容", {"doc_title": "文献A", "document_id": "doc-1"})
        fake_client = self._make_fake_client(
            '{"pass": false, "issues": ["编造了文献来源"]}'
        )
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            self._settings(mock_settings)
            tokens = [token async for token in stream_answer("问题", [chunk], [])]

        full_text = "".join(tokens)
        assert tokens[0] == "回答正文"
        assert "校验提示" in full_text
        assert "编造了文献来源" in full_text

    @pytest.mark.asyncio
    async def test_pass_no_notice(self):
        """校验通过：回答末尾无追加。"""
        chunk = _make_chunk("内容", {"doc_title": "文献A", "document_id": "doc-1"})
        fake_client = self._make_fake_client('{"pass": true, "issues": []}')
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            self._settings(mock_settings)
            tokens = [token async for token in stream_answer("问题", [chunk], [])]

        assert tokens == ["回答正文"]

    @pytest.mark.asyncio
    async def test_no_context_skips_validation_call(self):
        """无检索上下文：不发起校验调用。"""
        fake_client = self._make_fake_client('{"pass": false, "issues": ["问题"]}')
        with patch("app.services.rag_service.settings") as mock_settings, patch(
            "app.services.rag_service.get_async_client", return_value=fake_client
        ):
            self._settings(mock_settings)
            tokens = [token async for token in stream_answer("问题", [], [])]

        assert tokens == ["回答正文"]
        fake_client.post.assert_not_called()


class TestRetrieveContextWithPrecomputedVectors:
    """投机预计算查询向量：与意图 LLM 分类并行，传入后不再重复 embedding。"""

    @pytest.mark.asyncio
    async def test_precomputed_vector_skips_embedding(self):
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_db.execute.return_value = mock_result

        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.top_k = 5
            with patch(
                "app.services.rag_service.embed_texts", new_callable=AsyncMock
            ) as mock_embed, patch(
                "app.services.rag_service.retrieve_chunks", new_callable=AsyncMock
            ) as mock_chunks:
                mock_chunks.return_value = []
                local_items, web_papers = await retrieve_context(
                    mock_db,
                    query="金属表面缺陷检测",
                    user_id="550e8400-e29b-41d4-a716-446655440000",
                    query_vectors=[[0.5] * 1024],
                )

        assert local_items == []
        assert web_papers == []
        mock_embed.assert_not_awaited()  # 预计算向量直接使用，不再调 embedding
        assert mock_chunks.await_args.kwargs["query_vector"] == [0.5] * 1024

    @pytest.mark.asyncio
    async def test_precomputed_head_covers_raw_query_and_variants_embedded(self):
        """启用改写时：首向量对应原始查询，只为改写变体补齐 embedding。"""
        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        mock_db.execute.return_value = mock_result

        with patch("app.services.rag_service.settings") as mock_settings:
            mock_settings.rag_query_rewrite_enabled = True
            mock_settings.rag_rewrite_variants = 1
            mock_settings.top_k = 5
            with patch(
                "app.services.rag_service.embed_texts", new_callable=AsyncMock
            ) as mock_embed, patch(
                "app.services.rag_service.rewrite_query_for_rag",
                new_callable=AsyncMock,
            ) as mock_rewrite, patch(
                "app.services.rag_service.retrieve_chunks", new_callable=AsyncMock
            ) as mock_chunks:
                mock_embed.return_value = [[0.9] * 1024]
                mock_rewrite.return_value = ["test", "变体查询"]
                mock_chunks.return_value = []
                await retrieve_context(
                    mock_db,
                    query="test",
                    user_id="550e8400-e29b-41d4-a716-446655440000",
                    rewrite_query=True,
                    query_vectors=[[0.5] * 1024],
                )

        # 只为变体补齐：原始查询的向量来自预计算
        mock_embed.assert_awaited_once_with(["变体查询"])
        vectors_used = [
            call.kwargs["query_vector"] for call in mock_chunks.await_args_list
        ]
        assert [0.5] * 1024 in vectors_used
        assert [0.9] * 1024 in vectors_used
