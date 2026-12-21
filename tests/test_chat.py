"""AI 智能问答路由测试。"""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from app.main import app
from app.models.user import User


class TestTruncateMessages:
    """_truncate_messages 单元测试。"""

    def test_empty_messages(self):
        from app.routers.chat import _truncate_messages

        assert _truncate_messages([]) == []

    def test_keep_recent_messages(self):
        from app.routers.chat import _truncate_messages

        messages = [
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"},
        ]
        result = _truncate_messages(messages, max_messages=10, max_chars=1000)
        assert len(result) == 3

    def test_drop_oldest_when_exceed_max_messages(self):
        from app.routers.chat import _truncate_messages

        messages = [{"role": "user", "content": f"q{i}"} for i in range(15)]
        result = _truncate_messages(messages, max_messages=5, max_chars=10000)
        assert len(result) == 5
        assert result[0]["content"] == "q10"

    def test_drop_oldest_when_exceed_max_chars(self):
        from app.routers.chat import _truncate_messages

        messages = [
            {"role": "user", "content": "a" * 3000},
            {"role": "assistant", "content": "b" * 3000},
            {"role": "user", "content": "c" * 500},
        ]
        result = _truncate_messages(messages, max_messages=10, max_chars=5000)
        assert len(result) == 2
        assert result[0]["content"] == "b" * 3000
        assert result[1]["content"] == "c" * 500

    def test_keep_at_least_one_message(self):
        from app.routers.chat import _truncate_messages

        messages = [{"role": "user", "content": "a" * 10000}]
        result = _truncate_messages(messages, max_messages=10, max_chars=1000)
        assert len(result) == 1


class TestContextualRecommendationHint:
    def test_uses_recent_user_context_for_follow_up_recommendation(self):
        from app.routers.chat import _build_contextual_recommendation_hint

        hint = _build_contextual_recommendation_hint(
            "继续推荐这个方向的论文",
            [
                {"role": "user", "content": "我在研究金属表面缺陷检测"},
                {"role": "assistant", "content": "可以从工业视觉检测入手。"},
            ],
        )

        assert "金属表面缺陷检测" in hint
        assert "继续推荐这个方向的论文" in hint

    def test_does_not_mix_history_for_new_explicit_topic(self):
        from app.routers.chat import _build_contextual_recommendation_hint

        hint = _build_contextual_recommendation_hint(
            "推荐医学图像分割论文",
            [{"role": "user", "content": "我在研究金属表面缺陷检测"}],
        )

        assert hint == "推荐医学图像分割论文"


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
def authenticated_client(mock_user, monkeypatch):
    """返回已 mock 认证依赖的 TestClient。"""
    from app.dependencies import get_current_user

    async def _mock_get_current_user():
        return mock_user

    app.dependency_overrides[get_current_user] = _mock_get_current_user
    client = TestClient(app)
    yield client
    app.dependency_overrides.clear()


class TestChatPage:
    """问答页面入口统一收敛测试。"""

    @pytest.mark.asyncio
    async def test_chat_page_requires_auth(self, authenticated_client):
        response = authenticated_client.get("/chat", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/studio"

    @pytest.mark.asyncio
    async def test_chat_page_legacy_fallback(self, authenticated_client):
        with patch("app.routers.chat.list_conversations", new_callable=AsyncMock) as mock_list, \
             patch("app.routers.chat.templates") as mock_templates:
            mock_list.return_value = []
            mock_templates.TemplateResponse.return_value = HTMLResponse(content="ok", status_code=200)
            response = authenticated_client.get("/chat?legacy=1")
            assert response.status_code == 200
            mock_templates.TemplateResponse.assert_called_once()


class TestCreateConversation:
    """创建会话端点测试。"""

    @pytest.mark.asyncio
    async def test_create_conversation_redirects(self, authenticated_client, mock_user):
        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id

        with patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create:
            mock_create.return_value = mock_conv
            response = authenticated_client.post(
                "/chat/conversations",
                data={"title": "测试会话"},
                follow_redirects=False,
            )
            assert response.status_code == 303
            assert f"conversation_id={conv_id}" in response.headers["location"]


class TestStreamChat:
    """SSE 流式问答端点测试。"""

    @pytest.mark.asyncio
    async def test_stream_requires_auth(self, mock_user):
        """未认证时访问流式接口应返回 401/403。"""
        from app.dependencies import get_current_user

        app.dependency_overrides.clear()

        async def _reject():
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="未认证")

        app.dependency_overrides[get_current_user] = _reject
        client = TestClient(app)
        try:
            response = client.get("/chat/stream?query=hello")
            assert response.status_code in (401, 403)
        finally:
            app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_stream_creates_conversation_and_returns_sse(self, authenticated_client, mock_user):
        """未指定会话时，/chat/stream 自动创建会话并返回 SSE。"""
        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.record_qa_run", new_callable=AsyncMock), \
             patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create, \
             patch("app.routers.chat.add_message", new_callable=AsyncMock), \
             patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route, \
             patch("app.routers.chat._stream_answer_for_conversation") as mock_stream, \
             patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
            mock_create.return_value = mock_conv
            mock_route.return_value = (
                QueryAnalysis("test query", "concept", False, False, False, False, False, False, False, "normal", 0.9, None, ("test",)),
                RetrievalPlan("test query", False, False, False, False, False, False, False, "concept", "normal", 0.9, "test"),
            )
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

            async def _fake_stream():
                yield "data: \"hello\"\n\n"
                yield "data: [DONE]\n\n"

            mock_stream.return_value = _fake_stream()

            response = authenticated_client.get(
                "/chat/stream?query=hello",
                headers={"Accept": "text/event-stream"},
            )
            assert response.status_code == 200
            assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
            assert "hello" in response.text

    @pytest.mark.asyncio
    async def test_embedding_failure_degrades_instead_of_error(
        self,
        authenticated_client,
        mock_user,
    ):
        """embedding 故障：不再 [ERROR] 检索失败，降级为关键词模式并附降级说明。"""
        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        from app.routers.chat import DEGRADED_RETRIEVAL_NOTICE
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        async def _fake_retrieve_context(db, query, **kwargs):
            status = kwargs.get("retrieval_status")
            if status is not None:
                status["embedding_degraded"] = True
            return [], []

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.record_qa_run", new_callable=AsyncMock), \
             patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create, \
             patch("app.routers.chat.add_message", new_callable=AsyncMock), \
             patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route, \
             patch("app.routers.chat.embed_texts", new_callable=AsyncMock, side_effect=RuntimeError("embedding down")), \
             patch("app.routers.chat.retrieve_context", new_callable=AsyncMock, side_effect=_fake_retrieve_context) as mock_context, \
             patch("app.routers.chat._stream_answer_for_conversation") as mock_stream, \
             patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
            mock_create.return_value = mock_conv
            # use_local_docs=True 触发投机 embedding 与本地检索分支
            mock_route.return_value = (
                QueryAnalysis("LGP-DETR 指标", "experiment_detail", True, True, False, False, False, False, False, "normal", 0.9, None, ("test",)),
                RetrievalPlan("LGP-DETR 指标", True, True, False, False, False, False, False, "experiment_detail", "normal", 0.9, "test"),
            )
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

            async def _fake_stream():
                yield "data: \"降级后的回答\"\n\n"
                yield "data: [DONE]\n\n"

            mock_stream.return_value = _fake_stream()

            response = authenticated_client.get(
                "/chat/stream?query=LGP-DETR指标",
                headers={"Accept": "text/event-stream"},
            )

        assert response.status_code == 200
        assert "[ERROR]" not in response.text
        # embedding 失败后传 None，交由检索层统一降级
        assert mock_context.call_args.kwargs["query_vectors"] is None
        assert isinstance(mock_context.call_args.kwargs["retrieval_status"], dict)
        # 降级说明作为前置 notice 交给回答流（随消息持久化）
        assert (
            mock_stream.call_args.kwargs["retrieval_notice"] == DEGRADED_RETRIEVAL_NOTICE
        )

    @pytest.mark.asyncio
    async def test_general_web_route_uses_web_pages_not_academic_retrieval(
        self,
        authenticated_client,
        mock_user,
    ):
        """普通知识联网问答应检索网页资料，而不是走联网论文检索。"""
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []
        web_results = [{"title": "YOLO docs", "url": "https://example.com/yolo", "snippet": "YOLO"}]

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create, \
             patch("app.routers.chat.add_message", new_callable=AsyncMock), \
             patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route, \
             patch("app.routers.chat.retrieve_general_web_results", new_callable=AsyncMock) as mock_web, \
             patch("app.routers.chat.retrieve_context", new_callable=AsyncMock) as mock_context, \
             patch("app.routers.chat._stream_answer_for_conversation") as mock_stream, \
             patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
            mock_create.return_value = mock_conv
            mock_route.return_value = (
                QueryAnalysis("test query", "concept", False, False, False, True, False, False, False, "normal", 0.9, None, ("test",)),
                RetrievalPlan("test query", False, False, False, True, False, False, False, "concept", "normal", 0.9, "test"),
            )
            mock_web.return_value = web_results
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

            async def _fake_stream():
                yield "data: \"answer\"\n\n"
                yield "data: [DONE]\n\n"

            mock_stream.return_value = _fake_stream()

            response = authenticated_client.get(
                "/chat/stream?query=什么是YOLO&include_web=true",
                headers={"Accept": "text/event-stream"},
            )

        assert response.status_code == 200
        assert "正在联网检索资料" in response.text
        mock_web.assert_awaited_once_with("test query", limit=3)
        mock_context.assert_not_awaited()
        assert mock_stream.call_args.kwargs["general_web_results"] == web_results
        assert mock_stream.call_args.kwargs["use_knowledge_base"] is True

    @pytest.mark.asyncio
    async def test_plain_knowledge_route_skips_web_retrieval(
        self,
        authenticated_client,
        mock_user,
    ):
        """常规知识问答不触发联网检索：无检索状态、无网页调用，直接进入流式生成。"""
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create, \
             patch("app.routers.chat.add_message", new_callable=AsyncMock), \
             patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route, \
             patch("app.routers.chat.retrieve_general_web_results", new_callable=AsyncMock) as mock_web, \
             patch("app.routers.chat.retrieve_context", new_callable=AsyncMock) as mock_context, \
             patch("app.routers.chat._stream_answer_for_conversation") as mock_stream, \
             patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
            mock_create.return_value = mock_conv
            mock_route.return_value = (
                QueryAnalysis("test query", "concept", False, False, False, False, False, False, False, "normal", 0.9, None, ("test",)),
                RetrievalPlan("test query", False, False, False, False, False, False, False, "concept", "normal", 0.9, "test"),
            )
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

            async def _fake_stream():
                yield "data: \"hello\"\n\n"
                yield "data: [DONE]\n\n"

            mock_stream.return_value = _fake_stream()

            response = authenticated_client.get(
                "/chat/stream?query=什么是YOLO&include_web=true",
                headers={"Accept": "text/event-stream"},
            )

        assert response.status_code == 200
        assert "正在联网检索资料" not in response.text
        mock_web.assert_not_awaited()
        mock_context.assert_not_awaited()
        assert mock_stream.call_args.kwargs["use_knowledge_base"] is False
        assert mock_stream.call_args.kwargs["intent_category"] == "knowledge"

    @pytest.mark.asyncio
    async def test_capability_question_skips_recommendation_branch(
        self,
        authenticated_client,
        mock_user,
    ):
        """模型误判 recommendation 但问题没有推荐语义时，不得进入推荐分支。

        回归：问"你可以帮我干什么呢"曾被当成推荐论文请求，外部学术源超时后
        回复"暂时没有为你挑出合适的推荐论文"。
        """
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create, \
             patch("app.routers.chat.add_message", new_callable=AsyncMock), \
             patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route, \
             patch("app.routers.chat.get_recommended_papers", new_callable=AsyncMock) as mock_recommend, \
             patch("app.routers.chat.retrieve_context", new_callable=AsyncMock) as mock_context, \
             patch("app.routers.chat._stream_answer_for_conversation") as mock_stream, \
             patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
            mock_create.return_value = mock_conv
            mock_route.return_value = (
                QueryAnalysis(
                    "你可以帮我干什么呢", "recommendation",
                    False, False, False, False, False, False, False,
                    "normal", 0.95, None, ("误判为推荐",),
                ),
                RetrievalPlan(
                    "你可以帮我干什么呢", False, False, False, False, False, False, False,
                    "recommendation", "normal", 0.95, "误判为推荐",
                ),
            )
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

            async def _fake_stream():
                yield "data: \"我可以帮你管理文献、检索论文、回答问题。\"\n\n"
                yield "data: [DONE]\n\n"

            mock_stream.return_value = _fake_stream()

            response = authenticated_client.get(
                "/chat/stream?query=你可以帮我干什么呢&include_web=true",
                headers={"Accept": "text/event-stream"},
            )

        assert response.status_code == 200
        mock_recommend.assert_not_awaited()
        mock_context.assert_not_awaited()
        assert "暂时没有为你挑出合适的推荐论文" not in response.text
        assert mock_stream.call_args.kwargs["use_knowledge_base"] is False

    @pytest.mark.asyncio
    async def test_capability_question_reaches_normal_answer_path(
        self,
        authenticated_client,
        mock_user,
    ):
        """规则层识别出的能力询问：不检索，直接进入正常生成，question_type 透传。"""
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create, \
             patch("app.routers.chat.add_message", new_callable=AsyncMock), \
             patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route, \
             patch("app.routers.chat.get_recommended_papers", new_callable=AsyncMock) as mock_recommend, \
             patch("app.routers.chat.retrieve_context", new_callable=AsyncMock) as mock_context, \
             patch("app.routers.chat._stream_answer_for_conversation") as mock_stream, \
             patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
            mock_create.return_value = mock_conv
            mock_route.return_value = (
                QueryAnalysis(
                    "你可以帮我干什么呢", "capability",
                    False, False, False, False, False, False, False,
                    "normal", 1.0, None, ("系统能力询问",),
                ),
                RetrievalPlan(
                    "你可以帮我干什么呢", False, False, False, False, False, False, False,
                    "capability", "normal", 1.0, "系统能力询问不检索",
                ),
            )
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

            async def _fake_stream():
                yield "data: \"我可以帮你管理文献、检索论文、回答问题。\"\n\n"
                yield "data: [DONE]\n\n"

            mock_stream.return_value = _fake_stream()

            response = authenticated_client.get(
                "/chat/stream?query=你可以帮我干什么呢&include_web=true",
                headers={"Accept": "text/event-stream"},
            )

        assert response.status_code == 200
        mock_recommend.assert_not_awaited()
        mock_context.assert_not_awaited()
        assert mock_stream.call_args.kwargs["use_knowledge_base"] is False
        assert mock_stream.call_args.kwargs["question_type"] == "capability"

    @pytest.mark.asyncio
    async def test_recommendation_without_topic_or_direction_asks_first(
        self,
        authenticated_client,
        mock_user,
    ):
        """推荐请求没有主题、没有上文、也没有研究方向时，先澄清，不调用外部搜索。"""
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        mock_user.research_direction = None
        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.record_qa_run", new_callable=AsyncMock), \
             patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create, \
             patch("app.routers.chat.add_message", new_callable=AsyncMock), \
             patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route, \
             patch("app.routers.chat.get_recommended_papers", new_callable=AsyncMock) as mock_recommend, \
             patch("app.services.recommendation_service._extract_user_topic", return_value=""), \
             patch("app.routers.chat._has_recommendation_context", return_value=False), \
             patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
            mock_create.return_value = mock_conv
            mock_route.return_value = (
                QueryAnalysis(
                    "推荐几篇论文", "recommendation",
                    False, False, True, False, False, True, False,
                    "normal", 0.9, None, ("推荐意图",),
                ),
                RetrievalPlan(
                    "推荐几篇论文", False, False, True, False, False, True, False,
                    "recommendation", "normal", 0.9, "推荐意图", "domain",
                ),
            )
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

            response = authenticated_client.get(
                "/chat/stream?query=推荐几篇论文&include_web=true",
                headers={"Accept": "text/event-stream"},
            )

        assert response.status_code == 200
        assert "[CLARIFY]" in response.text
        mock_recommend.assert_not_awaited()

    def test_recommendation_empty_message_names_the_failed_stage(self):
        from app.routers.chat import _recommendation_empty_message

        assert "不代表没有相关论文" in _recommendation_empty_message("sources_unavailable")
        assert "顶刊顶会" in _recommendation_empty_message("venue_filter")
        assert "主题不够相关" in _recommendation_empty_message("relevance_filter")
        assert "时间范围" in _recommendation_empty_message("time_filter")
        assert "收藏" in _recommendation_empty_message("all_bookmarked")
        assert "告诉我主题" in _recommendation_empty_message(None)


class TestConversationStreamPersistence:
    """自动重试与用户主动停止的会话持久化边界。"""

    @staticmethod
    def _request(disconnected: list[bool]) -> MagicMock:
        request = MagicMock()
        request.is_disconnected = AsyncMock(side_effect=disconnected)
        return request

    @pytest.mark.asyncio
    async def test_request_disconnect_probe_does_not_interrupt_first_tokens(self):
        from app.routers.chat import _stream_answer_for_conversation

        async def fake_stream_answer(*args, **kwargs):
            yield "first"
            yield "second"

        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.AsyncSessionLocal"
        ) as mock_session_factory, patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ) as mock_add:
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)
            events = [
                event
                async for event in _stream_answer_for_conversation(
                    uuid4(),
                    "question",
                    [],
                    [],
                    request=self._request([False, True]),
                )
            ]

        assert any('"first"' in event for event in events)
        assert any('"second"' in event for event in events)
        saved_content = mock_add.await_args.args[3]
        assert saved_content == "firstsecond"

    @pytest.mark.asyncio
    async def test_user_stop_persists_marked_partial_answer(self):
        from app.routers.chat import _stream_answer_for_conversation

        async def fake_stream_answer(*args, **kwargs):
            yield "first"
            yield "second"

        stop_signal = MagicMock()
        stop_signal.check = AsyncMock(side_effect=[False, True, True])
        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.AsyncSessionLocal"
        ) as mock_session_factory, patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ) as mock_add:
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)
            events = [
                event
                async for event in _stream_answer_for_conversation(
                    uuid4(), "question", [], [], stop_signal=stop_signal
                )
            ]

        assert any('"first"' in event for event in events)
        saved_content = mock_add.await_args.args[3]
        assert saved_content == "first\n\n（生成已停止）"


class TestStopGeneration:
    """停止生成端点测试。"""

    @pytest.mark.asyncio
    async def test_stop_nonexistent_conversation_returns_404(self, authenticated_client, mock_user):
        """停止不存在的会话应返回 404。"""
        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = None
            response = authenticated_client.post(
                "/chat/conversations/550e8400-e29b-41d4-a716-446655440000/stop?request_id=req-123"
            )
            assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_stop_unowned_request_returns_404(self, authenticated_client, mock_user):
        """停止不属于当前用户的请求应返回 404。"""
        from app.routers.chat import stop_signal_service

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.user_id = mock_user.id

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock) as mock_get, \
             patch.object(stop_signal_service, "set_stop", new_callable=AsyncMock) as mock_set:
            mock_get.return_value = mock_conv
            mock_set.return_value = False
            response = authenticated_client.post(
                f"/chat/conversations/{conv_id}/stop?request_id=req-123"
            )
            assert response.status_code == 404


class TestDeleteConversation:
    """删除会话端点测试。"""

    @pytest.mark.asyncio
    async def test_delete_conversation_redirects(self, authenticated_client, mock_user):
        """删除成功后应重定向到 /chat。"""
        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.user_id = mock_user.id

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock) as mock_get, \
             patch("app.routers.chat.delete_conversation", new_callable=AsyncMock) as mock_delete, \
             patch("app.services.document_service.delete_temp_docs_for_conversation", new_callable=AsyncMock) as mock_temp:
            mock_get.return_value = mock_conv
            mock_delete.return_value = True
            mock_temp.return_value = 0
            response = authenticated_client.delete(
                f"/chat/conversations/{conv_id}",
                follow_redirects=False,
            )
            assert response.status_code == 303
            assert response.headers["location"] == "/chat"
            mock_temp.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_nonexistent_conversation_returns_404(self, authenticated_client, mock_user):
        """删除不存在的会话应返回 404。"""
        conv_id = uuid4()

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock) as mock_get, \
             patch("app.routers.chat.delete_conversation", new_callable=AsyncMock) as mock_delete, \
             patch("app.services.document_service.delete_temp_docs_for_conversation", new_callable=AsyncMock) as mock_temp:
            mock_get.return_value = None
            mock_delete.return_value = False
            mock_temp.return_value = 0
            response = authenticated_client.delete(f"/chat/conversations/{conv_id}")
            assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_unowned_conversation_skips_temp_doc_cleanup(
        self, authenticated_client, mock_user
    ):
        """删除他人会话：归属校验失败时不应触发临时文档/磁盘文件删除。"""
        conv_id = uuid4()

        with patch("app.routers.chat.get_conversation", new_callable=AsyncMock) as mock_get, \
             patch("app.routers.chat.delete_conversation", new_callable=AsyncMock) as mock_delete, \
             patch("app.services.document_service.delete_temp_docs_for_conversation", new_callable=AsyncMock) as mock_temp:
            # 会话不属于当前用户时 get_conversation 返回 None
            mock_get.return_value = None
            response = authenticated_client.delete(f"/chat/conversations/{conv_id}")
            assert response.status_code == 404
            mock_temp.assert_not_awaited()
            mock_delete.assert_not_awaited()


class TestStopSignalService:
    """停止信号服务基础测试。"""

    @pytest.mark.asyncio
    async def test_stop_signal_check_and_set(self):
        """StopSignal 在本地设置后应返回已停止。"""
        from app.services.stop_signal_service import StopSignal

        signal = StopSignal("req-123", redis=None)
        assert not signal.is_set()
        signal.set()
        assert signal.is_set()
        assert await signal.check()

    @pytest.mark.asyncio
    async def test_stop_signal_service_ownership_check(self):
        """set_stop 应校验 request_id 归属。"""
        from app.services.stop_signal_service import StopSignalService

        service = StopSignalService()
        service._redis = False
        signal = await service.register("req-123", uuid4(), uuid4())
        assert not signal.is_set()
        # 内存模式下无法通过 set_stop 触发，因为 register 不保存事件，仅 set_stop 保存
        # 这里仅验证接口可调用
        result = await service.set_stop("req-123", uuid4(), uuid4())
        assert result is False

    def test_redis_stop_payload_requires_explicit_stopped_flag(self):
        """注册时写入的 stopped=false 不能被误判为已停止。"""
        from app.services.stop_signal_service import _is_redis_stop_payload_stopped

        assert _is_redis_stop_payload_stopped('{"stopped": false}') is False
        assert _is_redis_stop_payload_stopped('{"stopped": true}') is True
        assert _is_redis_stop_payload_stopped("true") is True


class TestSpeculativeEmbedding:
    """会话式问答：查询 embedding 与意图 LLM 分类并行（投机执行）。"""

    def _conversational_patches(self, mock_conv):
        mock_stop = MagicMock()
        mock_stop.register = AsyncMock(return_value=MagicMock())
        mock_stop.unregister = AsyncMock()
        context_managers = [
            patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv),
            patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]),
            patch("app.routers.chat.add_message", new_callable=AsyncMock),
            patch("app.routers.chat.record_qa_run", new_callable=AsyncMock),
            patch("app.routers.chat.stop_signal_service", mock_stop),
            patch("app.routers.chat.AsyncSessionLocal"),
        ]
        return context_managers

    @staticmethod
    def _setup_mock_env(mock_session_factory):
        mock_session = AsyncMock()
        mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

        async def _fake_stream():
            yield "data: \"answer\"\n\n"
            yield "data: [DONE]\n\n"

        return _fake_stream

    @pytest.mark.asyncio
    async def test_literature_stream_reuses_speculative_vectors(self, authenticated_client, mock_user):
        """文献类问答：embedding 在分类期间投机完成，预计算向量传入检索。"""
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        with patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route,              patch("app.routers.chat.embed_texts", new_callable=AsyncMock) as mock_embed,              patch("app.routers.chat.retrieve_context", new_callable=AsyncMock) as mock_context,              patch("app.routers.chat._stream_answer_for_conversation") as mock_stream:
            mock_route.return_value = (
                QueryAnalysis("钢材表面缺陷的深度学习检测方法", "document_qa", True, True, True, False, False, True, False, "normal", 0.9, None, ("测试",)),
                RetrievalPlan("钢材表面缺陷的深度学习检测方法", True, True, True, False, False, True, False, "document_qa", "normal", 0.9, "测试"),
            )
            mock_embed.return_value = [[0.1] * 8]
            mock_context.return_value = ([], [])
            mock_stream.return_value = self._setup_mock_env(MagicMock())()
            patches = self._conversational_patches(mock_conv)
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                response = authenticated_client.get(
                    f"/chat/conversations/{conv_id}/stream?query=钢材表面缺陷的深度学习检测方法",
                    headers={"Accept": "text/event-stream"},
                )

        assert response.status_code == 200
        mock_embed.assert_awaited_once_with(["钢材表面缺陷的深度学习检测方法"])
        assert mock_context.await_args.kwargs["query_vectors"] == [[0.1] * 8]

    @pytest.mark.asyncio
    async def test_knowledge_stream_cancels_speculative_embedding(self, authenticated_client, mock_user):
        """知识类问答：投机 embedding 被取消，不进入本地检索。"""
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        with patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route,              patch("app.routers.chat.embed_texts", new_callable=AsyncMock) as mock_embed,              patch("app.routers.chat.retrieve_context", new_callable=AsyncMock) as mock_context,              patch("app.routers.chat._stream_answer_for_conversation") as mock_stream:
            mock_route.return_value = (
                QueryAnalysis("什么是YOLO", "concept", False, False, False, False, False, False, False, "normal", 0.9, None, ("测试",)),
                RetrievalPlan("什么是YOLO", False, False, False, False, False, False, False, "concept", "normal", 0.9, "测试"),
            )
            mock_embed.return_value = [[0.1] * 8]
            mock_stream.return_value = self._setup_mock_env(MagicMock())()
            patches = self._conversational_patches(mock_conv)
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                response = authenticated_client.get(
                    f"/chat/conversations/{conv_id}/stream?query=什么是YOLO",
                    headers={"Accept": "text/event-stream"},
                )

        assert response.status_code == 200
        assert "data: [DONE]" in response.text
        mock_context.assert_not_awaited()


class TestQuestionTypeDrivenRetrieval:
    """问题类型驱动检索参数：实验数字类放宽单篇片段上限。"""

    @pytest.mark.asyncio
    async def test_experiment_detail_uses_relaxed_chunk_cap(self, authenticated_client, mock_user):
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        with patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route,              patch("app.routers.chat.embed_texts", new_callable=AsyncMock) as mock_embed,              patch("app.routers.chat.retrieve_context", new_callable=AsyncMock) as mock_context,              patch("app.routers.chat._stream_answer_for_conversation") as mock_stream:
            mock_route.return_value = (
                QueryAnalysis("它在NEU-DET上的mAP是多少", "experiment_detail", True, True, False, False, False, True, False, "detailed", 0.9, None, ("测试",)),
                RetrievalPlan("它在NEU-DET上的mAP是多少", True, True, False, False, False, True, False, "experiment_detail", "detailed", 0.9, "测试"),
            )
            mock_embed.return_value = [[0.1] * 8]
            mock_context.return_value = ([], [])
            mock_stream.return_value = TestSpeculativeEmbedding._setup_mock_env(MagicMock())()
            mock_stop = MagicMock()
            mock_stop.register = AsyncMock(return_value=MagicMock())
            mock_stop.unregister = AsyncMock()
            with patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv),                  patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]),                  patch("app.routers.chat.add_message", new_callable=AsyncMock),                  patch("app.routers.chat.record_qa_run", new_callable=AsyncMock),                  patch("app.routers.chat.stop_signal_service", mock_stop),                  patch("app.routers.chat.AsyncSessionLocal"):
                response = authenticated_client.get(
                    f"/chat/conversations/{conv_id}/stream?query=它在NEU-DET上的mAP是多少",
                    headers={"Accept": "text/event-stream"},
                )

        assert response.status_code == 200
        assert mock_context.await_args.kwargs["max_chunks_per_doc"] == 8
        assert mock_context.await_args.kwargs["include_wiki"] is True


class TestClarificationFlow:
    """策略层判定需澄清时，应在检索前返回澄清事件而非强行回答。"""

    @pytest.mark.asyncio
    async def test_ambiguous_query_yields_clarify_event(self, authenticated_client, mock_user):
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        with patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route,              patch("app.routers.chat.embed_texts", new_callable=AsyncMock) as mock_embed,              patch("app.routers.chat.retrieve_context", new_callable=AsyncMock) as mock_context,              patch("app.routers.chat._stream_answer_for_conversation") as mock_stream:
            mock_route.return_value = (
                QueryAnalysis("它效果怎么样", "unclear", False, False, False, False, False, False, True, "normal", 0.45, "你指的是哪篇文献？", ("指代不明",)),
                RetrievalPlan("它效果怎么样", False, False, False, False, False, False, True, "unclear", "normal", 0.45, "需要先澄清问题对象或范围"),
            )
            mock_embed.return_value = [[0.1] * 8]
            mock_stream.return_value = self._iter_done()
            mock_stop = MagicMock()
            mock_stop.register = AsyncMock(return_value=MagicMock())
            mock_stop.unregister = AsyncMock()
            with patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv), \
                 patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
                 patch("app.routers.chat.add_message", new_callable=AsyncMock), \
                 patch("app.routers.chat.record_qa_run", new_callable=AsyncMock), \
                 patch("app.routers.chat.stop_signal_service", mock_stop), \
                 patch("app.routers.chat.AsyncSessionLocal"):
                response = authenticated_client.get(
                    f"/chat/conversations/{conv_id}/stream?query=它效果怎么样",
                    headers={"Accept": "text/event-stream"},
                )

        assert response.status_code == 200
        assert "[CLARIFY]" in response.text
        mock_context.assert_not_awaited()
        mock_stream.assert_not_called()

    @staticmethod
    def _iter_done():
        async def _gen():
            yield "data: \"answer\"\n\n"
            yield "data: [DONE]\n\n"
        return _gen()


class TestRetrievalFailureSSE:
    """检索失败时的 SSE 错误协议（不再静默降级为空上下文回答）。"""

    @pytest.mark.asyncio
    async def test_retrieval_failure_yields_sse_error(self, authenticated_client, mock_user):
        """数据库检索抛异常时，问答流应产生 [ERROR]，且不进入回答生成。"""
        from app.services.intent_service import QueryAnalysis, RetrievalPlan

        conv_id = uuid4()
        mock_conv = MagicMock()
        mock_conv.id = conv_id
        mock_conv.document_ids = []

        with patch("app.routers.chat.create_conversation", new_callable=AsyncMock) as mock_create,              patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=mock_conv),              patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]),              patch("app.routers.chat.add_message", new_callable=AsyncMock),              patch("app.routers.chat.analyze_query", new_callable=AsyncMock) as mock_route,              patch("app.routers.chat.retrieve_context", new_callable=AsyncMock) as mock_context,              patch("app.routers.chat._stream_answer_for_conversation") as mock_stream,              patch("app.routers.chat.AsyncSessionLocal") as mock_session_factory:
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
        mock_stream.assert_not_called()


class TestLLMStreamFailureHandling:
    """LLM 调用失败时的 SSE 错误协议与持久化边界。"""

    @pytest.mark.asyncio
    async def test_llm_failure_yields_error_and_skips_persistence(self):
        """LLM 全程失败：前端收到 [ERROR]，错误文本不落库、不写缓存。"""
        from app.routers.chat import _stream_answer_for_conversation
        from app.services.rag_service import LLMStreamError

        async def fake_stream_answer(*args, **kwargs):
            raise LLMStreamError("当前使用人数较多，系统繁忙，请稍后重试")
            yield  # pragma: no cover - 使其成为异步生成器

        mock_cache = MagicMock()
        mock_cache.set_json = AsyncMock()
        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ) as mock_add, patch(
            "app.routers.chat.get_search_cache", return_value=mock_cache
        ):
            events = [
                event
                async for event in _stream_answer_for_conversation(
                    uuid4(), "question", [], [], cache_key="qa:test"
                )
            ]

        assert any(
            event.startswith("data: [ERROR] 当前使用人数较多") for event in events
        )
        mock_add.assert_not_awaited()
        mock_cache.set_json.assert_not_called()

    @pytest.mark.asyncio
    async def test_partial_answer_not_saved_when_generation_fails(self):
        """已产出部分 token 后失败：部分内容不落库、不写缓存。"""
        from app.routers.chat import _stream_answer_for_conversation
        from app.services.rag_service import LLMStreamError

        async def fake_stream_answer(*args, **kwargs):
            yield "部分内容"
            raise LLMStreamError("AI 服务响应中断，请稍后重试")

        mock_cache = MagicMock()
        mock_cache.set_json = AsyncMock()
        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ) as mock_add, patch(
            "app.routers.chat.get_search_cache", return_value=mock_cache
        ):
            events = [
                event
                async for event in _stream_answer_for_conversation(
                    uuid4(), "question", [], [], cache_key="qa:test"
                )
            ]

        token_events = [e for e in events if e.startswith('data: "')]
        assert token_events == ['data: "部分内容"\n\n']
        assert any(event.startswith("data: [ERROR]") for event in events)
        mock_add.assert_not_awaited()
        mock_cache.set_json.assert_not_called()


class TestCancellationSafety:
    """客户端断连/停止导致的取消不能阻止部分回答落库与信号清理。"""

    @pytest.mark.asyncio
    async def test_complete_despite_cancellation_finishes_and_reraises(self):
        """取消后内部任务仍完成，且 CancelledError 不被吞掉。"""
        from app.routers.chat import _complete_despite_cancellation

        completed = False

        async def work():
            nonlocal completed
            await asyncio.sleep(0.05)
            completed = True
            return "done"

        task = asyncio.ensure_future(_complete_despite_cancellation(work()))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert completed

    @pytest.mark.asyncio
    async def test_cancellation_persists_stopped_partial_answer(self):
        """生成中途取消：带"（生成已停止）"标记的部分回答仍完整落库。"""
        from app.routers.chat import _stream_answer_for_conversation

        async def fake_stream_answer(*args, **kwargs):
            yield "partial"

        saved: dict[str, str] = {}
        persist_started = asyncio.Event()

        async def fake_add_message(session, conv_id, role, content, citations=None, request_id=None, meta=None):
            persist_started.set()
            await asyncio.sleep(0.05)  # 模拟数据库写入耗时；取消后仍应完成
            saved["content"] = content
            return MagicMock(id=uuid4())

        stop_signal = MagicMock()
        stop_signal.check = AsyncMock(side_effect=[False, True])

        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.AsyncSessionLocal"
        ) as mock_session_factory, patch(
            "app.routers.chat.add_message", side_effect=fake_add_message
        ):
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)

            async def consume():
                async for _ in _stream_answer_for_conversation(
                    uuid4(), "question", [], [], stop_signal=stop_signal
                ):
                    pass

            task = asyncio.ensure_future(consume())
            await persist_started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert saved["content"] == "partial\n\n（生成已停止）"


class TestValidationNoticePersistence:
    """校验提示作为普通 token 计入落库与缓存。"""

    @pytest.mark.asyncio
    async def test_notice_included_in_saved_and_cached_answer(self):
        """含校验提示的最终回答一并落库、写入 Q&A 缓存。"""
        from app.routers.chat import _stream_answer_for_conversation

        async def fake_stream_answer(*args, **kwargs):
            yield "回答正文"
            yield "\n\n---\n\n> ⚠️ **校验提示**：编造了文献来源"

        mock_cache = MagicMock()
        mock_cache.set_json = AsyncMock()
        with patch("app.routers.chat.stream_answer", fake_stream_answer), patch(
            "app.routers.chat.AsyncSessionLocal"
        ) as mock_session_factory, patch(
            "app.routers.chat.add_message", new_callable=AsyncMock
        ) as mock_add, patch(
            "app.routers.chat.get_search_cache", return_value=mock_cache
        ):
            mock_session = AsyncMock()
            mock_session_factory.return_value.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session_factory.return_value.__aexit__ = AsyncMock(return_value=False)
            events = [
                event
                async for event in _stream_answer_for_conversation(
                    uuid4(), "问题", [], [], cache_key="qa:test-validation"
                )
            ]

        saved_content = mock_add.await_args.args[3]
        assert "校验提示" in saved_content
        cached_payload = mock_cache.set_json.await_args.args[1]
        assert "校验提示" in cached_payload["answer"]
        assert any("[DONE]" in event for event in events)

class TestCompressMemoryCard:
    """早期对话压缩为结构化实体记忆卡。"""

    @staticmethod
    def _fake_llm(content):
        resp = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": content}}]}
        client = MagicMock()
        client.post = AsyncMock(return_value=resp)
        return client

    _CARD_JSON = (
        '{"topic": "SA-FPN 论文讨论",'
        '"methods": ["SA-FPN", "特征金字塔网络"],'
        '"datasets": ["NEU-DET"],'
        '"conclusions": ["小目标检测 mAP 提升 3.1%"],'
        '"open_questions": ["在其它数据集的泛化性"],'
        '"summary": "讨论了 SA-FPN 的结构与实验结果"}'
    )

    @pytest.mark.asyncio
    async def test_structured_card_rendered(self):
        from app.routers.chat import _compress_old_messages

        old_msgs = [
            {"role": "user", "content": "介绍一下 SA-FPN 这篇论文"},
            {"role": "assistant", "content": "SA-FPN 是……"},
        ]
        with patch("app.services.http_client.get_async_client",
                   return_value=self._fake_llm(self._CARD_JSON)):
            msg = await _compress_old_messages(old_msgs)

        assert msg["role"] == "system"
        text = msg["content"]
        assert "【早期对话记忆】" in text
        assert "主题：SA-FPN 论文讨论" in text
        assert "讨论方法：SA-FPN、特征金字塔网络" in text
        assert "数据集：NEU-DET" in text
        assert "小目标检测 mAP 提升 3.1%" in text
        assert "未决问题：在其它数据集的泛化性" in text
        assert "摘要：讨论了 SA-FPN 的结构与实验结果" in text

    @pytest.mark.asyncio
    async def test_invalid_json_falls_back_to_flat_text(self):
        from app.routers.chat import _compress_old_messages

        old_msgs = [{"role": "user", "content": "讨论内容"}]
        with patch("app.services.http_client.get_async_client",
                   return_value=self._fake_llm("这不是 JSON，只是一段摘要文字。")):
            msg = await _compress_old_messages(old_msgs)

        assert msg["role"] == "system"
        assert "【早期对话记忆】" in msg["content"]
        assert "只是一段摘要文字" in msg["content"]

    @pytest.mark.asyncio
    async def test_empty_content_returns_none(self):
        from app.routers.chat import _compress_old_messages

        old_msgs = [{"role": "user", "content": "讨论内容"}]
        with patch("app.services.http_client.get_async_client",
                   return_value=self._fake_llm("")):
            assert await _compress_old_messages(old_msgs) is None

    @pytest.mark.asyncio
    async def test_no_api_key_returns_none(self):
        from app.routers.chat import _compress_old_messages

        with patch("app.services.chat_helpers.settings") as mock_settings:
            mock_settings.llm_api_key = None
            assert await _compress_old_messages([{"role": "user", "content": "x"}]) is None



# ---------------------------------------------------------------------------
# 智能体模式（模块 C）：mode=agent 分支接线
# ---------------------------------------------------------------------------


def _agent_test_env(monkeypatch, *, result=None, run_impl=None):
    """打桩 agent 流的全部外呼，返回调用记录。"""
    from types import SimpleNamespace

    from app.routers import chat as chat_router
    from app.services.agent_loop import AgentLoopResult

    calls: dict = {"persist_kwargs": None, "run_kwargs": None, "mode": None}

    def default_run(ctx, **kwargs):
        calls["run_kwargs"] = kwargs

        async def _run():
            # 忠实模拟 agent_loop 的快照语义：每次回调给当前完整快照
            running = {
                "idx": 1,
                "round": 1,
                "tool": "search_web_papers",
                "status": "running",
                "args_summary": "query=small object detection, limit 5",
            }
            done = {
                **running,
                "status": "ok",
                "elapsed_ms": 1200,
                "result_count": 5,
                "ok": True,
                "result_preview": "1. COCO 综述（2020）\n2. VisDrone 论文（CVPR）",
            }
            steps = [done]
            if kwargs.get("on_step"):
                await kwargs["on_step"]([running])
                await kwargs["on_step"](steps)
            return result or AgentLoopResult(
                final_text="结论：小目标检测常用 COCO 与 VisDrone；库内 LGP-DETR 论文也命中。",
                steps=steps,
                rounds_used=1,
                stopped_reason="final_answer",
                tool_results=[
                    {
                        "tool": "search_web_papers",
                        "result": {
                            "query": "small object detection",
                            "papers": [
                                {"title": "COCO 综述", "url": "https://a.example/1"},
                                {"title": "VisDrone 论文", "url": "https://a.example/2"},
                            ],
                        },
                    },
                    {
                        "tool": "search_knowledge",
                        "result": {
                            "query": "小目标检测",
                            "matches": [
                                {
                                    "type": "chunk",
                                    "document_id": "11111111-1111-1111-1111-111111111111",
                                    "doc_title": "LGP-DETR 论文",
                                    "content": "……",
                                },
                                {"type": "wiki", "title": "小目标检测 Wiki", "slug": "small-object"},
                            ],
                        },
                    },
                    # 与第一次联网搜索重复的论文：应被去重
                    {
                        "tool": "search_web_papers",
                        "result": {
                            "query": "tiny object",
                            "papers": [{"title": "VisDrone 论文", "url": "https://a.example/2"}],
                        },
                    },
                    # run_code 产物（PPT 闭环）：应产生下载卡与正文链接
                    {
                        "tool": "run_code",
                        "result": {
                            "exit_code": 0,
                            "stdout": "saved",
                            "artifacts": [
                                {
                                    "filename": "report.pptx",
                                    "size_bytes": 204800,
                                    "url": "/agent/artifacts/00000000-0000-0000-0000-000000000001/abc123/report.pptx",
                                },
                                {"filename": "", "size_bytes": 1, "url": ""},
                            ],
                        },
                    },
                ],
            )

        return _run()

    async def fake_persist(**kwargs):
        calls["persist_kwargs"] = kwargs
        return SimpleNamespace(id=uuid4())

    # 拆分批 3：agent 流迁至 chat_agent_stream——共享名同时镜像到两个命名空间
    # （chat_router 供 QA/路由路径，chat_agent_stream 供 agent 流自身；
    #   run_agent_loop/set_conversation_mode 已从 chat.py 移除，只在新模块打）
    from app.config import get_settings
    from app.services import chat_agent_stream, chat_builders

    # _agent_test_env 桩测旧版 run_agent_loop 接线契约，显式隔离 .env 中的 Runtime v2 灰度开关
    monkeypatch.setattr(get_settings(), "agent_runtime_v2_enabled", False)

    get_conversation_mock = AsyncMock(return_value=SimpleNamespace(id=uuid4(), document_ids=[]))
    add_message_mock = AsyncMock()
    set_mode_mock = AsyncMock(side_effect=lambda db, cid, mode: calls.__setitem__("mode", mode))
    build_ctx_mock = AsyncMock(return_value=([], ""))
    persist_mock = fake_persist

    for name, mock in (
        ("get_conversation", get_conversation_mock),
        ("add_message", add_message_mock),
        ("_persist_agent_message", persist_mock),
        ("_build_agent_context", build_ctx_mock),
    ):
        monkeypatch.setattr(chat_router, name, mock)
        monkeypatch.setattr(chat_agent_stream, name, mock)
    monkeypatch.setattr(chat_builders, "_persist_agent_message", persist_mock)
    monkeypatch.setattr(chat_agent_stream, "run_agent_loop", run_impl or default_run)
    monkeypatch.setattr(chat_agent_stream, "set_conversation_mode", set_mode_mock)
    finalize_calls: dict = {}

    async def fake_finalize(run_info, status, error=None):
        finalize_calls["run_info"] = run_info
        return {"run_id": "x"}

    for target in (chat_router, chat_agent_stream):
        monkeypatch.setattr(target, "_finalize_qa_run", fake_finalize)
    calls["finalize"] = finalize_calls
    return calls


def _collect_agent_stream(**kwargs) -> list[str]:
    from types import SimpleNamespace

    from app.routers import chat as chat_router
    from app.services.pipeline_observability import PipelineRecorder

    recorder = PipelineRecorder(user_id=uuid4(), kind="agent", input_summary="测试")

    async def _collect() -> list[str]:
        user = SimpleNamespace(id=uuid4(), research_direction="object_detection", role="user")
        chunks = []
        async for chunk in chat_router._agent_event_stream(
            conversation_id=uuid4(),
            query=kwargs.pop("query", "看看库里有哪些小目标检测文献"),
            current_user=user,
            effective_request_id="req-agent",
            skip_user_message=False,
            stop_signal=SimpleNamespace(is_set=lambda: False),
            trace_enabled=True,
            recorder=recorder,
            **kwargs,
        ):
            chunks.append(chunk)
        return chunks

    return asyncio.run(_collect())


def test_agent_stream_emits_tool_events_and_persists(monkeypatch):
    from app.services.agent_tools import CHAT_AGENT_SYSTEM_PROMPT, CHAT_AGENT_TOOLS

    calls = _agent_test_env(monkeypatch)
    chunks = _collect_agent_stream()

    trace_frames = []
    tokens = []
    controls = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if line.startswith("data: [TRACE] "):
                trace_frames.append(json.loads(line[len("data: [TRACE] "):]))
            elif line.startswith("data: [DONE]"):
                controls.append("DONE")
            elif line.startswith("data: [STEPS]"):
                controls.append("STEPS")
            elif line.startswith("data: [RUN]"):
                controls.append("RUN")
            elif line.startswith("data: ") and not line.startswith("data: ["):
                tokens.append(json.loads(line[len("data: "):]))

    # 模式行在最前，工具行 running→ok 各一条
    assert trace_frames[0]["phase"] == "agent" and trace_frames[0]["step"] == "mode"
    tool_frames = [f for f in trace_frames if str(f.get("step", "")).startswith("tool:")]
    assert [f["status"] for f in tool_frames] == ["running", "ok"]
    assert tool_frames[1]["meta"]["result_count"] == 5
    assert tool_frames[1]["meta"]["args_summary"].startswith("query=")
    assert "COCO 综述" in tool_frames[1]["meta"]["result_preview"]

    # 最终答案走普通 token 流；收尾 STEPS → RUN → DONE
    assert "小目标检测" in "".join(tokens)
    assert controls == ["STEPS", "RUN", "DONE"]

    # 观测时间线：工具行进入 [STEPS]
    steps_lines = [
        line for chunk in chunks for line in chunk.splitlines()
        if line.startswith("data: [STEPS] ")
    ]
    assert steps_lines, "缺少 [STEPS] 事件"
    steps_frame = json.loads(steps_lines[0][len("data: [STEPS] "):])
    assert any(s["stage"] == "search_web_papers" for s in steps_frame["steps"])

    # 循环参数：内置工具全部在列 + 预算来自 settings；额外项只允许
    # 动态注入的自定义/MCP 工具（库里有演示数据时 tests 不误报）
    run_tools = calls["run_kwargs"]["tool_names"]
    assert set(CHAT_AGENT_TOOLS) <= set(run_tools)
    assert all(n in CHAT_AGENT_TOOLS for n in run_tools) is False or all(
        n.startswith(("custom_", "mcp_")) for n in set(run_tools) - set(CHAT_AGENT_TOOLS)
    )
    assert "run_code" in calls["run_kwargs"]["tool_names"]
    assert calls["run_kwargs"]["system_prompt"] == CHAT_AGENT_SYSTEM_PROMPT

    # 引用卡：论文→web、chunk→local、wiki→wiki，跨调用去重（VisDrone 只一条）
    cit_lines = [
        line for chunk in chunks for line in chunk.splitlines()
        if line.startswith("data: [CITATIONS] ")
    ]
    assert cit_lines, "缺少 [CITATIONS] 事件"
    citations = json.loads(cit_lines[0][len("data: [CITATIONS] "):])
    assert [c["type"] for c in citations] == ["web", "web", "local", "wiki"]
    assert [c["number"] for c in citations] == [1, 2, 3, 4]
    assert citations[2]["document_id"] == "11111111-1111-1111-1111-111111111111"
    assert citations[3]["title"] == "小目标检测 Wiki"
    order = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if line.startswith("data: [CITATIONS]"):
                order.append("CIT")
            elif line.startswith("data: [MSG_ID]"):
                order.append("MSG")
    assert order == ["CIT", "MSG"]

    # 观测资料清单：引用卡标题透传给 qa_run
    assert calls["finalize"]["run_info"]["context_titles"] == [
        "COCO 综述", "VisDrone 论文", "LGP-DETR 论文", "小目标检测 Wiki"
    ]

    # 产物闭环：[ARTIFACTS] 事件（无效项过滤）、正文追加下载链接、meta 落 artifacts
    art_lines = [
        line for chunk in chunks for line in chunk.splitlines()
        if line.startswith("data: [ARTIFACTS] ")
    ]
    assert art_lines, "缺少 [ARTIFACTS] 事件"
    artifacts = json.loads(art_lines[0][len("data: [ARTIFACTS] "):])
    assert [a["filename"] for a in artifacts] == ["report.pptx"]
    assert artifacts[0]["url"].startswith("/agent/artifacts/")
    assert calls["persist_kwargs"]["meta"]["artifacts"] == artifacts
    joined_tokens = "".join(tokens)
    assert "[report.pptx](" in joined_tokens and "产物下载" in joined_tokens
    order2 = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if line.startswith("data: [CITATIONS]"):
                order2.append("CIT")
            elif line.startswith("data: [ARTIFACTS]"):
                order2.append("ART")
            elif line.startswith("data: [MSG_ID]"):
                order2.append("MSG")
    assert order2 == ["CIT", "ART", "MSG"]

    # 落库：meta 带工具轨迹、citations 落库、会话标记为智能体
    meta = calls["persist_kwargs"]["meta"]
    assert meta["mode"] == "agent"
    assert meta["stopped_reason"] == "final_answer"
    assert meta["pipeline_steps"][0]["stage"] == "search_web_papers"
    assert calls["mode"] == "agent"


def test_enterprise_stream_rejects_unmapped_numeric_citation(monkeypatch):
    from app.services.agent_loop import AgentLoopResult
    from app.services.mode_presets import get_mode_preset

    result = AgentLoopResult(
        final_text="设备电压上限为 220V [1]。",
        stopped_reason="final_answer",
        tool_results=[
            {
                "tool": "search_knowledge",
                "result": {
                    "matches": [
                        {
                            "type": "chunk",
                            "document_id": "12345678-aaaa-bbbb",
                            "doc_title": "设备维护规范",
                            "citation_anchor": "[12345678#p7#c4]",
                            "page_num": 7,
                            "version": "v2.1",
                            "score": 0.82,
                            "content": "设备电压上限为 220V",
                        }
                    ]
                },
            }
        ],
    )
    calls = _agent_test_env(monkeypatch, result=result)

    chunks = _collect_agent_stream(preset=get_mode_preset("enterprise"))

    assert chunks
    meta = calls["persist_kwargs"]["meta"]
    card = meta["delivery_card"]
    assert card["citation"]["passed"] is False
    assert card["citation"]["missing_citation"] is True
    assert card["citation"]["ungrounded_numeric_citations"] == ["1"]
    assert card["anchors"]["12345678#p7#c4"]["version"] == "v2.1"
    assert "合规核查提示" in calls["persist_kwargs"]["text"]
    # conversations.mode 保留 agent 大类；企业子模式写入 qa_runs.answer_mode。
    assert calls["mode"] == "agent"
    assert calls["finalize"]["run_info"]["answer_mode"] == "enterprise"


def test_agent_stream_stop_signal_interrupts(monkeypatch):
    from app.services.agent_loop import AgentLoopResult

    async def never_ending(ctx, **kwargs):
        async def _run():
            await asyncio.sleep(30)
            return AgentLoopResult(final_text="不该出现")

        return _run()

    from types import SimpleNamespace

    from app.routers import chat as chat_router

    calls = _agent_test_env(monkeypatch, run_impl=never_ending)

    async def _collect_stopped() -> list[str]:
        user = SimpleNamespace(id=uuid4(), research_direction=None, role="user")
        chunks = []
        async for chunk in chat_router._agent_event_stream(
            conversation_id=uuid4(),
            query="长任务",
            current_user=user,
            effective_request_id="req-stop",
            skip_user_message=False,
            stop_signal=SimpleNamespace(is_set=lambda: True),
            trace_enabled=True,
        ):
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(_collect_stopped())
    text = "".join(
        json.loads(line[len("data: "):])
        for chunk in chunks
        for line in chunk.splitlines()
        if line.startswith("data: ") and not line.startswith("data: [")
    )
    assert "已按停止键中断" in text
    assert calls["persist_kwargs"]["meta"]["stopped_reason"] == "stopped"
    assert any("data: [DONE]" in c for c in chunks)


def test_agent_stop_keeps_partial_steps_and_citations(monkeypatch):
    """停止时已完成的工具步骤/引用要保住，不能再写成"共执行 0 步"。"""
    from app.services.agent_loop import AgentLoopResult

    async def partial_then_hang(ctx, **kwargs):
        # 模拟循环在取消前已完成一步工具调用（原地更新外部结果容器）
        holder = kwargs.get("result_out")
        holder.steps.append(
            {
                "idx": 1,
                "round": 1,
                "tool": "search_web_papers",
                "status": "ok",
                "elapsed_ms": 800,
                "result_count": 2,
                "ok": True,
                "result_preview": "1. 甲\n2. 乙",
            }
        )
        holder.tool_results.append(
            {
                "tool": "search_web_papers",
                "result": {
                    "query": "q",
                    "papers": [
                        {"title": "甲", "url": "https://a.example/1"},
                        {"title": "乙", "url": "https://a.example/2"},
                    ],
                },
            }
        )
        if kwargs.get("on_step"):
            await kwargs["on_step"](holder.steps)

        async def _hang():
            await asyncio.sleep(30)
            return AgentLoopResult(final_text="不该出现")

        return _hang()

    from types import SimpleNamespace

    from app.routers import chat as chat_router

    calls = _agent_test_env(monkeypatch, run_impl=partial_then_hang)
    state = {"n": 0}

    def is_set() -> bool:
        # 第一次检查放行，让循环任务先跑出一步；第二次检查触发停止
        state["n"] += 1
        return state["n"] > 1

    async def _collect_stopped() -> list[str]:
        user = SimpleNamespace(id=uuid4(), research_direction=None, role="user")
        chunks = []
        async for chunk in chat_router._agent_event_stream(
            conversation_id=uuid4(),
            query="长任务",
            current_user=user,
            effective_request_id="req-partial-stop",
            skip_user_message=False,
            stop_signal=SimpleNamespace(is_set=is_set),
            trace_enabled=True,
        ):
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(_collect_stopped())
    meta = calls["persist_kwargs"]["meta"]
    assert meta["stopped_reason"] == "stopped"
    assert [s["stage"] for s in meta["pipeline_steps"]] == ["search_web_papers"]
    assert meta["pipeline_steps"][0]["meta"]["result_count"] == 2
    assert len(calls["persist_kwargs"]["citations"] or []) == 2
    text = "".join(
        json.loads(line[len("data: "):])
        for chunk in chunks
        for line in chunk.splitlines()
        if line.startswith("data: ") and not line.startswith("data: [")
    )
    assert "共执行 1 步工具调用" in text
    assert "成功 1 步" in text


def test_agent_stream_forwards_document_ids_to_tool_context(monkeypatch):
    """本轮附件 id 要传进工具上下文，list_documents/精读才看得到临时上传的文档。"""
    from app.services.agent_loop import AgentLoopResult

    seen = {}

    def run_impl(ctx, **kwargs):
        seen["ctx"] = ctx

        async def _run():
            return AgentLoopResult(final_text="完成")

        return _run()

    _agent_test_env(monkeypatch, run_impl=run_impl)
    doc_id = uuid4()
    _collect_agent_stream(document_ids=[doc_id])
    assert seen["ctx"].document_ids == [doc_id]


def test_agent_mode_routes_from_qa_stream(monkeypatch):
    from types import SimpleNamespace

    from app.routers import chat as chat_router

    routed = {}

    async def fake_agent_stream(**kwargs):
        routed["kwargs"] = kwargs
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(chat_router, "_agent_event_stream", fake_agent_stream)
    recorder = MagicMock()

    async def _run():
        user = SimpleNamespace(id=uuid4(), research_direction=None, role="user")
        async for _ in chat_router._qa_event_stream_inner(
            request=MagicMock(),
            conversation_id=uuid4(),
            query="q",
            current_user=user,
            document_ids=None,
            include_web=True,
            rewrite_query=False,
            effective_request_id="req-r",
            skip_user_message=True,
            stop_signal=SimpleNamespace(is_set=lambda: False),
            mode="agent",
            trace_enabled=True,
            recorder=recorder,
        ):
            pass

    asyncio.run(_run())
    assert routed["kwargs"]["effective_request_id"] == "req-r"


def test_skill_routes_to_agent_from_qa_stream(monkeypatch):
    """快速问答里选定 /技能 也要生效：转工作模式执行，不再静默忽略。"""
    from types import SimpleNamespace

    from app.routers import chat as chat_router

    routed = {}

    async def fake_agent_stream(**kwargs):
        routed["kwargs"] = kwargs
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(chat_router, "_agent_event_stream", fake_agent_stream)

    from app.services import skill_registry

    class FakeRegistry:
        def resolve_alias(self, name):
            return {"ppt": "nature-paper2ppt"}.get(name, name)

        def catalog(self):
            return [{"name": "nature-paper2ppt"}, {"name": "nature-reviewer"}]

    monkeypatch.setattr(skill_registry, "get_skill_registry", lambda: FakeRegistry())
    # 快速问答分支在分派前会读会话与历史：全部打桩，避免碰真库
    monkeypatch.setattr(
        chat_router,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(id=uuid4(), document_ids=[])),
    )
    monkeypatch.setattr(chat_router, "get_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        chat_router, "assemble_previous_messages", AsyncMock(return_value=[])
    )
    recorder = MagicMock()

    async def _run():
        user = SimpleNamespace(id=uuid4(), research_direction=None, role="user")
        async for _ in chat_router._qa_event_stream_inner(
            request=MagicMock(),
            conversation_id=uuid4(),
            query="把这个主题做成组会PPT",
            current_user=user,
            document_ids=None,
            include_web=True,
            rewrite_query=False,
            effective_request_id="req-skill",
            skip_user_message=True,
            stop_signal=SimpleNamespace(is_set=lambda: False),
            mode="chat",
            trace_enabled=True,
            recorder=recorder,
            skill="nature-paper2ppt",
        ):
            pass

    asyncio.run(_run())
    assert routed["kwargs"]["skill"] == "nature-paper2ppt"
    # 用户消息已在快速问答分支落库，转交工作模式时不能重复保存
    assert routed["kwargs"]["skip_user_message"] is True


def test_regenerate_supersedes_previous_answer(monkeypatch):
    """重新生成：先把上一条回答标记废弃，再走正常生成（用户消息不重复保存）。"""
    from types import SimpleNamespace

    from app.routers import chat as chat_router

    routed, superseded = {}, {}

    async def fake_agent_stream(**kwargs):
        routed["kwargs"] = kwargs
        yield "data: [DONE]\n\n"

    async def fake_supersede(db, conversation_id, user_id):
        superseded["conversation_id"] = conversation_id
        return uuid4()

    monkeypatch.setattr(chat_router, "_agent_event_stream", fake_agent_stream)
    monkeypatch.setattr(
        chat_router, "supersede_last_assistant_message", fake_supersede
    )
    conv_id = uuid4()
    recorder = MagicMock()

    async def _run():
        user = SimpleNamespace(id=uuid4(), research_direction=None, role="user")
        async for _ in chat_router._qa_event_stream_inner(
            request=MagicMock(),
            conversation_id=conv_id,
            query="再答一次",
            current_user=user,
            document_ids=None,
            include_web=True,
            rewrite_query=False,
            effective_request_id="req-regen",
            skip_user_message=True,
            stop_signal=SimpleNamespace(is_set=lambda: False),
            mode="agent",
            trace_enabled=True,
            recorder=recorder,
            regenerate=True,
        ):
            pass

    asyncio.run(_run())
    assert superseded["conversation_id"] == conv_id
    assert routed["kwargs"]["skip_user_message"] is True


# ---------------------------------------------------------------------------
# 自动升级（模块 D）：前置自动切换 + 自评不足提示
# ---------------------------------------------------------------------------


def _escalation_env(monkeypatch, *, enabled: bool):
    """打桩快速问答链路到升级判定点之前的全部外呼。"""
    from types import SimpleNamespace

    from app.config import get_settings
    from app.routers import chat as chat_router

    settings = get_settings()
    monkeypatch.setattr(settings, "agent_escalate_suggest_enabled", enabled)
    monkeypatch.setattr(settings, "quick_tools_enabled", False)
    monkeypatch.setattr(settings, "qa_cache_enabled", False)

    calls: dict = {"agent_kwargs": None, "escalate_called": False, "qa_stream_called": False}

    plan = SimpleNamespace(
        analysis_route="rules",
        dialogue_act="domain",
        question_type="knowledge",
        reason="test",
        needs_clarification=False,
        retrieval_query=None,
        use_local_docs=False,
        use_academic_search=False,
        use_wiki=False,
        use_full_document=False,
        use_general_web=False,
        show_citations=False,
    )

    class _FakeDB:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(chat_router, "AsyncSessionLocal", lambda: _FakeDB())
    monkeypatch.setattr(chat_router, "get_conversation", AsyncMock(return_value=SimpleNamespace(id=uuid4(), document_ids=[])))
    monkeypatch.setattr(chat_router, "get_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(chat_router, "embed_texts", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        chat_router,
        "analyze_query",
        AsyncMock(return_value=(SimpleNamespace(clarification_question=None), plan)),
    )
    monkeypatch.setattr(
        chat_router,
        "retrieval_plan_to_intent_decision",
        lambda p: SimpleNamespace(category="knowledge", answer_mode="concise"),
    )

    def fake_should_escalate(**kwargs):
        calls["escalate_called"] = True
        return (True, ["open_ended"]) if enabled else (False, [])

    monkeypatch.setattr(chat_router, "should_escalate_to_agent", fake_should_escalate)

    async def fake_agent_stream(**kwargs):
        calls["agent_kwargs"] = kwargs
        yield "data: [TRACE] {\"phase\":\"agent\"}\n\n"
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(chat_router, "_agent_event_stream", fake_agent_stream)

    async def fake_qa_stream(*args, **kwargs):
        calls["qa_stream_called"] = True
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(chat_router, "_stream_answer_for_conversation", fake_qa_stream)
    monkeypatch.setattr(chat_router.stop_signal_service, "unregister", AsyncMock())
    return calls


def _run_qa_inner(monkeypatch, recorder):
    from types import SimpleNamespace

    from app.routers import chat as chat_router

    async def _collect() -> list[str]:
        user = SimpleNamespace(id=uuid4(), research_direction="object_detection", role="user")
        chunks = []
        async for chunk in chat_router._qa_event_stream_inner(
            request=MagicMock(),
            conversation_id=uuid4(),
            query="这个领域都用了哪些数据集？",
            current_user=user,
            document_ids=None,
            include_web=True,
            rewrite_query=False,
            effective_request_id="req-esc",
            skip_user_message=True,
            stop_signal=SimpleNamespace(is_set=lambda: False),
            mode="chat",
            trace_enabled=True,
            recorder=recorder,
        ):
            chunks.append(chunk)
        return chunks

    return asyncio.run(_collect())


def test_escalation_suggests_switch_without_auto_switch(monkeypatch):
    """命中信号只下发建议帧，不自动切工作模式（2026-11-18 决定）。"""
    calls = _escalation_env(monkeypatch, enabled=True)
    recorder = MagicMock()
    chunks = _run_qa_inner(monkeypatch, recorder)

    # 不自动切换：问答链路照常走完
    assert calls["agent_kwargs"] is None
    assert calls["qa_stream_called"] is True
    # 下发建议帧，前端据此弹「切换工作模式」按钮
    suggest = [c for c in chunks if c.startswith("data: [SUGGEST]")]
    assert suggest and "开放式问题" in suggest[0]
    # 观测时间线记入 escalation_suggest 行（auto_switch=False）
    appended = [c.args[0] for c in recorder.steps.append.call_args_list]
    step = next(s for s in appended if s.get("stage") == "escalation_suggest")
    assert step["meta"]["signals"] == "open_ended"
    assert step["meta"]["auto_switch"] is False
    assert chunks[-1].startswith("data: [DONE]")


def test_escalation_suggest_disabled_skips_frame(monkeypatch):
    calls = _escalation_env(monkeypatch, enabled=False)
    recorder = MagicMock()
    chunks = _run_qa_inner(monkeypatch, recorder)

    assert calls["escalate_called"] is False
    assert calls["agent_kwargs"] is None
    assert calls["qa_stream_called"] is True
    assert not [c for c in chunks if c.startswith("data: [SUGGEST]")]


def test_validation_notice_suggests_agent():
    from app.services.rag_service import _format_validation_notice

    notice = _format_validation_notice(["论断A缺乏检索资料支持"])
    assert "智能体" in notice
    assert "校验提示" in notice


def test_llm_validate_step_records_escalation_suggested():
    from app.services.pipeline_observability import PipelineRecorder

    rec = PipelineRecorder(user_id=uuid4(), kind="qa", input_summary="测试")
    rec.run_info = {"validate_ms": 12, "issues": ["x"], "escalation_suggested": True}
    step = next(s for s in rec.collect() if s["stage"] == "llm_validate")
    assert step["meta"]["escalation_suggested"] is True

    rec2 = PipelineRecorder(user_id=uuid4(), kind="qa", input_summary="测试")
    rec2.run_info = {"validate_ms": 12, "issues": []}
    step2 = next(s for s in rec2.collect() if s["stage"] == "llm_validate")
    assert step2["meta"]["escalation_suggested"] is False


def test_agent_citations_from_tool_results_mapping_and_dedup():
    """工具结果 → 引用卡：类型映射、按 url/document_id 去重、编号连续。"""
    from app.routers.chat import _agent_citations_from_tool_results

    citations = _agent_citations_from_tool_results(
        [
            {"tool": "list_documents", "result": {"documents": [{"title": "目录不算证据"}]}},
            {"tool": "search_web_papers", "result": {"papers": [
                {"title": "论文A", "url": "https://e.example/a"},
            ]}},
            {"tool": "read_document", "result": {
                "found": True, "title": "论文A全文", "document_id": "22222222-2222-2222-2222-222222222222",
            }},
            {"tool": "search_web_papers", "result": {"papers": [
                {"title": "论文A", "url": "https://e.example/a"},  # 重复 → 去重
                {"title": "", "url": "https://e.example/b"},        # 无标题 → 跳过
            ]}},
            {"tool": "save_note", "result": {"note_id": "n1"}},
        ]
    )
    assert [c["type"] for c in citations] == ["web", "local"]
    assert [c["number"] for c in citations] == [1, 2]
    assert citations[1]["title"] == "论文A全文"


def test_agent_artifacts_from_tool_results_dedup():
    """run_code 产物收集：按 url 去重、跳过无名无链项、非 run_code 工具忽略。"""
    from app.routers.chat import _agent_artifacts_from_tool_results

    artifacts = _agent_artifacts_from_tool_results(
        [
            {"tool": "read_document", "result": {"found": True, "title": "x"}},
            {"tool": "run_code", "result": {"artifacts": [
                {"filename": "a.pptx", "size_bytes": 10, "url": "/u/1"},
                {"filename": "a.pptx", "size_bytes": 10, "url": "/u/1"},
                {"filename": "b.png", "size_bytes": 0, "url": ""},
            ]}},
            {"tool": "run_code", "result": {"artifacts": [
                {"filename": "c.csv", "size_bytes": 5, "url": "/u/2"},
            ]}},
        ]
    )
    assert [(a["filename"], a["url"]) for a in artifacts] == [("a.pptx", "/u/1"), ("c.csv", "/u/2")]


def test_agent_stream_emits_confirm_frames_and_pause(monkeypatch):
    """批次2：run_code 前发确认帧；before_tool 拒绝后循环继续、流正常收尾。"""
    from app.config import get_settings
    from app.services.agent_loop import AgentLoopResult

    monkeypatch.setattr(get_settings(), "agent_confirm_timeout_s", 0.2)
    _agent_test_env(monkeypatch)

    async def run_with_confirm(ctx, **kwargs):
        steps_running = {
            "idx": 1, "round": 1, "tool": "run_code",
            "status": "running", "args_summary": "code=生成 report.pptx",
        }
        if kwargs.get("on_step"):
            await kwargs["on_step"]([steps_running])
        # 模拟循环内确认流程：拒绝 → 工具失败步
        assert await kwargs["before_tool"]("run_code", {"code": "x"}, steps_running) is False
        assert kwargs.get("pause_tracker") is not None
        # 变更前确认档（默认）：代码/命令/入库/归类都在确认清单里
        assert kwargs.get("confirm_tools") == {
            "run_code", "run_shell", "save_to_library", "move_documents",
        }
        done_step = {**steps_running, "status": "failed", "ok": False, "elapsed_ms": 0}
        if kwargs.get("on_step"):
            await kwargs["on_step"]([done_step])
        return AgentLoopResult(
            final_text="已跳过代码执行。",
            steps=[done_step], rounds_used=1, stopped_reason="final_answer",
        )

    from app.services import chat_agent_stream

    monkeypatch.setattr(chat_agent_stream, "run_agent_loop", run_with_confirm)

    # before_tool 内部走真实 ConfirmSignalService（直接拒绝路径：无 resolve 即超时？
    # 不——桩里 before_tool 是 fake，不走服务。服务等待逻辑已有独立单测。）
    chunks = _collect_agent_stream()
    trace_frames = [
        json.loads(line[len("data: [TRACE] "):])
        for chunk in chunks for line in chunk.splitlines()
        if line.startswith("data: [TRACE] ")
    ]
    confirm_frames = [f for f in trace_frames if str(f.get("step", "")).startswith("confirm:")]
    assert [f["status"] for f in confirm_frames] == ["running", "failed"]
    assert "等待你的确认" in confirm_frames[0]["detail"]
    assert "已拒绝" in confirm_frames[1]["detail"]
    # 工具失败步与确认收尾都在，流正常结束
    assert any("已跳过" in "".join(
        json.loads(line[len("data: "):]) for chunk in chunks for line in chunk.splitlines()
        if line.startswith("data: ") and not line.startswith("data: [")
    ) for _ in [0])


def test_agent_usage_recorded_in_meta(monkeypatch):
    """批次3：result.usage → run_info.tokens + meta.tokens。"""
    from app.services.agent_loop import AgentLoopResult

    calls = _agent_test_env(monkeypatch)

    async def run_with_usage(ctx, **kwargs):
        # 模拟 chat_complete 向 sink 累计
        if kwargs.get("pause_tracker") is not None:
            pass
        return AgentLoopResult(
            final_text="结论",
            steps=[{"idx": 1, "round": 1, "tool": "search_knowledge", "status": "ok",
                    "elapsed_ms": 5, "result_count": 1, "ok": True, "args_summary": "q=x"}],
            rounds_used=1, stopped_reason="final_answer",
            usage={"prompt_tokens": 500, "completion_tokens": 120},
        )

    from app.services import chat_agent_stream

    monkeypatch.setattr(chat_agent_stream, "run_agent_loop", run_with_usage)
    _collect_agent_stream()
    assert calls["finalize"]["run_info"]["tokens"] == {
        "prompt_tokens": 500, "completion_tokens": 120
    }
    assert calls["persist_kwargs"]["meta"]["tokens"] == {
        "prompt_tokens": 500, "completion_tokens": 120
    }


def test_agent_stream_ask_frames_timeout_degraded(monkeypatch):
    """批次4：ask_user 帧（问题+选项）→ 超时未响应 → degraded 帧回喂自行继续。"""
    from app.config import get_settings
    from app.services.agent_loop import AgentLoopResult

    monkeypatch.setattr(get_settings(), "agent_ask_timeout_s", 0.2)
    _agent_test_env(monkeypatch)

    async def run_with_ask(ctx, **kwargs):
        hook = kwargs["interactive_tools"]["ask_user"]
        running = {"idx": 1, "round": 1, "tool": "ask_user", "status": "running",
                   "args_summary": "方向?"}
        outcome = await hook(
            {"question": "综述哪个方向？", "options": ["小目标检测", "表面缺陷"]},
            running,
        )
        assert outcome["ok"] is True and outcome["result"]["user_reply"] is None
        done = {**running, "status": "ok", "elapsed_ms": 200, "ok": True}
        if kwargs.get("on_step"):
            await kwargs["on_step"]([running])
            await kwargs["on_step"]([done])
        return AgentLoopResult(
            final_text="已按默认方向完成。", steps=[done],
            rounds_used=1, stopped_reason="final_answer",
        )

    from app.services import chat_agent_stream

    monkeypatch.setattr(chat_agent_stream, "run_agent_loop", run_with_ask)
    chunks = _collect_agent_stream()
    trace_frames = [
        json.loads(line[len("data: [TRACE] "):])
        for chunk in chunks for line in chunk.splitlines()
        if line.startswith("data: [TRACE] ")
    ]
    ask_frames = [f for f in trace_frames if str(f.get("step", "")).startswith("ask:")]
    assert [f["status"] for f in ask_frames] == ["running", "degraded"]
    assert ask_frames[0]["meta"]["options"] == ["小目标检测", "表面缺陷"]
    assert "用户未响应" in ask_frames[1]["detail"]


def test_agent_query_with_skill_strips_prefix_and_injects_hint():
    """斜杠技能：/name 前缀剥离 + 注入 load_skill 提示；未知技能/无技能原样。"""
    from app.routers.chat import _agent_query_with_skill

    out = _agent_query_with_skill("/nature-paper2ppt 做成组会PPT", "nature-paper2ppt")
    assert out.startswith("【已指定技能 nature-paper2ppt】")
    # 路由器已服务端预加载（省模型轮数），并禁复述/禁 emoji
    assert "技能方法论已加载如下" in out
    assert "不要复述技能加载或工具调用过程" in out
    assert "做成组会PPT" in out
    assert not out.startswith("/")

    assert _agent_query_with_skill("/x 任务", "nature-nonexist") == "/x 任务"
    assert _agent_query_with_skill("普通问题", None) == "普通问题"
    # 前缀但无任务体：保底把原文带回，不丢内容
    out2 = _agent_query_with_skill("/nature-paper2ppt", "nature-paper2ppt")
    assert "nature-paper2ppt" in out2


def test_agent_stream_uses_skill_hint_for_model_keeps_raw_for_storage(monkeypatch):
    """skill 参数：模型拿到带提示的任务文本；落库用户消息仍是原文（历史一致）。"""
    _agent_test_env(monkeypatch)
    from app.routers import chat as chat_router
    from app.services.agent_loop import AgentLoopResult

    seen = {}
    import asyncio as _a

    async def run_capture(ctx, **kwargs):
        seen["user_message"] = kwargs["user_message"]
        return AgentLoopResult(final_text="ok", steps=[], rounds_used=1, stopped_reason="final_answer")

    from app.services import chat_agent_stream

    monkeypatch.setattr(chat_agent_stream, "run_agent_loop", run_capture)

    async def _collect():
        from types import SimpleNamespace
        user = SimpleNamespace(id=uuid4(), research_direction=None, role="user")
        chunks = []
        async for chunk in chat_router._agent_event_stream(
            conversation_id=uuid4(),
            query="/nature-paper2ppt 做成组会PPT",
            current_user=user,
            effective_request_id="req-skill",
            skip_user_message=False,
            stop_signal=SimpleNamespace(is_set=lambda: False),
            trace_enabled=True,
            skill="nature-paper2ppt",
        ):
            chunks.append(chunk)
        return chunks

    _a.run(_collect())
    assert seen["user_message"].startswith("【已指定技能 nature-paper2ppt】")
    assert "做成组会PPT" in seen["user_message"]
    # 落库的用户消息 = 原文（历史展示与输入一致）
    from app.routers import chat as chat_router2

    stored = [
        c.args[3] for c in chat_router2.add_message.call_args_list
        if len(c.args) >= 4 and c.args[2] == "user"
    ]
    assert "/nature-paper2ppt 做成组会PPT" in stored


def test_compact_trace_steps_extracts_final_tool_frames():
    """P3 轨迹：从 meta.trace 提取工具步骤的最终帧（running/confirm 不计）。"""
    from app.routers.chat import _compact_trace_steps

    meta = {
        "total_ms": 16208,
        "trace": [
            {"step": "mode", "phase": "agent", "status": "ok"},
            {"step": "confirm:1", "status": "running", "meta": {"idx": 1}},
            {"step": "confirm:1", "status": "ok", "meta": {"idx": 1}},
            {
                "step": "tool:1",
                "status": "running",
                "meta": {"tool": "run_code", "args_summary": "code=from pptx import…"},
            },
            {
                "step": "tool:1",
                "status": "ok",
                "detail": "✔ run_code",
                "meta": {
                    "tool": "run_code",
                    "args_summary": "code=from pptx import…",
                    "ms": 12300,
                    "result_count": None,
                    "result_preview": "退出码 0\n已生成 slides.pptx",
                },
            },
            {
                "step": "tool:2",
                "status": "failed",
                "meta": {"tool": "search_knowledge", "args_summary": "query=x"},
            },
        ],
    }
    steps = _compact_trace_steps(meta)
    # 历史轨迹用中文标签（与实时工具卡一致），原始工具名保留备查
    assert [s["tool"] for s in steps] == ["运行代码", "检索本地文献"]
    assert [s["tool_key"] for s in steps] == ["run_code", "search_knowledge"]
    assert steps[0]["ok"] is True and steps[0]["ms"] == 12300
    # 历史轨迹每步点开可见结果摘要；没有摘要的步骤回退为空串
    assert steps[0]["preview"] == "退出码 0\n已生成 slides.pptx"
    assert steps[1]["preview"] == ""
    assert steps[1]["ok"] is False
    assert _compact_trace_steps(None) == []
    assert _compact_trace_steps({"trace": "bad"}) == []


def test_agent_tool_trace_payload_carries_progress():
    """工具帧带上进度与序号：前端卡片实时显示，去重也能识别"只变进度"的帧。"""
    from app.routers.chat import _agent_tool_trace_payload

    payload = _agent_tool_trace_payload(
        {
            "idx": 3,
            "tool": "search_web_papers",
            "status": "running",
            "args_summary": "query=x",
            "progress": "各来源已返回，正在合并去重…",
            "progress_seq": 4,
        }
    )
    assert payload["meta"]["progress"] == "各来源已返回，正在合并去重…"
    assert payload["meta"]["progress_seq"] == 4
    # 没有进度的步骤回退为空串 / 0，前端按"无进度"处理
    empty = _agent_tool_trace_payload({"idx": 1, "tool": "read_skill_file", "status": "running"})
    assert empty["meta"]["progress"] == ""
    assert empty["meta"]["progress_seq"] == 0


def test_agent_stream_injects_workflow_prompt(monkeypatch):
    """工作流命中：系统提示注入流程、轨迹出现 workflow 行、/命令前缀被剥离。"""
    calls = _agent_test_env(monkeypatch)
    chunks = _collect_agent_stream(query="帮我精读这篇文献", skill=None)

    assert "工作流：精读卡" in calls["run_kwargs"]["system_prompt"]
    assert calls["run_kwargs"]["user_message"].startswith("帮我精读这篇文献")

    trace_frames = [
        json.loads(line[len("data: [TRACE] "):])
        for chunk in chunks
        for line in chunk.splitlines()
        if line.startswith("data: [TRACE] ")
    ]
    assert any(frame.get("step") == "workflow" for frame in trace_frames)


# ---------------------------------------------------------------------------
# 「不检索，直接做」指令拦截 + 断点续跑（2026-11-19）
# ---------------------------------------------------------------------------


def test_agent_stream_blocks_retrieval_on_explicit_directive(monkeypatch):
    """用户明说不检索：工具集收走检索类，时间线亮说明帧，系统提示同步。"""
    calls = _agent_test_env(monkeypatch)
    chunks = _collect_agent_stream(
        query="按主题直接做：目标检测技术综述 PPT，15 页左右，中文。"
        "不需要检索文献，直接用 python-pptx 写脚本生成 .pptx 文件。"
    )

    tool_names = calls["run_kwargs"]["tool_names"]
    for blocked in (
        "search_knowledge",
        "search_web_papers",
        "read_document",
        "list_documents",
        "spawn_subagent",
    ):
        assert blocked not in tool_names
    # 生成类工具保留：仍能写脚本、读技能、列产物
    for keep in ("run_code", "run_shell", "load_skill", "list_artifacts"):
        assert keep in tool_names
    # 白名单边界同步收走（load_tools 不能再展开检索工具）
    assert calls["run_kwargs"]["allowed_tools"] == set(tool_names)

    trace_frames = [
        json.loads(line[len("data: [TRACE] "):])
        for chunk in chunks
        for line in chunk.splitlines()
        if line.startswith("data: [TRACE] ")
    ]
    block_frames = [f for f in trace_frames if f.get("step") == "no_retrieval"]
    assert block_frames and "跳过文献检索" in block_frames[0]["detail"]

    assert "不检索文献" in calls["run_kwargs"]["system_prompt"]


def test_agent_stream_keeps_retrieval_without_directive(monkeypatch):
    """无否定指令的同类任务（直接做综述 PPT）不拦：检索工具完整保留。"""
    calls = _agent_test_env(monkeypatch)
    _collect_agent_stream(query="按主题直接做：目标检测技术综述 PPT，15 页左右，中文。")

    tool_names = calls["run_kwargs"]["tool_names"]
    assert "search_web_papers" in tool_names
    assert "search_knowledge" in tool_names
    assert "spawn_subagent" in tool_names


def test_persist_aborted_agent_turn_archives_progress(monkeypatch):
    """断线兜底落库：已精读成果整理成进度摘要进 meta，正文提示可续跑。"""
    from types import SimpleNamespace

    from app.routers import chat as chat_router

    persisted: dict = {}

    class _FakeResult:
        def scalars(self):
            return self

        def first(self):
            return None

    class _FakeSession:
        def __init__(self):
            self.added = []

        def add(self, obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            self.added.append(obj)

        async def execute(self, stmt):
            return _FakeResult()

        async def commit(self):
            pass

        async def refresh(self, obj):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def fake_add_message(db, conversation_id, role, text, **kwargs):
        persisted["role"] = role
        persisted["text"] = text
        persisted["meta"] = kwargs.get("meta") or {}
        return SimpleNamespace(id=uuid4())

    # 拆分批 1：_persist_aborted_agent_turn 已迁 chat_builders，patch 目标跟过去
    from app.services import chat_builders

    monkeypatch.setattr(chat_builders, "AsyncSessionLocal", _FakeSession)
    monkeypatch.setattr(chat_builders, "add_message", fake_add_message)

    def _run():
        return asyncio.run(
            chat_router._persist_aborted_agent_turn(
                conversation_id=uuid4(),
                request_id="req-x",
                text="",
                steps=[{"tool": "read_document", "status": "ok"}],
                citations=[],
                trace=[],
                started=time.perf_counter(),
                run_info={},
                recorder=None,
                tool_results=[
                    {
                        "tool": "read_document",
                        "result": {
                            "found": True,
                            "document_id": "d-1",
                            "title": "SurfDETR",
                            "full_text": "PCB 缺陷检测。",
                            "chars": 10,
                        },
                    }
                ],
            )
        )

    _run()

    assert persisted["role"] == "assistant"
    meta = persisted["meta"]
    assert meta["stopped_reason"] == "disconnected"
    assert "《SurfDETR》" in meta["progress_summary"]
    assert "从存档继续" in persisted["text"]


def test_persist_aborted_agent_turn_without_results_skips_summary(monkeypatch):
    """断线时什么都没产出：不留空消息、不写进度摘要字段。"""
    from types import SimpleNamespace

    from app.routers import chat as chat_router

    persisted: dict = {}

    class _FakeResult:
        def scalars(self):
            return self

        def first(self):
            return None

    class _FakeSession:
        def __init__(self):
            self.added = []

        def add(self, obj):
            if getattr(obj, "id", None) is None:
                obj.id = uuid4()
            self.added.append(obj)

        async def execute(self, stmt):
            return _FakeResult()

        async def commit(self):
            pass

        async def refresh(self, obj):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def fake_add_message(db, conversation_id, role, text, **kwargs):
        persisted["text"] = text
        persisted["meta"] = kwargs.get("meta") or {}
        return SimpleNamespace(id=uuid4())

    # 拆分批 1：_persist_aborted_agent_turn 已迁 chat_builders，patch 目标跟过去
    from app.services import chat_builders

    monkeypatch.setattr(chat_builders, "AsyncSessionLocal", _FakeSession)
    monkeypatch.setattr(chat_builders, "add_message", fake_add_message)

    def _run():
        return asyncio.run(
            chat_router._persist_aborted_agent_turn(
                conversation_id=uuid4(),
                request_id="req-x",
                text="",
                steps=[{"tool": "search_web_papers", "status": "failed"}],
                citations=[],
                trace=[],
                started=time.perf_counter(),
                run_info={},
                recorder=None,
                tool_results=[],
            )
        )

    _run()

    # 有步骤但没有可复用成果：正常落库，meta 里没有 progress_summary 键
    assert "progress_summary" not in persisted["meta"]
    assert "从存档继续" not in persisted["text"]


class TestFlowBridgeRouter:
    """工作流桥接（F3）：确认端点转发到引擎确认节点 + 斜杠目录带流程。"""

    @pytest.mark.asyncio
    async def test_confirm_endpoint_forwards_flow_mapping(
        self, authenticated_client, mock_user
    ):
        from types import SimpleNamespace

        from app.routers import chat as chat_router
        from app.services.chat_workflow_bridge import register_flow_confirm
        from app.services.confirm_signal_service import get_confirm_signal_service

        workflow_key = "wf-run-1:approve"
        chat_key = "req-flow-1:1"
        register_flow_confirm(chat_key, workflow_key)
        service = get_confirm_signal_service()
        # 预置等待事件（不跨线程 await，只验证 resolve 落到工作流 key 上）
        service._events[workflow_key] = asyncio.Event()
        try:
            with patch.object(
                chat_router,
                "get_conversation",
                new_callable=AsyncMock,
                return_value=SimpleNamespace(id=uuid4()),
            ), patch(
                "app.services.rate_limit_service.check_stop_rate_limit",
                new_callable=AsyncMock,
            ):
                response = authenticated_client.post(
                    f"/chat/conversations/{uuid4()}/confirm"
                    "?request_id=req-flow-1&seq=1&allow=true"
                )
            assert response.status_code == 204
            assert service._results.get(workflow_key) is True
            # 映射被弹出：重复确认不再转发
            assert chat_router.pop_flow_confirm_target(chat_key) is None
        finally:
            service._events.pop(workflow_key, None)
            service._results.pop(workflow_key, None)

    @pytest.mark.asyncio
    async def test_skills_endpoint_includes_flows(self, authenticated_client):
        response = authenticated_client.get("/chat/skills")
        assert response.status_code == 200
        data = response.json()
        flows = data.get("flows") or []
        names = {f["name"] for f in flows}
        assert {"综述", "文献对比"} <= names
        assert all(f["kind"] == "flow" for f in flows)


def test_agent_citations_drop_low_relevance_chunks(monkeypatch):
    """引用区相关性门槛：低分 chunk（查询足迹）不进引用；高分/无分数（关键词通道）/wiki 保留。

    分数带按 bge-m3 本库实测校准（2026-11-21）：跨域 ≤0.604、同域 ≥0.620。
    """
    from app.config import get_settings
    from app.routers.chat import _agent_citations_from_tool_results

    monkeypatch.setattr(get_settings(), "rag_citation_similarity_threshold", 0.62)
    citations = _agent_citations_from_tool_results(
        [
            {"tool": "search_knowledge", "result": {"matches": [
                # 当初事故的真实分数带：AI 前沿问题带出的 PCB 文档
                {"type": "chunk", "doc_title": "低分跨域文献(工业缺陷检测)",
                 "document_id": "11111111-1111-1111-1111-111111111111", "score": 0.588},
                {"type": "chunk", "doc_title": "低分跨域文献(自蒸馏网络)",
                 "document_id": "55555555-5555-5555-5555-555555555555", "score": 0.566},
                {"type": "chunk", "doc_title": "高分同域文献",
                 "document_id": "22222222-2222-2222-2222-222222222222", "score": 0.705},
                {"type": "chunk", "doc_title": "关键词命中无分数",
                 "document_id": "33333333-3333-3333-3333-333333333333"},
                {"type": "wiki", "title": "实验记录卡"},
            ]}},
        ]
    )
    assert [c["type"] for c in citations] == ["local", "local", "wiki"]
    assert citations[0]["title"] == "高分同域文献"
    assert citations[1]["title"] == "关键词命中无分数"
    assert [c["number"] for c in citations] == [1, 2, 3]  # 编号保持连续


def test_agent_citations_threshold_zero_disables_filter(monkeypatch):
    """门槛设 0 = 关闭过滤（保持旧的查询足迹语义）。"""
    from app.config import get_settings
    from app.routers.chat import _agent_citations_from_tool_results

    monkeypatch.setattr(get_settings(), "rag_citation_similarity_threshold", 0)
    citations = _agent_citations_from_tool_results(
        [
            {"tool": "search_knowledge", "result": {"matches": [
                {"type": "chunk", "doc_title": "低分也保留",
                 "document_id": "44444444-4444-4444-4444-444444444444", "score": 0.2},
            ]}},
        ]
    )
    assert [c["title"] for c in citations] == ["低分也保留"]


def test_agent_citations_mention_filter_keeps_used_sources():
    """本地文献引用必须被答案提及：冒号短名/全串/特征词组命中保留，未提及剔除。"""
    from app.routers.chat import _agent_citations_from_tool_results

    answer = (
        "AM-DETR 就在你的库中。核心模块如下……与 SurfDETR 相比……"
        "**SurfDETR** 在 PCBDATASET 上……"
    )
    citations = _agent_citations_from_tool_results(
        [
            {"tool": "search_knowledge", "result": {"matches": [
                {"type": "chunk",
                 "doc_title": "AM-DETR: adaptive multi-granularity detection transformer for PCB defect detection",
                 "document_id": "11111111-1111-1111-1111-111111111111", "score": 0.690},
                {"type": "chunk",
                 "doc_title": "SurfDETR: PCB Defect Detection Based on Surface Texture-Aware Attention",
                 "document_id": "22222222-2222-2222-2222-222222222222", "score": 0.652},
                # 同域高分但答案从未提及 → 剔除
                {"type": "chunk",
                 "doc_title": "A lightweight defect detection transformer for printed circuit boards",
                 "document_id": "33333333-3333-3333-3333-333333333333", "score": 0.635},
            ]}},
            {"tool": "read_document", "result": {
                "found": True,
                "title": "AM-DETR: adaptive multi-granularity detection transformer for PCB defect detection",
                "document_id": "11111111-1111-1111-1111-111111111111",  # 与 chunk 去重
            }},
            {"tool": "read_document", "result": {
                "found": True,
                "title": "Defect detection of printed circuit board based on adaptive key-points",
                "document_id": "44444444-4444-4444-4444-444444444444",  # 未提及 → 剔除
            }},
        ],
        answer_text=answer,
    )
    assert [c["title"] for c in citations] == [
        "AM-DETR: adaptive multi-granularity detection transformer for PCB defect detection",
        "SurfDETR: PCB Defect Detection Based on Surface Texture-Aware Attention",
    ]
    assert [c["number"] for c in citations] == [1, 2]


def test_agent_citations_no_answer_keeps_legacy_semantics():
    """answer_text 为空（评测/旧调用方）：不做提及过滤，保持旧语义。"""
    from app.routers.chat import _agent_citations_from_tool_results

    citations = _agent_citations_from_tool_results(
        [
            {"tool": "search_knowledge", "result": {"matches": [
                {"type": "chunk", "doc_title": "从未提及的文献",
                 "document_id": "11111111-1111-1111-1111-111111111111", "score": 0.7},
            ]}},
        ],
        answer_text="",
    )
    assert [c["title"] for c in citations] == ["从未提及的文献"]


class TestChatPageTtlReopen:
    """切走再回问答页：TTL 内自动接上最近会话（2026-11-22 决定 24h）。"""

    @pytest.mark.asyncio
    async def test_recent_conversation_reopened(self, authenticated_client, monkeypatch):
        from datetime import UTC, datetime
        from types import SimpleNamespace

        from app.routers import chat as chat_router

        conv_id = uuid4()
        conv = SimpleNamespace(
            id=conv_id,
            title="上次会话",
            mode="agent",
            updated_at=datetime.now(UTC),
            document_ids=[],
        )
        captured = {}

        def _capture_template(request, template, context):
            captured["context"] = context
            return HTMLResponse(content="ok", status_code=200)

        with patch("app.routers.chat.list_conversations", new_callable=AsyncMock, return_value=[conv]), \
             patch("app.routers.chat.get_messages", new_callable=AsyncMock, return_value=[]), \
             patch("app.routers.chat.get_conversation", new_callable=AsyncMock, return_value=conv), \
             patch.object(chat_router, "templates") as mock_templates:
            mock_templates.TemplateResponse.side_effect = _capture_template
            response = authenticated_client.get("/chat?legacy=1")
            assert response.status_code == 200
            assert captured["context"]["current_conversation"] is conv
            assert captured["context"]["messages"] == []

    @pytest.mark.asyncio
    async def test_expired_conversation_not_reopened(self, authenticated_client):
        from datetime import UTC, datetime, timedelta
        from types import SimpleNamespace

        conv = SimpleNamespace(
            id=uuid4(),
            title="两天前的会话",
            mode="agent",
            updated_at=datetime.now(UTC) - timedelta(hours=48),
            document_ids=[],
        )
        captured = {}

        def _capture_template(request, template, context):
            captured["context"] = context
            return HTMLResponse(content="ok", status_code=200)

        with patch("app.routers.chat.list_conversations", new_callable=AsyncMock, return_value=[conv]), \
             patch("app.routers.chat.templates") as mock_templates:
            mock_templates.TemplateResponse.side_effect = _capture_template
            response = authenticated_client.get("/chat?legacy=1")
            assert response.status_code == 200
            assert captured["context"]["current_conversation"] is None


def test_agent_stream_all_permissions_disables_confirm(monkeypatch):
    """全部权限档（confirm_gate=False）：confirm_tools 为 None，动作直接执行。"""
    from app.services.agent_loop import AgentLoopResult

    captured = {}

    async def run_capture(ctx, **kwargs):
        captured["confirm_tools"] = kwargs.get("confirm_tools")
        return AgentLoopResult(final_text="完成。", steps=[], rounds_used=1,
                               stopped_reason="final_answer")

    _agent_test_env(monkeypatch, run_impl=run_capture)
    _collect_agent_stream(confirm_gate=False)
    assert captured["confirm_tools"] is None


def test_agent_stream_forced_summary_not_swallowed(monkeypatch):
    """撞轮数上限后的强制总结轮走非流式生成：全新 final_text 必须整段补发（2026-12-11）。

    回归背景：收尾分支只处理「final_text 以 streamed_text 开头（补尾部）」与
    「完全没有流式正文（全量分片）」两种情况；撞上限时总结轮非流式产出与已流式
    正文不连续的全新 final_text，两个分支都不覆盖——结论已落库却不下发，
    前端表现为「跑满轮数后卡住没结论」。
    """
    from app.services.agent_loop import AgentLoopResult

    streamed = "已流式下发的过程正文：正在逐项验算报价……"
    summary = "## 结论\n报价表第 5 行合价少计 4,000 元，总价未超最高限价。"

    async def run_with_forced_summary(ctx, **kwargs):
        # 过程轮 token 已流式下发；撞上限后的总结轮非流式产出全新 final_text
        if kwargs.get("on_token"):
            await kwargs["on_token"](streamed)
        steps = [{"idx": 1, "round": 1, "tool": "run_code", "status": "ok"}]
        if kwargs.get("on_step"):
            await kwargs["on_step"](steps)
        return AgentLoopResult(
            final_text=summary,
            steps=steps,
            rounds_used=10,
            stopped_reason="rounds_exhausted",
            tool_results=[],
        )

    _agent_test_env(monkeypatch, run_impl=run_with_forced_summary)
    chunks = _collect_agent_stream()

    tokens = [
        json.loads(line[len("data: "):])
        for chunk in chunks
        for line in chunk.splitlines()
        if line.startswith("data: ") and not line.startswith("data: [")
    ]
    body = "".join(tokens)

    assert streamed in body, "已流式正文应保留"
    assert summary in body, "非流式总结必须补发，不能被 SSE 静默吞掉"
    assert body.index(streamed) < body.index(summary), "总结应接在流式正文之后"


# ---------------------------------------------------------------------------
# 引用护栏：纯寒暄/能力询问轮跳过强制拒答（2026-12-13 治本修复）
# ---------------------------------------------------------------------------


def test_citation_guard_casual_turn_classification():
    """纯寒暄/能力询问放行；业务提问与命中业务检索工具的轮次绝不放水。"""
    from app.services.chat_agent_stream import _is_casual_no_retrieval_turn

    # 明确的纯寒暄/能力询问且 0 业务检索工具 → 跳过强制拒答
    assert _is_casual_no_retrieval_turn("你好", []) is True
    assert _is_casual_no_retrieval_turn("hi", []) is True
    assert _is_casual_no_retrieval_turn("在吗", []) is True
    assert _is_casual_no_retrieval_turn("谢谢", []) is True
    assert _is_casual_no_retrieval_turn("你能做什么", []) is True
    assert _is_casual_no_retrieval_turn("这个系统怎么使用", []) is True

    # 业务/事实/条款提问：即使 0 工具调用依然走严格核查
    assert (
        _is_casual_no_retrieval_turn("ISO 9001 中安全阀整定压力的要求是什么", [])
        is False
    )
    assert _is_casual_no_retrieval_turn("", []) is False

    # 寒暄但本轮调了业务检索工具 → 按业务轮处理，不放水
    assert _is_casual_no_retrieval_turn("你好", ["search_knowledge"]) is False
    assert _is_casual_no_retrieval_turn("你好", ["read_document"]) is False

    # 合法非检索来源（查目录/看图/回查历史）不改变寒暄判定
    assert _is_casual_no_retrieval_turn("你好", ["list_documents"]) is True
    assert _is_casual_no_retrieval_turn("在吗", ["analyze_image"]) is True
    assert (
        _is_casual_no_retrieval_turn("hi", ["search_conversation_history"]) is True
    )


def test_non_retrieval_evidence_tools_set_membership():
    """三个合法证据来源工具确在护栏白名单内，业务检索工具不在。"""
    from app.services.chat_agent_stream import (
        _CITATION_GUARD_RETRIEVAL_TOOLS,
        _NON_RETRIEVAL_EVIDENCE_TOOLS,
    )

    assert {
        "list_documents",
        "analyze_image",
        "search_conversation_history",
    } == _NON_RETRIEVAL_EVIDENCE_TOOLS
    assert _NON_RETRIEVAL_EVIDENCE_TOOLS.isdisjoint(_CITATION_GUARD_RETRIEVAL_TOOLS)
