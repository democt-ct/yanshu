"""评测 runner 测试：数据库与 LLM 全部 mock，不触真实网络。"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest

from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from eval import qa_runner, retrieval_runner
from eval.runner import run_evaluation


def _chunk(id_: str, title: str) -> MagicMock:
    chunk = MagicMock(spec=DocumentChunk)
    chunk.id = id_
    chunk.document_id = id_
    chunk.chunk_metadata = {"doc_title": title}
    return chunk


def _wiki(id_: str, title: str) -> MagicMock:
    page = MagicMock(spec=WikiPage)
    page.id = id_
    page.title = title
    return page


def _fake_retrieve(include_wiki: bool):
    """构造 retrieve_context 的 side_effect：有 Wiki 模式多返回一页。"""

    async def _impl(db, query, user_id, **kwargs):
        if kwargs.get("include_wiki", True):
            return ([_chunk("c1", "文献A"), _wiki("w1", "YOLO 知识页")], [])
        return ([_chunk("c1", "文献A")], [])

    return _impl


class TestRetrievalEval:
    @pytest.mark.asyncio
    async def test_golden_metrics_and_wiki_comparison(self):
        dataset = [
            {
                "id": "q1",
                "query": "YOLO 是什么",
                "research_direction": "object_detection",
                "expected_chunk_ids": ["c1"],
                "expected_wiki_page_ids": ["w1"],
            }
        ]
        db = AsyncMock()
        mock_retrieve = AsyncMock(side_effect=_fake_retrieve(True))
        with patch.object(
            retrieval_runner,
            "retrieve_context",
            new=mock_retrieve,
        ):
            result = await retrieval_runner.run_retrieval_eval(
                db, dataset, UUID(int=1)
            )

        assert result["total_queries"] == 1
        assert result["golden_queries"] == 1
        assert result["wiki_usage_rate"] == 1.0
        assert result["without_wiki"]["chunk_recall_at_k"] == 1.0
        assert result["with_wiki"]["chunk_recall_at_k"] == 1.0
        assert result["with_wiki"]["wiki_recall_at_k"] == 1.0
        assert result["with_wiki"]["context_coverage_at_k"] == 1.0
        assert result["without_wiki"]["context_coverage_at_k"] == 0.5
        assert result["delta"]["context_coverage_at_k"] == 0.5
        assert result["per_query"][0]["wiki_titles_with"] == ["YOLO 知识页"]
        assert result["top_k"] == 8
        assert result["max_chunks_per_doc"] == 5
        call_kwargs = mock_retrieve.await_args_list[0].kwargs
        assert call_kwargs["top_k"] == 8
        assert call_kwargs["max_chunks_per_doc"] == 5

    @pytest.mark.asyncio
    async def test_custom_retrieval_params_propagate(self):
        dataset = [{"id": "q1", "query": "x"}]
        db = AsyncMock()
        mock_retrieve = AsyncMock(side_effect=_fake_retrieve(True))
        with patch.object(
            retrieval_runner,
            "retrieve_context",
            new=mock_retrieve,
        ):
            await retrieval_runner.run_retrieval_eval(
                db,
                dataset,
                UUID(int=1),
                top_k=8,
                max_chunks_per_doc=5,
            )
        call_kwargs = mock_retrieve.await_args_list[0].kwargs
        assert call_kwargs["top_k"] == 8
        assert call_kwargs["max_chunks_per_doc"] == 5

    @pytest.mark.asyncio
    async def test_no_golden_skips_ranking_metrics(self):
        dataset = [
            {"id": "q1", "query": "随便问问", "research_direction": None}
        ]
        db = AsyncMock()
        with patch.object(
            retrieval_runner,
            "retrieve_context",
            new=AsyncMock(side_effect=_fake_retrieve(True)),
        ):
            result = await retrieval_runner.run_retrieval_eval(
                db, dataset, UUID(int=1)
            )

        assert result["golden_queries"] == 0
        assert result["without_wiki"] is None
        assert result["with_wiki"] is None
        assert result["wiki_usage_rate"] == 1.0

    @pytest.mark.asyncio
    async def test_wiki_not_used_rate(self):
        async def _no_wiki(db, query, user_id, **kwargs):
            return ([_chunk("c1", "文献A")], [])

        dataset = [{"id": "q1", "query": "x"}]
        db = AsyncMock()
        with patch.object(
            retrieval_runner,
            "retrieve_context",
            new=AsyncMock(side_effect=_no_wiki),
        ):
            result = await retrieval_runner.run_retrieval_eval(
                db, dataset, UUID(int=1)
            )
        assert result["wiki_usage_rate"] == 0.0
        assert result["per_query"][0]["wiki_used"] is False


class TestQaEval:
    @pytest.mark.asyncio
    async def test_qa_metrics_with_judge(self):
        dataset = [
            {"id": "q1", "query": "YOLO 是什么", "research_direction": "object_detection"}
        ]
        db = AsyncMock()

        async def _fake_stream(query, local_items, web_papers, **kwargs):
            yield "YOLO 是基于锚框的目标检测算法。"

        async def _fake_judge(query, answer, local_items):
            return {
                "faithfulness": 5,
                "relevance": 4,
                "unsupported_claims": [],
                "parsed": True,
            }

        with (
            patch.object(
                qa_runner,
                "retrieve_context",
                new=AsyncMock(side_effect=_fake_retrieve(True)),
            ),
            patch.object(qa_runner, "stream_answer", new=_fake_stream),
            patch.object(qa_runner, "_judge_answer", new=_fake_judge),
            patch.object(qa_runner, "_load_cache", return_value=None),
            patch.object(qa_runner, "_save_cache"),
        ):
            result = await qa_runner.run_qa_eval(db, dataset, UUID(int=1))

        assert result["with_wiki"]["evaluated"] == 1
        assert result["with_wiki"]["faithfulness_mean"] == 5.0
        assert result["with_wiki"]["relevance_pass_rate"] == 1.0
        assert result["with_wiki"]["unsupported_rate"] == 0.0
        assert result["with_wiki"]["avg_wiki_items"] == 1.0
        assert result["without_wiki"]["avg_wiki_items"] == 0.0
        assert result["delta"]["faithfulness_mean"] == 0.0

    @pytest.mark.asyncio
    async def test_qa_cache_hit_skips_generation(self):
        dataset = [{"id": "q1", "query": "x"}]
        db = AsyncMock()
        cached = {
            "answer": "缓存答案",
            "judge": {
                "faithfulness": 3,
                "relevance": 3,
                "unsupported_claims": ["a"],
                "parsed": True,
            },
            "judge_parsed": True,
        }

        async def _should_not_be_called(*args, **kwargs):
            raise AssertionError("缓存命中时不应再次生成")

        with (
            patch.object(
                qa_runner,
                "retrieve_context",
                new=AsyncMock(return_value=([_chunk("c1", "A")], [])),
            ),
            patch.object(qa_runner, "stream_answer", new=_should_not_be_called),
            patch.object(qa_runner, "_judge_answer", new=_should_not_be_called),
            patch.object(qa_runner, "_load_cache", return_value=cached),
        ):
            result = await qa_runner.run_qa_eval(db, dataset, UUID(int=1))

        assert result["with_wiki"]["evaluated"] == 1
        assert result["with_wiki"]["faithfulness_mean"] == 3.0
        assert result["with_wiki"]["unsupported_rate"] == 1.0
        assert result["with_wiki"]["cached_rate"] == 1.0


class TestRunEvaluation:
    @pytest.mark.asyncio
    async def test_builds_report_and_reports_progress(self):
        db = AsyncMock()
        progress = AsyncMock()
        fake_retrieval = {
            "total_queries": 1,
            "golden_queries": 0,
            "wiki_usage_rate": 0.5,
            "top_k": 8,
            "max_chunks_per_doc": 5,
        }
        with (
            patch("eval.runner.load_dataset", return_value=[{"id": "q1", "query": "x"}]),
            patch(
                "eval.runner.run_retrieval_eval",
                new=AsyncMock(return_value=fake_retrieval),
            ) as mock_retrieval,
            patch("eval.runner.run_qa_eval", new=AsyncMock(return_value={})) as mock_qa,
        ):
            report = await run_evaluation(
                db,
                "retrieval_seed",
                include_qa=True,
                progress_cb=progress,
                top_k=8,
                max_chunks_per_doc=5,
            )

        assert report["summary"]["total_queries"] == 1
        assert report["summary"]["wiki_usage_rate"] == 0.5
        assert report["qa"] == {}
        mock_retrieval.assert_awaited_once()
        mock_qa.assert_awaited_once()
        assert mock_retrieval.await_args.kwargs["top_k"] == 8
        assert mock_retrieval.await_args.kwargs["max_chunks_per_doc"] == 5
        assert mock_qa.await_args.kwargs["max_chunks_per_doc"] == 5
        assert progress.await_count >= 2
        assert progress.await_args_list[-1].args[0] == 100
