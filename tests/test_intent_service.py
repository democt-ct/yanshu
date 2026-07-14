"""意图识别服务单元测试。"""

import pytest

from app.services.intent_service import (
    classify_chat_route,
    force_web_search,
    is_recent_request,
    is_recommendation_request,
    needs_knowledge_base,
    should_use_web_search_for_chat,
)


class TestIsRecommendationRequest:
    def test_recommendation_keywords(self):
        assert is_recommendation_request("推荐几篇目标检测论文") is True
        assert is_recommendation_request("给我推荐顶刊顶会") is True
        assert is_recommendation_request("top conferences for object detection") is True

    def test_non_recommendation(self):
        assert is_recommendation_request("什么是 YOLO") is False
        assert is_recommendation_request("") is False


class TestIsRecentRequest:
    def test_recent_keywords_chinese(self):
        assert is_recent_request("推荐最新论文") is True
        assert is_recent_request("最近有什么进展") is True
        assert is_recent_request("近年目标检测热点") is True
        assert is_recent_request("前沿研究推荐") is True

    def test_recent_keywords_english(self):
        assert is_recent_request("recent papers on object detection") is True
        assert is_recent_request("latest advances in segmentation") is True
        assert is_recent_request("state-of-the-art methods") is True

    def test_not_recent(self):
        assert is_recent_request("推荐几篇论文") is False
        assert is_recent_request("介绍 Transformer") is False
        assert is_recent_request("") is False


class TestForceWebSearch:
    def test_force_web_for_paper_keywords(self):
        assert force_web_search("object detection paper") is True
        assert force_web_search("深度学习模型") is True

    def test_no_force_for_casual(self):
        assert force_web_search("你好") is False
        assert force_web_search("谢谢") is False


class TestNeedsKnowledgeBase:
    @pytest.mark.asyncio
    async def test_plain_concept_question_does_not_need_kb_by_default(self):
        assert await needs_knowledge_base("什么是 YOLO") is False

    @pytest.mark.asyncio
    async def test_related_literature_question_needs_kb_by_rule(self):
        assert await needs_knowledge_base("有没有相关的文献") is True
        assert await needs_knowledge_base("目标检测有没有相关的论文") is True

    @pytest.mark.asyncio
    async def test_recommendation_request_needs_kb_for_non_chat_callers(self):
        assert await needs_knowledge_base("推荐几篇目标检测论文") is True
        assert await needs_knowledge_base("有没有顶刊顶会的文章") is True

    @pytest.mark.asyncio
    async def test_greeting_does_not_need_kb(self):
        assert await needs_knowledge_base("你好") is False


class TestChatRouteDecision:
    @pytest.mark.asyncio
    async def test_greeting_is_casual_without_retrieval(self):
        decision = await classify_chat_route("你好", include_web=True)
        assert decision.mode == "casual"
        assert decision.use_general_web is False
        assert decision.use_academic_search is False

    @pytest.mark.asyncio
    async def test_plain_knowledge_uses_general_web_when_enabled(self):
        decision = await classify_chat_route("什么是 YOLO", include_web=True)
        assert decision.mode == "general_web"
        assert decision.use_general_web is True
        assert decision.use_academic_search is False

    @pytest.mark.asyncio
    async def test_plain_knowledge_uses_llm_when_web_disabled(self):
        decision = await classify_chat_route("什么是 YOLO", include_web=False)
        assert decision.mode == "general_llm"
        assert decision.use_general_web is False
        assert decision.use_academic_search is False

    @pytest.mark.asyncio
    async def test_realtime_question_uses_realtime_web_when_enabled(self):
        decision = await classify_chat_route("当前 FastAPI 最新版本是什么", include_web=True)
        assert decision.mode == "realtime_web"
        assert decision.use_general_web is True
        assert decision.use_academic_search is False

    @pytest.mark.asyncio
    async def test_literature_question_uses_academic_search_not_general_web(self):
        decision = await classify_chat_route("目标检测有没有相关的文献", include_web=True)
        assert decision.mode == "academic_answer"
        assert decision.use_general_web is False
        assert decision.use_academic_search is True

    def test_general_web_rule_excludes_academic_requests(self):
        assert should_use_web_search_for_chat("什么是 YOLO", include_web=True) is True
        assert should_use_web_search_for_chat("有没有相关的文献", include_web=True) is False
        assert should_use_web_search_for_chat("推荐几篇目标检测论文", include_web=True) is False
        assert should_use_web_search_for_chat("你好", include_web=True) is False
