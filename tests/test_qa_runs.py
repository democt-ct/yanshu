"""问答观测（QaRun）记录、页面与指标测试。"""

import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.document_chunk import DocumentChunk
from app.models.qa_run import QaRun
from app.models.user import User
from app.models.wiki_page import WikiPage
from app.services.qa_run_service import compute_qa_metrics


@pytest.fixture
def mock_user():
    """构造一个已认证的测试用户。"""
    user = MagicMock(spec=User)
    user.id = UUID("550e8400-e29b-41d4-a716-446655440000")
    user.email = "test@example.com"
    user.role = "student"
    user.research_direction = "computer_vision"
    user.full_name = "Test User"
    return user


@pytest.fixture
def authenticated_client(mock_user):
    """返回已 mock 认证依赖的 TestClient。"""
    from app.dependencies import get_current_user

    async def _mock_get_current_user():
        return mock_user

    app.dependency_overrides[get_current_user] = _mock_get_current_user
    client = TestClient(app)
    yield client
    app.dependency_overrides.clear()


def _make_run(**kwargs) -> QaRun:
    """构造一条内存中的 QaRun（不触库）。"""
    run = QaRun(
        request_id="req-1",
        user_id=uuid4(),
        conversation_id=uuid4(),
        research_direction="object_detection",
        query="什么是 YOLO？",
        intent_category="knowledge",
        answer_mode="default",
        include_web=True,
        chunks_count=3,
        wiki_count=1,
        web_papers_count=2,
        general_web_count=0,
        context_titles=["文献《检测综述》", "知识库《YOLO 素材摘要》"],
        cache_hit=False,
        no_context=False,
        retrieve_ms=120,
        first_token_ms=800,
        total_ms=3200,
        validation_passed=True,
        validation_issues=None,
        status="completed",
        error=None,
    )
    run.id = uuid4()
    run.created_at = datetime(2026, 7, 27, 10, 0, tzinfo=UTC)
    for key, value in kwargs.items():
        setattr(run, key, value)
    return run


def _make_chunk(content: str, metadata: dict) -> MagicMock:
    chunk = MagicMock(spec=DocumentChunk)
    chunk.content = content
    chunk.chunk_metadata = metadata
    chunk.id = metadata.get("document_id", "doc-1")
    chunk.document_id = metadata.get("document_id", "doc-1")
    return chunk


def _make_wiki_page(title: str, content: str) -> MagicMock:
    page = MagicMock(spec=WikiPage)
    page.title = title
    page.content = content
    page.id = "wiki-id"
    return page


class TestContextHelpers:
    """检索统计与上下文标题辅助函数。"""

    def test_count_local_items(self):
        from app.services.qa_run_service import count_local_items

        items = [
            _make_chunk("a", {"document_id": "d1"}),
            _make_chunk("b", {"document_id": "d1"}),
            _make_wiki_page("页", "内容"),
        ]
        assert count_local_items(items) == (2, 1)

    def test_build_context_titles_dedup_and_limit(self):
        from app.services.qa_run_service import build_context_titles

        items = [
            _make_chunk("a", {"doc_title": "文献A", "document_id": "d1"}),
            _make_chunk("b", {"doc_title": "文献A", "document_id": "d1"}),
            _make_wiki_page("YOLO", "内容"),
        ]
        titles = build_context_titles(
            items,
            [{"title": "论文P"}],
            [{"title": "网页W"}],
        )
        assert titles == ["文献《文献A》", "知识库《YOLO》", "论文《论文P》", "网页《网页W》"]
        # 截断到前 10 条
        many = [_make_wiki_page(f"页{i}", "内容") for i in range(15)]
        assert len(build_context_titles(many, [])) == 10


class TestQaRunRecording:
    """_stream_answer_for_conversation 的问答运行记录埋点。"""

    @staticmethod
    def _run_info() -> dict:
        return {
            "t0": time.perf_counter(),
            "request_id": "req-test",
            "user_id": uuid4(),
            "conversation_id": uuid4(),
            "research_direction": "object_detection",
            "query": "问题",
            "include_web": True,
            "cache_hit": False,
            "no_context": False,
        }

    @staticmethod
    def _patches(mock_session_factory):
        mock_session = AsyncMock()
        mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

    @pytest.mark.asyncio
    async def test_completed_run_recorded(self):
        """正常完成：写入一行 completed 记录，含首 token 与总耗时、校验通过。"""
        from app.routers.chat import _stream_answer_for_conversation

        async def fake_stream_answer(*args, **kwargs):
            validation_out = kwargs.get("validation_out")
            if validation_out is not None:
                validation_out["validated"] = True
                validation_out["issues"] = []
            yield "回答"

        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.AsyncSessionLocal"
        ) as mock_session_factory, patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ), patch(
            "app.services.chat_helpers.record_qa_run", new_callable=AsyncMock
        ) as mock_record:
            self._patches(mock_session_factory)
            async for _ in _stream_answer_for_conversation(
                uuid4(), "问题", [], [], run_info=self._run_info()
            ):
                pass

        fields = mock_record.await_args.args[0]
        assert fields["status"] == "completed"
        assert fields["request_id"] == "req-test"
        assert fields["first_token_ms"] is not None
        assert fields["total_ms"] is not None
        assert fields["validation_passed"] is True
        assert fields["validation_issues"] is None
        assert fields["error"] is None
        assert "t0" not in fields

    @pytest.mark.asyncio
    async def test_degraded_run_records_flag_and_notice(self):
        """检索降级：retrieval_degraded 落库，降级说明随回答前置下发并持久化。"""
        from app.routers.chat import DEGRADED_RETRIEVAL_NOTICE, _stream_answer_for_conversation

        async def fake_stream_answer(*args, **kwargs):
            yield "回答正文"

        run_info = self._run_info()
        run_info["retrieval_degraded"] = True
        chunks: list[str] = []

        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.AsyncSessionLocal"
        ) as mock_session_factory, patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ) as mock_add_message, patch(
            "app.services.chat_helpers.record_qa_run", new_callable=AsyncMock
        ) as mock_record:
            self._patches(mock_session_factory)
            async for sse in _stream_answer_for_conversation(
                uuid4(), "问题", [], [],
                run_info=run_info,
                retrieval_notice=DEGRADED_RETRIEVAL_NOTICE,
            ):
                chunks.append(sse)

        # 降级说明先于回答正文下发
        joined = "".join(chunks)
        assert "检索降级说明" in joined
        # 落库内容包含降级说明（历史记录可见）
        saved_content = mock_add_message.await_args.args[3]
        assert saved_content.startswith(DEGRADED_RETRIEVAL_NOTICE)
        assert "回答正文" in saved_content
        # 观测记录携带降级标记
        fields = mock_record.await_args.args[0]
        assert fields["retrieval_degraded"] is True

    @pytest.mark.asyncio
    async def test_stopped_run_recorded(self):
        """用户停止：写入一行 stopped 记录。"""
        from app.routers.chat import _stream_answer_for_conversation

        async def fake_stream_answer(*args, **kwargs):
            yield "部分"

        stop_signal = MagicMock()
        stop_signal.check = AsyncMock(side_effect=[False, True, True])
        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.AsyncSessionLocal"
        ) as mock_session_factory, patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ), patch(
            "app.services.chat_helpers.record_qa_run", new_callable=AsyncMock
        ) as mock_record:
            self._patches(mock_session_factory)
            async for _ in _stream_answer_for_conversation(
                uuid4(), "问题", [], [], stop_signal=stop_signal, run_info=self._run_info()
            ):
                pass

        fields = mock_record.await_args.args[0]
        assert fields["status"] == "stopped"
        assert fields["validation_passed"] is None

    @pytest.mark.asyncio
    async def test_failed_run_recorded_with_safe_error(self):
        """LLM 失败：写入一行 failed 记录，error 为面向用户的安全文案。"""
        from app.routers.chat import _stream_answer_for_conversation
        from app.services.rag_service import LLMStreamError

        async def fake_stream_answer(*args, **kwargs):
            raise LLMStreamError("AI 服务响应中断，请稍后重试")
            yield  # pragma: no cover - 使其成为异步生成器

        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.AsyncSessionLocal"
        ) as mock_session_factory, patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ), patch(
            "app.services.chat_helpers.record_qa_run", new_callable=AsyncMock
        ) as mock_record:
            self._patches(mock_session_factory)
            async for _ in _stream_answer_for_conversation(
                uuid4(), "问题", [], [], run_info=self._run_info()
            ):
                pass

        fields = mock_record.await_args.args[0]
        assert fields["status"] == "failed"
        assert fields["error"] == "AI 服务响应中断，请稍后重试"

    @pytest.mark.asyncio
    async def test_validation_failure_mapped(self):
        """校验未通过：validation_passed=False 且记录 issues。"""
        from app.routers.chat import _stream_answer_for_conversation

        async def fake_stream_answer(*args, **kwargs):
            validation_out = kwargs.get("validation_out")
            if validation_out is not None:
                validation_out["validated"] = True
                validation_out["issues"] = ["编造了来源"]
            yield "回答"
            yield "提示"

        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.AsyncSessionLocal"
        ) as mock_session_factory, patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ), patch(
            "app.services.chat_helpers.record_qa_run", new_callable=AsyncMock
        ) as mock_record:
            self._patches(mock_session_factory)
            async for _ in _stream_answer_for_conversation(
                uuid4(), "问题", [], [], run_info=self._run_info()
            ):
                pass

        fields = mock_record.await_args.args[0]
        assert fields["status"] == "completed"
        assert fields["validation_passed"] is False
        assert fields["validation_issues"] == ["编造了来源"]


class TestQaRunEndpointRecording:
    """SSE 端点各分支的运行记录（检索失败 / 缓存命中）。"""

    @pytest.mark.asyncio
    async def test_retrieval_failure_records_run(self, authenticated_client, mock_user):
        """检索抛异常：写入一行 retrieval_failed 记录。"""
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        with patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create, \
             patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.add_message", new_callable=AsyncMock), \
             patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route, \
             patch("app.routers.chat.retrieve_context", new_callable=AsyncMock) as mock_context, \
             patch("app.services.chat_helpers.record_qa_run", new_callable=AsyncMock) as mock_record, \
             patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
            mock_create.return_value = mock_conv
            mock_route.return_value = (
                QueryAnalysis("test query", "concept", True, True, False, False, False, False, False, "normal", 0.9, None, ("test",)),
                RetrievalPlan("test query", True, True, False, False, False, False, False, "concept", "normal", 0.9, "test"),
            )
            mock_context.side_effect = RuntimeError("db down")
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

            response = authenticated_client.get(
                "/chat/stream?query=hello",
                headers={"Accept": "text/event-stream"},
            )

        assert response.status_code == 200
        assert "data: [ERROR] 检索失败" in response.text
        fields = mock_record.await_args.args[0]
        assert fields["status"] == "retrieval_failed"
        assert fields["error"] == "检索失败，请稍后重试"
        # 计划含本地检索 → 映射为 literature（本地检索必属文献类）
        assert fields["intent_category"] == "literature"

    @pytest.mark.asyncio
    async def test_cache_hit_records_run(self, authenticated_client, mock_user):
        """缓存命中：写入一行 cached 记录且 cache_hit=True。"""
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        mock_cache = MagicMock()
        mock_cache.get_json = AsyncMock(return_value={"answer": "缓存回答"})
        mock_cache.set_json = AsyncMock()

        with patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create, \
             patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.add_message", new_callable=AsyncMock), \
             patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route, \
             patch("app.routers.chat.get_search_cache", return_value=mock_cache), \
             patch("app.services.chat_helpers.record_qa_run", new_callable=AsyncMock) as mock_record, \
             patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
            mock_create.return_value = mock_conv
            mock_route.return_value = (
                QueryAnalysis("test query", "concept", False, False, False, False, False, False, False, "normal", 0.9, None, ("test",)),
                RetrievalPlan("test query", False, False, False, False, False, False, False, "concept", "normal", 0.9, "test"),
            )
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

            response = authenticated_client.get(
                "/chat/stream?query=hello",
                headers={"Accept": "text/event-stream"},
            )

        assert response.status_code == 200
        assert "缓存回答" in response.text
        fields = mock_record.await_args.args[0]
        assert fields["status"] == "cached"
        assert fields["cache_hit"] is True


class TestQaMetrics:
    """在线指标聚合计算。"""

    @staticmethod
    def _db_with_runs(runs):
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = runs
        mock_db = AsyncMock()
        mock_db.execute.return_value = mock_result
        return mock_db

    @pytest.mark.asyncio
    async def test_metrics_aggregation(self):
        """已知数据下的百分比与分位数。"""
        runs = [
            _make_run(total_ms=100, cache_hit=True, status="cached", validation_passed=None),
            _make_run(total_ms=200, no_context=True, validation_passed=None),
            _make_run(total_ms=300, validation_passed=False, validation_issues=["x"]),
            _make_run(total_ms=400, status="stopped", validation_passed=True),
        ]
        metrics = await compute_qa_metrics(self._db_with_runs(runs), days=7)

        assert metrics["total"] == 4
        assert metrics["cache_hit_rate"] == 0.25
        assert metrics["no_context_rate"] == 0.25
        assert metrics["validated_count"] == 2
        assert metrics["validation_failure_rate"] == 0.5
        assert metrics["stop_rate"] == 0.25
        assert metrics["p50_ms"] == 200
        assert metrics["p95_ms"] == 400
        assert metrics["status_dist"] == {"cached": 1, "completed": 2, "stopped": 1}
        assert metrics["direction_dist"] == {"object_detection": 4}

    @pytest.mark.asyncio
    async def test_metrics_degraded_and_stage_latencies(self):
        """检索降级计数与分环节延迟、上下文构成均值。"""
        runs = [
            _make_run(
                total_ms=1000,
                retrieval_degraded=True,
                retrieve_ms=100,
                first_token_ms=900,
                chunks_count=4,
                wiki_count=2,
                web_papers_count=0,
            ),
            _make_run(total_ms=2000, retrieve_ms=300, first_token_ms=1500, chunks_count=2),
            _make_run(
                total_ms=3000,
                status="retrieval_failed",
                retrieve_ms=None,
                chunks_count=0,
                wiki_count=0,
                web_papers_count=0,
            ),
        ]
        metrics = await compute_qa_metrics(self._db_with_runs(runs), days=7)

        assert metrics["degraded_count"] == 1
        assert metrics["degraded_rate"] == 1 / 3
        # 分环节延迟只统计有值的请求
        assert metrics["retrieve_p50_ms"] == 100
        assert metrics["retrieve_p95_ms"] == 300
        assert metrics["first_token_p50_ms"] == 900
        assert metrics["first_token_p95_ms"] == 1500
        # 上下文构成只统计有检索命中的请求（前两条；第二条沿用默认 wiki=1/论文=2）
        assert metrics["avg_chunks"] == 3.0
        assert metrics["avg_wiki"] == 1.5
        assert metrics["avg_web_papers"] == 1.0

    @pytest.mark.asyncio
    async def test_metrics_empty(self):
        """无数据时比率为 0、分位数为 None，不抛除零。"""
        metrics = await compute_qa_metrics(self._db_with_runs([]), days=7)
        assert metrics["total"] == 0
        assert metrics["cache_hit_rate"] == 0.0
        assert metrics["degraded_count"] == 0
        assert metrics["degraded_rate"] == 0.0
        assert metrics["p50_ms"] is None
        assert metrics["p95_ms"] is None
        assert metrics["retrieve_p50_ms"] is None
        assert metrics["first_token_p50_ms"] is None
        assert metrics["avg_chunks"] is None

    def test_percentile_nearest_rank(self):
        from app.services.qa_run_service import _percentile

        assert _percentile([100, 200, 300], 0.5) == 200
        assert _percentile([100, 200, 300], 0.95) == 300
        assert _percentile([100, 200, 300, 400], 0.5) == 200
        assert _percentile([42], 0.95) == 42
        assert _percentile([], 0.5) is None


class TestQaRunsPages:
    """问答观测页面端点。"""

    def test_pages_require_auth(self):
        """未登录访问观测页应返回 401/403。"""
        from app.dependencies import get_current_user

        app.dependency_overrides.clear()

        async def _reject():
            from fastapi import HTTPException

            raise HTTPException(status_code=401, detail="未认证")

        app.dependency_overrides[get_current_user] = _reject
        client = TestClient(app)
        try:
            for url in ["/qa-runs", "/qa-runs/metrics", f"/qa-runs/{uuid4()}"]:
                response = client.get(url)
                assert response.status_code in (401, 403), url
        finally:
            app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_list_page(self, authenticated_client):
        run = _make_run()
        with patch("app.routers.qa_runs.list_qa_runs", new_callable=AsyncMock) as mock_list:
            mock_list.return_value = ([run], 1)
            response = authenticated_client.get("/qa-runs")

        assert response.status_code == 200
        assert "什么是 YOLO？" in response.text
        assert "问答观测" in response.text

    @pytest.mark.asyncio
    async def test_htmx_filters_passed_through(self, authenticated_client):
        """筛选参数透传到查询层。"""
        run = _make_run()
        with patch("app.routers.qa_runs.list_qa_runs", new_callable=AsyncMock) as mock_list:
            mock_list.return_value = ([run], 1)
            response = authenticated_client.get(
                "/qa-runs/htmx?direction=object_detection&status=failed"
                "&validation_failed=true&page=2"
            )

        assert response.status_code == 200
        kwargs = mock_list.await_args.kwargs
        assert kwargs["direction"] == "object_detection"
        assert kwargs["status"] == "failed"
        assert kwargs["validation_failed"] is True
        assert kwargs["page"] == 2

    @pytest.mark.asyncio
    async def test_detail_page(self, authenticated_client):
        run = _make_run(validation_passed=False, validation_issues=["编造了来源"])
        with patch("app.routers.qa_runs.get_qa_run", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = run
            response = authenticated_client.get(f"/qa-runs/{run.id}")

        assert response.status_code == 200
        assert "知识库《YOLO 素材摘要》" in response.text
        assert "编造了来源" in response.text

    @pytest.mark.asyncio
    async def test_detail_not_found(self, authenticated_client):
        with patch("app.routers.qa_runs.get_qa_run", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = None
            response = authenticated_client.get(f"/qa-runs/{uuid4()}")

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_metrics_page(self, authenticated_client):
        metrics = {
            "days": 7,
            "total": 4,
            "cache_hit_rate": 0.25,
            "no_context_rate": 0.1,
            "degraded_count": 1,
            "degraded_rate": 0.25,
            "validated_count": 2,
            "validation_failure_rate": 0.5,
            "stop_rate": 0.05,
            "p50_ms": 200,
            "p95_ms": 400,
            "retrieve_p50_ms": 100,
            "retrieve_p95_ms": 300,
            "first_token_p50_ms": 900,
            "first_token_p95_ms": 1500,
            "avg_chunks": 3.0,
            "avg_wiki": 1.0,
            "avg_web_papers": 2.0,
            "status_dist": {"completed": 3, "cached": 1},
            "direction_dist": {"object_detection": 4},
            "status_labels": {"completed": "已完成", "cached": "缓存命中"},
        }
        with patch("app.routers.qa_runs.compute_qa_metrics", new_callable=AsyncMock) as mock_m:
            mock_m.return_value = metrics
            response = authenticated_client.get("/qa-runs/metrics")

        assert response.status_code == 200
        assert "缓存命中率" in response.text
        assert "已完成" in response.text


class TestRunEventEmission:
    """SSE [RUN] 事件下发。"""

    @staticmethod
    def _run_info() -> dict:
        return {
            "t0": time.perf_counter(),
            "request_id": "req-run-event",
            "user_id": uuid4(),
            "conversation_id": uuid4(),
            "research_direction": "object_detection",
            "query": "问题",
            "include_web": True,
            "cache_hit": False,
            "no_context": False,
            "chunks_count": 2,
            "wiki_count": 1,
            "web_papers_count": 3,
        }

    @staticmethod
    def _patches(mock_session_factory):
        mock_session = AsyncMock()
        mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

    @staticmethod
    def _extract_run_payload(events):
        import json as _json

        for event in events:
            if event.startswith("data: [RUN] "):
                return _json.loads(event[len("data: [RUN] "):])
        return None

    @pytest.mark.asyncio
    async def test_run_event_on_completed(self):
        """正常完成：[DONE] 前下发 [RUN]，字段正确，消息落库带 request_id。"""
        from app.routers.chat import _stream_answer_for_conversation

        async def fake_stream_answer(*args, **kwargs):
            yield "回答"

        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.AsyncSessionLocal"
        ) as mock_session_factory, patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ) as mock_add, patch(
            "app.services.chat_helpers.record_qa_run", new_callable=AsyncMock
        ):
            self._patches(mock_session_factory)
            events = [
                event
                async for event in _stream_answer_for_conversation(
                    uuid4(), "问题", [], [], run_info=self._run_info()
                )
            ]

        payload = self._extract_run_payload(events)
        assert payload is not None
        assert payload["status"] == "completed"
        assert payload["chunks_count"] == 2
        assert payload["wiki_count"] == 1
        assert payload["web_papers_count"] == 3
        assert payload["cache_hit"] is False
        assert payload["run_id"]
        # [RUN] 在 [DONE] 之前
        assert events[-1] == "data: [DONE]\n\n"
        assert mock_add.await_args.kwargs["request_id"] == "req-run-event"

    @pytest.mark.asyncio
    async def test_run_event_on_stopped(self):
        """用户停止：下发 status=stopped 的 [RUN]。"""
        from app.routers.chat import _stream_answer_for_conversation

        async def fake_stream_answer(*args, **kwargs):
            yield "部分"

        stop_signal = MagicMock()
        stop_signal.check = AsyncMock(side_effect=[False, True, True])
        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.AsyncSessionLocal"
        ) as mock_session_factory, patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ), patch(
            "app.services.chat_helpers.record_qa_run", new_callable=AsyncMock
        ):
            self._patches(mock_session_factory)
            events = [
                event
                async for event in _stream_answer_for_conversation(
                    uuid4(), "问题", [], [], stop_signal=stop_signal,
                    run_info=self._run_info(),
                )
            ]

        payload = self._extract_run_payload(events)
        assert payload is not None
        assert payload["status"] == "stopped"

    @pytest.mark.asyncio
    async def test_cache_hit_emits_run_event(self, authenticated_client, mock_user):
        """缓存命中路径：SSE 含 [RUN]（status=cached），缓存消息落库带 request_id。"""
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        mock_cache = MagicMock()
        mock_cache.get_json = AsyncMock(return_value={"answer": "缓存回答"})
        mock_cache.set_json = AsyncMock()

        with patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create, \
             patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.add_message", new_callable=AsyncMock) as mock_add, \
             patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route, \
             patch("app.routers.chat.get_search_cache", return_value=mock_cache), \
             patch("app.services.chat_helpers.record_qa_run", new_callable=AsyncMock), \
             patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
            mock_create.return_value = mock_conv
            mock_route.return_value = (
                QueryAnalysis("test query", "concept", False, False, False, False, False, False, False, "normal", 0.9, None, ("test",)),
                RetrievalPlan("test query", False, False, False, False, False, False, False, "concept", "normal", 0.9, "test"),
            )
            self._patches(mock_session_factory)

            response = authenticated_client.get(
                "/chat/stream?query=hello&request_id=req-cache-1",
                headers={"Accept": "text/event-stream"},
            )

        assert response.status_code == 200
        assert "data: [RUN] " in response.text
        assert '"status": "cached"' in response.text
        # 缓存回答落库带 request_id
        cached_calls = [
            c for c in mock_add.await_args_list
            if c.args[2] == "assistant"
        ]
        assert cached_calls
        assert cached_calls[0].kwargs["request_id"] == "req-cache-1"


class TestQaRunByRequest:
    """by-request 跳转端点。"""

    @pytest.mark.asyncio
    async def test_found_redirects_to_detail(self, authenticated_client):
        run = _make_run()
        with patch(
            "app.routers.qa_runs.get_qa_run_by_request_id", new_callable=AsyncMock
        ) as mock_get:
            mock_get.return_value = run
            response = authenticated_client.get(
                "/qa-runs/by-request/req-1", follow_redirects=False
            )

        assert response.status_code == 303
        assert response.headers["location"] == f"/qa-runs/{run.id}"

    @pytest.mark.asyncio
    async def test_missing_redirects_to_list_with_notice(self, authenticated_client):
        with patch(
            "app.routers.qa_runs.get_qa_run_by_request_id", new_callable=AsyncMock
        ) as mock_get:
            mock_get.return_value = None
            response = authenticated_client.get(
                "/qa-runs/by-request/req-x", follow_redirects=False
            )

        assert response.status_code == 303
        assert response.headers["location"].startswith("/qa-runs?notice=")


class TestHistoryMessageRunLink:
    """历史消息渲染"查看观测"按钮（点击打开观测弹窗）。"""

    @pytest.mark.asyncio
    async def test_assistant_message_with_request_id_shows_link(
        self, authenticated_client, mock_user
    ):
        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        msg = MagicMock()
        msg.role = "assistant"
        msg.content = "历史回答"
        msg.citations = []
        msg.request_id = "req-history-1"

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock) as mock_conv_get, \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock) as mock_msgs:
            mock_conv_get.return_value = mock_conv
            mock_msgs.return_value = [msg]
            response = authenticated_client.get(f"/chat/conversations/{conv_id}")

        assert response.status_code == 200
        assert 'data-request-id="req-history-1"' in response.text
        assert "qa-run-open-btn" in response.text
        # 不再渲染跳转新标签页的链接
        assert "/qa-runs/by-request/req-history-1" not in response.text

    @pytest.mark.asyncio
    async def test_assistant_message_without_request_id_hides_link(
        self, authenticated_client, mock_user
    ):
        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        msg = MagicMock()
        msg.role = "assistant"
        msg.content = "历史回答"
        msg.citations = []
        msg.request_id = None

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock) as mock_conv_get, \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock) as mock_msgs:
            mock_conv_get.return_value = mock_conv
            mock_msgs.return_value = [msg]
            response = authenticated_client.get(f"/chat/conversations/{conv_id}")

        assert response.status_code == 200
        assert "qa-run-open-btn" not in response.text


class TestQaRunJsonEndpoints:
    """观测弹窗 JSON 接口：完整字段与本人可见隔离。"""

    @pytest.mark.asyncio
    async def test_detail_json_owner_gets_full_data(self, authenticated_client, mock_user):
        run = _make_run(
            user_id=mock_user.id,
            validation_passed=False,
            validation_issues=["编造了来源"],
            error="检索失败，请稍后重试",
        )
        with patch(
            "app.routers.qa_runs.get_qa_run", new_callable=AsyncMock
        ) as mock_get:
            mock_get.return_value = run
            response = authenticated_client.get(f"/qa-runs/{run.id}/json")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == str(run.id)
        assert data["request_id"] == "req-1"
        assert data["query"] == "什么是 YOLO？"
        assert data["status"] == "completed"
        assert data["direction_label"]
        assert data["context_titles"] == run.context_titles
        assert data["validation_passed"] is False
        assert data["validation_issues"] == ["编造了来源"]
        assert data["error"] == "检索失败，请稍后重试"
        assert data["total_ms"] == 3200

    @pytest.mark.asyncio
    async def test_detail_json_other_user_forbidden(self, authenticated_client):
        run = _make_run(user_id=uuid4())
        with patch(
            "app.routers.qa_runs.get_qa_run", new_callable=AsyncMock
        ) as mock_get:
            mock_get.return_value = run
            response = authenticated_client.get(f"/qa-runs/{run.id}/json")

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_detail_json_missing_returns_404(self, authenticated_client):
        with patch(
            "app.routers.qa_runs.get_qa_run", new_callable=AsyncMock
        ) as mock_get:
            mock_get.return_value = None
            response = authenticated_client.get(f"/qa-runs/{uuid4()}/json")

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_by_request_json_owner_gets_full_data(
        self, authenticated_client, mock_user
    ):
        run = _make_run(user_id=mock_user.id)
        with patch(
            "app.routers.qa_runs.get_qa_run_by_request_id", new_callable=AsyncMock
        ) as mock_get:
            mock_get.return_value = run
            response = authenticated_client.get("/qa-runs/by-request/req-1/json")

        assert response.status_code == 200
        assert response.json()["id"] == str(run.id)

    @pytest.mark.asyncio
    async def test_by_request_json_other_user_forbidden(self, authenticated_client):
        run = _make_run(user_id=uuid4())
        with patch(
            "app.routers.qa_runs.get_qa_run_by_request_id", new_callable=AsyncMock
        ) as mock_get:
            mock_get.return_value = run
            response = authenticated_client.get("/qa-runs/by-request/req-1/json")

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_by_request_json_missing_returns_404(self, authenticated_client):
        with patch(
            "app.routers.qa_runs.get_qa_run_by_request_id", new_callable=AsyncMock
        ) as mock_get:
            mock_get.return_value = None
            response = authenticated_client.get("/qa-runs/by-request/req-x/json")

        assert response.status_code == 404


class TestQaFeedback:
    """问答反馈 API：本人可反馈、他人 404、非法值 422。"""

    @staticmethod
    def _make_run(user_id):
        from unittest.mock import MagicMock

        from app.models.qa_run import QaRun

        run = MagicMock(spec=QaRun)
        run.id = "00000000-0000-0000-0000-00000000f00d"
        run.user_id = user_id
        run.feedback = None
        run.feedback_reason = None
        run.feedback_note = None
        run.feedback_at = None
        return run

    @pytest.mark.asyncio
    async def test_feedback_recorded_for_owner(self, authenticated_client, mock_user):
        from unittest.mock import AsyncMock, MagicMock, patch

        run = self._make_run(mock_user.id)

        async def _fake_execute(stmt, *a, **kw):
            result = MagicMock()
            result.scalar_one_or_none.return_value = run
            return result

        mock_db = AsyncMock()
        mock_db.execute = _fake_execute
        mock_db.commit = AsyncMock()
        mock_db.refresh = AsyncMock()

        with patch("app.database.get_db"):
            pass

        from app.routers.qa_runs import submit_qa_feedback

        result = await submit_qa_feedback(
            run.id,
            feedback="helpful",
            reason=None,
            note="回答很专业",
            db=mock_db,
            current_user=mock_user,
        )

        assert result["feedback"] == "helpful"
        assert run.feedback == "helpful"
        assert run.feedback_note == "回答很专业"
        assert run.feedback_at is not None
        mock_db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_feedback_rejected_for_other_user(self, authenticated_client, mock_user):
        import uuid as uuid_mod

        from fastapi import HTTPException

        from app.routers.qa_runs import submit_qa_feedback

        other_id = uuid_mod.uuid4()
        run = self._make_run(other_id)

        mock_db = AsyncMock()
        result_mock = MagicMock()
        result_mock.scalar_one_or_none.return_value = run
        mock_db.execute = AsyncMock(return_value=result_mock)

        with pytest.raises(HTTPException) as exc_info:
            await submit_qa_feedback(
                run.id,
                feedback="helpful",
                reason=None,
                note=None,
                db=mock_db,
                current_user=mock_user,
            )

        assert exc_info.value.status_code == 404
        mock_db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_feedback_invalid_value_rejected(self, authenticated_client, mock_user):
        from fastapi import HTTPException

        from app.routers.qa_runs import submit_qa_feedback

        with pytest.raises(HTTPException) as exc_info:
            await submit_qa_feedback(
                "00000000-0000-0000-0000-00000000f00d",
                feedback="amazing",
                reason=None,
                note=None,
                db=AsyncMock(),
                current_user=mock_user,
            )

        assert exc_info.value.status_code == 422


class TestMetricsPageRendering:
    """指标页渲染：error_stage 分布与反馈卡片。"""

    @pytest.mark.asyncio
    async def test_metrics_page_renders_with_error_stages(self, authenticated_client, mock_user):
        fake_metrics = {
            "days": 7,
            "total": 2,
            "cache_hit_rate": 0.0,
            "no_context_rate": 0.0,
            "degraded_count": 0,
            "degraded_rate": 0.0,
            "validated_count": 0,
            "validation_failure_rate": 0.0,
            "stop_rate": 0.0,
            "feedback_count": 1,
            "feedback_helpful_rate": 1.0,
            "error_stage_dist": {"retrieval": 2, "generation": 1},
            "p50_ms": 100,
            "p95_ms": 200,
            "retrieve_p50_ms": 50,
            "retrieve_p95_ms": 80,
            "first_token_p50_ms": 400,
            "first_token_p95_ms": 600,
            "avg_chunks": 2.0,
            "avg_wiki": 1.0,
            "avg_web_papers": 0.0,
            "status_dist": {},
            "direction_dist": {},
            "status_labels": {},
        }
        with patch(
            "app.routers.qa_runs.compute_qa_metrics",
            new=AsyncMock(return_value=fake_metrics),
        ):
            response = authenticated_client.get("/qa-runs/metrics")

        assert response.status_code == 200
        assert "retrieval：2" in response.text
        assert "generation：1" in response.text
        assert "好评率" in response.text
