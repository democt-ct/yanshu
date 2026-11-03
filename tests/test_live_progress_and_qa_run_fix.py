"""A/B 修复回归：问答记录过滤埋点键；实时进度事件先于结果事件。"""

import json
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.services.qa_run_service import filter_qa_run_fields


class TestQaRunFieldFilter:
    """阶段 1 埋点键（generate_ms 等）不得再炸掉 qa_runs 写入（生产事故回归）。"""

    def test_instrumentation_keys_are_dropped(self):
        fields = {
            "request_id": "r1",
            "user_id": uuid4(),
            "status": "completed",
            "generate_ms": 37271,
            "validate_ms": 4055,
            "persist_ms": 9,
        }

        filtered = filter_qa_run_fields(fields)

        assert set(filtered) == {"request_id", "user_id", "status"}

    def test_real_columns_survive(self):
        fields = {"first_token_ms": 5124, "total_ms": 64843, "retrieve_ms": 11520}
        assert filter_qa_run_fields(fields) == fields

    def test_unknown_future_keys_are_dropped_too(self):
        assert filter_qa_run_fields({"totally_new_key": 1, "status": "ok"}) == {"status": "ok"}


@pytest.fixture
def mock_user():
    from uuid import UUID

    from app.models.user import User

    user = MagicMock(spec=User)
    user.id = UUID("550e8400-e29b-41d4-a716-446655440000")
    user.email = "test@example.com"
    user.role = "student"
    user.research_direction = "computer_vision"
    return user


@pytest.fixture
def authenticated_client(mock_user):
    from fastapi.testclient import TestClient

    from app.dependencies import get_current_user
    from app.main import app

    async def _mock_get_current_user():
        return mock_user

    app.dependency_overrides[get_current_user] = _mock_get_current_user
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


class TestLiveProgressEvents:
    """实时进度（B 修复）：长耗时段开始前先发 running 事件，且先于结果事件。"""

    @pytest.mark.asyncio
    async def test_running_traces_precede_result_traces(self, authenticated_client):
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        mock_conv = MagicMock()
        mock_conv.id = uuid4()
        mock_conv.document_ids = []

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.record_qa_run", new_callable=AsyncMock), \
             patch("app.routers.chat.add_message", new_callable=AsyncMock), \
             patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route, \
             patch("app.routers.chat.embed_texts", new_callable=AsyncMock, return_value=[[0.1]]), \
             patch("app.routers.chat.retrieve_context", new_callable=AsyncMock, return_value=([], [])), \
             patch("app.routers.chat.retrieve_general_web_results", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat._stream_answer_for_conversation") as mock_stream, \
             patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
            mock_route.return_value = (
                QueryAnalysis("q", "concept", True, True, True, False, False, False, False, "normal", 0.9, None, ("t",)),
                RetrievalPlan("q", True, True, True, False, False, True, False, "concept", "normal", 0.9, "t"),
            )
            session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

            async def _fake_stream():
                yield "data: \"hi\"\n\n"
                yield "data: [DONE]\n\n"

            mock_stream.return_value = _fake_stream()

            response = authenticated_client.get(
                "/chat/stream?query=q&trace=1",
                headers={"Accept": "text/event-stream"},
            )

        body = response.text
        running_events = [line for line in body.splitlines() if line.startswith("data: [TRACE]")]
        parsed = [json.loads(line[len("data: [TRACE] "):]) for line in running_events]
        statuses = [(p["step"], p["status"]) for p in parsed]

        assert ("intent", "running") in statuses, "意图分析前应先发 running 事件"
        assert ("retrieval", "running") in statuses, "检索前应先发 running 事件"
        # running 必须先于同一步骤的结果事件出现
        assert statuses.index(("intent", "running")) < statuses.index(("intent", "ok"))
        assert statuses.index(("retrieval", "running")) < statuses.index(("retrieval", "ok"))
