"""意图识别服务单元测试。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.intent_service import (
    classify_intent,
    is_capability_request,
    is_recent_request,
    is_recommendation_request,
)


@pytest.fixture(autouse=True)
def _hermetic_llm_key():
    """测试默认置空 LLM key：灰区意图行为确定（knowledge 兜底）。

    需要驱动 LLM 分支的用例（如 test_llm_need_web_*、test_atomic_llm_*）
    在用例内 patch llm_api_key，patch 叠加后覆盖本夹具。
    """
    from unittest.mock import AsyncMock, MagicMock, patch

    import app.services.intent_service as _intent_mod

    noop_cache = MagicMock()
    noop_cache.get_json = AsyncMock(return_value=None)
    noop_cache.set_json = AsyncMock()
    with patch.object(_intent_mod.settings, "llm_api_key", None), patch(
        "app.services.cache_service.get_search_cache", return_value=noop_cache
    ):
        yield


class TestIsRecommendationRequest:
    def test_recommendation_keywords(self):
        assert is_recommendation_request("推荐几篇目标检测论文") is True
        assert is_recommendation_request("给我推荐顶刊顶会") is True
        assert is_recommendation_request("top conferences for object detection") is True

    def test_non_recommendation(self):
        assert is_recommendation_request("什么是 YOLO") is False
        assert is_recommendation_request("") is False


class TestIsCapabilityRequest:
    def test_capability_phrases(self):
        for q in (
            "你可以帮我干什么呢",
            "你能帮我做什么",
            "你可以做什么",
            "你会干嘛",
            "这个系统有什么功能",
            "平台能干什么",
            "怎么使用这个系统",
        ):
            assert is_capability_request(q) is True, q

    def test_paper_requests_are_not_capability(self):
        for q in (
            "帮我找几篇论文",
            "推荐几篇论文",
            "你能帮我找论文吗",
        ):
            assert is_capability_request(q) is False, q

    def test_help_word_does_not_swallow_paper_requests(self):
        """旧规则里裸的"帮助/怎么用"会把正经论文检索误判为寒暄。"""
        from app.services.intent_service import _fast_classify

        d = _fast_classify("帮我找几篇关于帮助盲人的论文", True)
        assert d is not None and d.category == "literature"

        d = _fast_classify("推荐几篇帮助理解 Transformer 的论文", True)
        assert d is not None and d.category == "literature"

        d = _fast_classify("怎么用 YOLO 训练自己的数据集", True)
        assert d is None or d.category != "casual"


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








class TestClassifyIntent:
    """新统一意图分类器的三类分流测试。"""

    # ── casual ────────────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_greeting_is_casual(self):
        d = await classify_intent("你好", include_web=True)
        assert d.category == "casual"
        assert d.use_local_docs is False
        assert d.use_academic_search is False
        assert d.use_general_web is False

    @pytest.mark.asyncio
    async def test_thanks_is_casual(self):
        d = await classify_intent("谢谢", include_web=True)
        assert d.category == "casual"

    @pytest.mark.asyncio
    async def test_capability_question_is_casual_without_retrieval(self):
        """问助手能做什么 → 不检索，也不能被当成论文推荐。"""
        d = await classify_intent("你可以帮我干什么呢", include_web=True)

        assert d.category == "casual"
        # answer_mode 沿用兼容约定：非文献类统一 default，能力类型由 plan.question_type 承载
        assert d.answer_mode == "default"
        assert d.use_local_docs is False
        assert d.use_academic_search is False
        assert d.use_general_web is False

    # ── knowledge ─────────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_concept_question_is_knowledge_without_web(self):
        """纯概念问题 → knowledge，默认不联网检索。"""
        d = await classify_intent("什么是 YOLO", include_web=True)
        assert d.category == "knowledge"
        assert d.use_general_web is False
        assert d.use_academic_search is False
        assert d.use_local_docs is False

    @pytest.mark.asyncio
    async def test_concept_question_no_web_when_disabled(self):
        """关闭联网时，知识类问题不联网检索。"""
        d = await classify_intent("什么是 YOLO", include_web=False)
        assert d.category == "knowledge"
        assert d.use_general_web is False

    @pytest.mark.asyncio
    async def test_freshness_question_uses_general_web(self):
        """命中时效/版本信号的常规问答才启用联网检索。"""
        d = await classify_intent("YOLO 最新版本是什么", include_web=True)
        assert d.category == "knowledge"
        assert d.use_general_web is True
        assert d.use_academic_search is False

    @pytest.mark.asyncio
    async def test_verification_question_uses_general_web(self):
        """命中事实核验信号（"是真的吗"）的常规问答启用联网检索。"""
        d = await classify_intent("YOLOv8 比 YOLOv5 快很多，是真的吗", include_web=True)
        assert d.category == "knowledge"
        assert d.use_general_web is True

    @pytest.mark.asyncio
    async def test_freshness_question_respects_web_toggle_off(self):
        """用户关闭联网开关时，即使命中时效信号也不检索。"""
        d = await classify_intent("YOLO 最新版本是什么", include_web=False)
        assert d.category == "knowledge"
        assert d.use_general_web is False

    @pytest.mark.asyncio
    async def test_year_signal_uses_general_web(self):
        """包含年份的常规问答视为时效性问题。"""
        d = await classify_intent("2024 年目标检测有哪些新模型", include_web=True)
        assert d.category == "knowledge"
        assert d.use_general_web is True

    @pytest.mark.asyncio
    async def test_llm_need_web_true_enables_general_web(self):
        """LLM 分类输出 need_web=true 时，knowledge 类启用联网检索。"""

        class _FakeResponse:
            def __init__(self, content):
                self._content = content

            def raise_for_status(self):
                return None

            def json(self):
                return {"choices": [{"message": {"content": self._content}}]}

        class _FakeClient:
            def __init__(self, content):
                self._content = content

            async def post(self, *args, **kwargs):
                return _FakeResponse(self._content)

        with patch(
            "app.services.intent_service.settings.llm_api_key", "test-key"
        ), patch(
            "app.services.intent_service.get_async_client",
            return_value=_FakeClient(
                '{"category": "knowledge", "mode": "default", "need_web": true}'
            ),
        ):
            d = await classify_intent("某时效性冷门问题", include_web=True)

        assert d.category == "knowledge"
        assert d.use_general_web is True

    @pytest.mark.asyncio
    async def test_llm_need_web_false_keeps_general_web_off(self):
        """LLM 分类输出 need_web=false 时，knowledge 类不联网。"""

        class _FakeResponse:
            def __init__(self, content):
                self._content = content

            def raise_for_status(self):
                return None

            def json(self):
                return {"choices": [{"message": {"content": self._content}}]}

        class _FakeClient:
            def __init__(self, content):
                self._content = content

            async def post(self, *args, **kwargs):
                return _FakeResponse(self._content)

        with patch(
            "app.services.intent_service.settings.llm_api_key", "test-key"
        ), patch(
            "app.services.intent_service.get_async_client",
            return_value=_FakeClient(
                '{"category": "knowledge", "mode": "default", "need_web": false}'
            ),
        ):
            d = await classify_intent("某概念性冷门问题", include_web=True)

        assert d.category == "knowledge"
        assert d.use_general_web is False

    # ── literature（规则层直接命中）────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_explicit_retrieval_is_literature(self):
        d = await classify_intent("有没有相关的文献", include_web=True)
        assert d.category == "literature"
        assert d.use_academic_search is True

    @pytest.mark.asyncio
    async def test_recommendation_request_is_literature(self):
        d = await classify_intent("推荐几篇目标检测顶刊论文", include_web=True)
        assert d.category == "literature"
        assert d.answer_mode == "recommendation"
        assert d.use_academic_search is True

    @pytest.mark.asyncio
    async def test_deep_reading_request_is_literature(self):
        d = await classify_intent("分析这篇论文的创新点", include_web=True)
        assert d.category == "literature"
        assert d.answer_mode == "deep_reading"
        assert d.use_local_docs is True

    @pytest.mark.asyncio
    async def test_survey_request_is_literature(self):
        d = await classify_intent("帮我梳理一下目标检测的研究现状", include_web=True)
        assert d.category == "literature"
        assert d.answer_mode == "survey"

    @pytest.mark.asyncio
    async def test_writing_request_is_literature(self):
        d = await classify_intent("帮我写一下摘要", include_web=True)
        assert d.category == "literature"
        assert d.answer_mode == "writing"

    # ── 语义属性一致性检查 ─────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_casual_never_triggers_retrieval(self):
        """寒暄类任何情况下都不触发检索。"""
        for q in ("你好", "谢谢", "好的", "再见", "ok"):
            d = await classify_intent(q, include_web=True)
            assert d.category == "casual", f"{q!r} 应为 casual，实际 {d.category}"
            assert not d.use_local_docs
            assert not d.use_academic_search
            assert not d.use_general_web

    @pytest.mark.asyncio
    async def test_literature_never_uses_general_web(self):
        """文献类走学术检索，不走普通网页检索。"""
        queries = [
            "帮我找几篇目标检测论文",
            "推荐顶刊顶会论文",
            "分析这篇论文的创新点",
        ]
        for q in queries:
            d = await classify_intent(q, include_web=True)
            assert d.category == "literature", f"{q!r} 应为 literature，实际 {d.category}"
            assert d.use_general_web is False, f"{q!r} 不应使用 general_web"



# ── 低置信度降级与方向隔离（P1）──────────────────────────────────────────────

def _fake_llm_class(content: str):
    """构造返回固定 JSON 的假 LLM 客户端。"""
    from unittest.mock import patch

    class _FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": content}}]}

    class _FakeClient:
        async def post(self, *args, **kwargs):
            return _FakeResponse()

    return patch(
        "app.services.intent_service.settings.llm_api_key", "test-key"
    ), patch(
        "app.services.intent_service.get_async_client", return_value=_FakeClient()
    )


@pytest.mark.asyncio
async def test_low_confidence_knowledge_falls_back_to_local_retrieval():
    """LLM 低置信度判 knowledge 时，降级为附带本地文献检索的 literature。"""
    key_patch, client_patch = _fake_llm_class(
        '{"category": "knowledge", "mode": "default", "need_web": false, "confidence": 0.3}'
    )
    with key_patch, client_patch:
        d = await classify_intent("某个介于概念与文献之间的冷门问题", include_web=True)

    assert d.category == "literature"
    assert d.answer_mode == "default"
    assert d.use_local_docs is True
    assert d.use_academic_search is False


@pytest.mark.asyncio
async def test_high_confidence_knowledge_stays_knowledge():
    """LLM 高置信度判 knowledge 时维持原决策，不触发降级。"""
    key_patch, client_patch = _fake_llm_class(
        '{"category": "knowledge", "mode": "default", "need_web": false, "confidence": 0.9}'
    )
    with key_patch, client_patch:
        d = await classify_intent("某个概念性冷门问题", include_web=True)

    assert d.category == "knowledge"
    assert d.use_local_docs is False


@pytest.mark.asyncio
async def test_intent_cache_isolated_by_research_direction():
    """同一问题在不同研究方向下使用不同的意图缓存 key，prompt 携带方向。"""
    from unittest.mock import patch

    set_keys: list[str] = []
    prompts: list[str] = []

    class _FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {"message": {"content": '{"category": "knowledge", "mode": "default", "need_web": false}'}
                }
            ]
        }

    class _FakeClient:
        async def post(self, url, **kwargs):
            prompts.append(kwargs["json"]["messages"][0]["content"])
            return _FakeResponse()

    cache = MagicMock()
    cache.get_json = AsyncMock(return_value=None)
    cache.set_json = AsyncMock(side_effect=lambda key, value, ttl=None: set_keys.append(key))

    with patch(
        "app.services.intent_service.settings.llm_api_key", "test-key"
    ), patch(
        "app.services.intent_service.get_async_client", return_value=_FakeClient()
    ), patch(
        "app.services.cache_service.get_search_cache", return_value=cache
    ):
        await classify_intent("某冷门问题", include_web=True, research_direction="object_detection")
        await classify_intent("某冷门问题", include_web=True, research_direction="medical_segmentation")

    assert len(set_keys) == 2
    assert set_keys[0] != set_keys[1]
    assert "object_detection" in set_keys[0]
    assert "medical_segmentation" in set_keys[1]
    # prompt 中应携带方向标签（DIRECTION_LABELS 映射后的中文）
    assert any("目标检测" in p for p in prompts)
    assert any("医学" in p for p in prompts)


@pytest.mark.asyncio
async def test_atomic_rule_analysis_and_plan_for_explicit_paper_search():
    """规则层命中时应转成独立能力字段，并生成学术检索计划。"""
    from app.services.intent_service import analyze_query

    analysis, plan = await analyze_query(
        "帮我找几篇目标检测论文",
        include_web=True,
        research_direction="object_detection",
    )

    assert analysis.question_type == "document_qa"
    assert analysis.needs_local_docs is True
    assert analysis.needs_academic_search is True
    assert plan.use_local_docs is True
    assert plan.use_wiki is True
    assert plan.use_academic_search is True
    assert plan.use_general_web is False


@pytest.mark.asyncio
async def test_atomic_plan_blocks_external_search_when_web_disabled():
    """策略层必须覆盖 LLM/规则建议，联网关闭时两个外部开关均关闭。"""
    from app.services.intent_service import QueryAnalysis, _build_retrieval_plan

    analysis = QueryAnalysis(
        resolved_query="最新研究进展",
        question_type="real_time",
        needs_local_docs=False,
        needs_wiki=False,
        needs_academic_search=True,
        needs_general_web=True,
        needs_full_document=False,
        needs_citations=True,
        needs_clarification=False,
        answer_depth="normal",
        confidence=0.9,
        clarification_question=None,
        reasons=("需要最新资料",),
    )
    plan = _build_retrieval_plan(analysis, include_web=False)

    assert plan.use_academic_search is False
    assert plan.use_general_web is False
    assert "用户关闭联网" in plan.reason


@pytest.mark.asyncio
async def test_atomic_plan_requires_document_for_full_reading():
    """LLM 要求全文但没有绑定文献时，策略层转为澄清而非盲目检索。"""
    from app.services.intent_service import QueryAnalysis, _build_retrieval_plan

    analysis = QueryAnalysis(
        resolved_query="分析这篇论文",
        question_type="document_qa",
        needs_local_docs=True,
        needs_wiki=True,
        needs_academic_search=False,
        needs_general_web=False,
        needs_full_document=True,
        needs_citations=False,
        needs_clarification=False,
        answer_depth="detailed",
        confidence=0.8,
        clarification_question=None,
        reasons=("检测到全文分析请求",),
    )
    plan = _build_retrieval_plan(analysis, include_web=True, document_ids=None)

    assert plan.use_full_document is False
    assert "需要全文但未绑定文献" in plan.reason


@pytest.mark.asyncio
async def test_atomic_llm_response_parses_independent_capabilities():
    """灰区 LLM 原子 JSON 不应再依赖 category 字段。"""
    from unittest.mock import patch

    content = '{"resolved_query":"分析 YOLOv8 的实验指标","question_type":"experiment_detail","needs_local_docs":true,"needs_wiki":false,"needs_academic_search":false,"needs_general_web":false,"needs_full_document":false,"needs_citations":true,"needs_clarification":false,"answer_depth":"detailed","confidence":0.88,"reasons":["问题询问实验数字"]}'
    key_patch, client_patch = _fake_llm_class(content)
    with key_patch, client_patch, patch(
        "app.services.cache_service.get_search_cache",
        return_value=type("Cache", (), {"get_json": AsyncMock(return_value=None), "set_json": AsyncMock()})(),
    ):
        from app.services.intent_service import analyze_query

        analysis, plan = await analyze_query("这个实验指标是多少", include_web=True)

    assert analysis.question_type == "experiment_detail"
    assert analysis.needs_local_docs is True
    assert analysis.needs_academic_search is False
    assert plan.show_citations is True


@pytest.mark.asyncio
async def test_atomic_llm_capability_question_skips_all_retrieval():
    """LLM 判为能力询问时：不检索、不引用，归类为 casual。"""
    from unittest.mock import patch

    from app.services.intent_service import (
        _build_retrieval_plan,
        _parse_query_analysis,
        retrieval_plan_to_intent_decision,
    )

    content = '{"resolved_query":"这个平台适合做哪些事情","question_type":"capability","needs_local_docs":false,"needs_wiki":false,"needs_academic_search":false,"needs_general_web":false,"needs_full_document":false,"needs_citations":false,"needs_clarification":false,"answer_depth":"normal","confidence":0.95,"reasons":["询问系统能力"]}'
    key_patch, client_patch = _fake_llm_class(content)
    with key_patch, client_patch, patch(
        "app.services.cache_service.get_search_cache",
        return_value=type("Cache", (), {"get_json": AsyncMock(return_value=None), "set_json": AsyncMock()})(),
    ):
        from app.services.intent_service import analyze_query

        analysis, plan = await analyze_query(
            "给我介绍一下这个平台适合做哪些事情", include_web=True
        )

    assert analysis.question_type == "capability"
    assert plan.question_type == "capability"
    assert plan.use_local_docs is False
    assert plan.use_academic_search is False
    assert plan.use_general_web is False
    assert plan.show_citations is False
    assert retrieval_plan_to_intent_decision(plan).category == "casual"

    # 直接构造能力分析时，策略层同样不打开任何检索开关
    fallback_plan = _build_retrieval_plan(
        _parse_query_analysis(
            {"question_type": "capability", "needs_local_docs": True}, "你能做什么"
        ),
        include_web=True,
    )
    assert fallback_plan.question_type == "capability"
    assert fallback_plan.use_local_docs is False


def test_other_dialogue_act_never_calls_external_retrieval():
    """other 必须是"有出口"的：外部检索关闭，本地资料可保留。"""
    from app.services.intent_service import QueryAnalysis, _build_retrieval_plan

    analysis = QueryAnalysis(
        resolved_query="帮我处理一下",
        question_type="unclear",
        needs_local_docs=True,
        needs_wiki=True,
        needs_academic_search=True,
        needs_general_web=True,
        needs_full_document=False,
        needs_citations=False,
        needs_clarification=False,
        answer_depth="normal",
        confidence=0.6,
        clarification_question=None,
        reasons=("无法归类",),
        dialogue_act="other",
    )
    plan = _build_retrieval_plan(analysis, include_web=True)

    assert plan.dialogue_act == "other"
    assert plan.use_local_docs is True
    assert plan.use_wiki is True
    assert plan.use_academic_search is False
    assert plan.use_general_web is False
    assert plan.needs_clarification is False
    assert "其他类型仅使用本地资料" in plan.reason


def test_other_without_local_goes_direct_answer():
    """没有本地资料时 other 走直接回答，而不是静默丢弃或强行澄清。"""
    from app.services.intent_service import QueryAnalysis, _build_retrieval_plan

    analysis = QueryAnalysis(
        resolved_query="随便聊聊",
        question_type="unclear",
        needs_local_docs=False,
        needs_wiki=False,
        needs_academic_search=True,
        needs_general_web=False,
        needs_full_document=False,
        needs_citations=False,
        needs_clarification=False,
        answer_depth="brief",
        confidence=0.6,
        clarification_question=None,
        reasons=("无法归类",),
        dialogue_act="other",
    )
    plan = _build_retrieval_plan(analysis, include_web=True)

    assert plan.use_local_docs is False
    assert plan.use_academic_search is False
    assert plan.needs_clarification is False
    assert "其他类型走直接回答" in plan.reason


def test_clarify_dialogue_act_turns_off_retrieval():
    from app.services.intent_service import QueryAnalysis, _build_retrieval_plan

    analysis = QueryAnalysis(
        resolved_query="帮我处理一下",
        question_type="unclear",
        needs_local_docs=True,
        needs_wiki=True,
        needs_academic_search=True,
        needs_general_web=False,
        needs_full_document=False,
        needs_citations=False,
        needs_clarification=False,
        answer_depth="brief",
        confidence=0.8,
        clarification_question="你想处理什么？",
        reasons=("缺少对象",),
        dialogue_act="clarify",
    )
    plan = _build_retrieval_plan(analysis, include_web=True)

    assert plan.needs_clarification is True
    assert plan.use_local_docs is False
    assert plan.use_academic_search is False


def test_parse_dialogue_act_from_llm_json():
    from app.services.intent_service import _parse_query_analysis

    analysis = _parse_query_analysis(
        {"dialogue_act": "system_meta", "question_type": "capability"}, "你能做什么"
    )
    assert analysis.dialogue_act == "system_meta"

    analysis = _parse_query_analysis(
        {"dialogue_act": "not-a-real-act", "question_type": "concept"}, "什么是YOLO"
    )
    assert analysis.dialogue_act == "domain"


@pytest.mark.asyncio
async def test_rule_recommendation_resolves_topic_without_cue_words():
    """无指代词的省略式追问（"很难推荐文章"）也结合历史解析。"""
    from unittest.mock import AsyncMock, patch

    import app.services.intent_service as im

    async def _fake_atomic(query, **kwargs):
        return im.QueryAnalysis(
            resolved_query="SA-FPN 相关论文推荐",
            question_type="recommendation",
            needs_local_docs=False, needs_wiki=False,
            needs_academic_search=True, needs_general_web=False,
            needs_full_document=False, needs_citations=True,
            needs_clarification=False, answer_depth="normal",
            confidence=0.9, clarification_question=None, reasons=("解析",),
        )

    history = [{"role": "user", "content": "介绍一下 SA-FPN 这篇论文"}]
    with patch.object(im.settings, "llm_api_key", "k"), patch(
        "app.services.intent_service._llm_analyze_query",
        new=AsyncMock(side_effect=_fake_atomic),
    ), patch("app.services.cache_service.get_search_cache", return_value=MagicMock()):
        analysis, plan = await im.analyze_query(
            "很难推荐文章",
            include_web=True,
            research_direction="object_detection",
            previous_messages=history,
        )

    assert plan.question_type == "recommendation"
    assert plan.retrieval_query == "SA-FPN 相关论文推荐"
    assert any("结合对话历史解析主题" in r for r in analysis.reasons)


@pytest.mark.asyncio
async def test_rule_literature_self_contained_history_returns_original():
    """有历史但问题自包含：LLM 判定无需改写，保持原查询。"""
    from unittest.mock import AsyncMock, patch

    import app.services.intent_service as im

    async def _fake_atomic(query, **kwargs):
        return im.QueryAnalysis(
            resolved_query=query,  # 自包含：LLM 原样返回
            question_type="document_qa",
            needs_local_docs=True, needs_wiki=True,
            needs_academic_search=True, needs_general_web=False,
            needs_full_document=False, needs_citations=True,
            needs_clarification=False, answer_depth="normal",
            confidence=0.9, clarification_question=None, reasons=("自包含",),
        )

    history = [{"role": "user", "content": "介绍一下 SA-FPN 这篇论文"}]
    with patch.object(im.settings, "llm_api_key", "k"), patch(
        "app.services.intent_service._llm_analyze_query",
        new=AsyncMock(side_effect=_fake_atomic),
    ), patch("app.services.cache_service.get_search_cache", return_value=MagicMock()):
        analysis, plan = await im.analyze_query(
            "金属表面缺陷检测相关论文",
            include_web=True,
            research_direction="object_detection",
            previous_messages=history,
        )

    assert plan.retrieval_query == "金属表面缺陷检测相关论文"
    assert not any("结合对话历史" in r for r in analysis.reasons)


@pytest.mark.asyncio
async def test_rule_recommendation_resolves_topic_from_history():
    """规则命中推荐但问题含指代时，LLM 结合历史解析主题（路径决策不变）。"""
    from unittest.mock import AsyncMock, MagicMock, patch

    import app.services.intent_service as im

    async def _fake_atomic(query, **kwargs):
        return im.QueryAnalysis(
            resolved_query="针对 SA-FPN 论文推荐相关论文",
            question_type="recommendation",
            needs_local_docs=False, needs_wiki=False,
            needs_academic_search=True, needs_general_web=False,
            needs_full_document=False, needs_citations=True,
            needs_clarification=False, answer_depth="normal",
            confidence=0.9, clarification_question=None, reasons=("解析",),
        )

    history = [
        {"role": "user", "content": "介绍一下 SA-FPN 这篇论文"},
        {"role": "assistant", "content": "SA-FPN 是……"},
    ]
    with patch.object(im.settings, "llm_api_key", "k"), patch(
        "app.services.intent_service._llm_analyze_query",
        new=AsyncMock(side_effect=_fake_atomic),
    ), patch("app.services.cache_service.get_search_cache", return_value=MagicMock()):
        analysis, plan = await im.analyze_query(
            "还是这句话，很难推荐文章",
            include_web=True,
            research_direction="object_detection",
            previous_messages=history,
        )

    assert plan.question_type == "recommendation"  # 路径决策仍由规则层定
    assert plan.retrieval_query == "针对 SA-FPN 论文推荐相关论文"
    assert "SA-FPN" in plan.retrieval_query
    assert any("结合对话历史解析主题" in r for r in analysis.reasons)


@pytest.mark.asyncio
async def test_rule_recommendation_without_history_keeps_raw_query():
    """无历史时不触发 LLM 解析，保持原查询。"""
    from unittest.mock import AsyncMock, patch

    import app.services.intent_service as im

    llm_spy = AsyncMock()
    with patch.object(im.settings, "llm_api_key", "k"), patch(
        "app.services.intent_service._llm_analyze_query", new=llm_spy
    ):
        analysis, plan = await im.analyze_query(
            "还是这句话，很难推荐文章",
            include_web=True,
            research_direction="object_detection",
            previous_messages=[],
        )

    llm_spy.assert_not_called()
    assert plan.question_type == "recommendation"
    assert plan.retrieval_query == "还是这句话，很难推荐文章"


@pytest.mark.asyncio
async def test_rule_recommendation_llm_failure_falls_back_to_raw():
    """原子解析失败时安全回退原查询，不影响推荐路径。"""
    from unittest.mock import AsyncMock, patch

    import app.services.intent_service as im

    with patch.object(im.settings, "llm_api_key", "k"), patch(
        "app.services.intent_service._llm_analyze_query",
        new=AsyncMock(side_effect=RuntimeError("llm down")),
    ):
        analysis, plan = await im.analyze_query(
            "还是这句话，很难推荐文章",
            include_web=True,
            research_direction="object_detection",
            previous_messages=[{"role": "user", "content": "介绍一下 SA-FPN"}],
        )

    assert plan.question_type == "recommendation"
    assert plan.retrieval_query == "还是这句话，很难推荐文章"


# ---------------------------------------------------------------------------
# 引号点名对象 → 不澄清（规则兜底，实测"围绕「OrthoC3」讲讲它的作用"被误判 clarify）
# ---------------------------------------------------------------------------


def _analysis(**overrides):
    """构造 QueryAnalysis，默认全关，便于按用例覆写。"""
    from app.services.intent_service import QueryAnalysis

    data = {
        "resolved_query": "讲讲它的作用",
        "question_type": "concept",
        "needs_local_docs": False,
        "needs_wiki": False,
        "needs_academic_search": False,
        "needs_general_web": False,
        "needs_full_document": False,
        "needs_citations": False,
        "needs_clarification": False,
        "answer_depth": "normal",
        "confidence": 0.6,
        "clarification_question": None,
        "reasons": ("测试",),
        "dialogue_act": "domain",
    }
    data.update(overrides)
    return QueryAnalysis(**data)


class TestQuotedEntityNoClarify:
    def test_clarify_with_quoted_entity_is_overridden(self):
        """LLM 判 clarify，但问题用「」点名了实体 → 直接检索，不澄清。"""
        from app.services.intent_service import _build_retrieval_plan

        analysis = _analysis(
            resolved_query="围绕「OrthoC3」，结合我文献库里的内容讲讲它的作用和相关证据",
            question_type="document_qa",
            needs_local_docs=True,
            needs_wiki=True,
            needs_clarification=True,
            clarification_question="请说明具体文献",
            dialogue_act="clarify",
        )
        plan = _build_retrieval_plan(analysis, include_web=True)
        assert plan.needs_clarification is False
        assert plan.use_local_docs is True
        assert plan.use_wiki is True

    def test_clarify_with_quoted_entity_and_no_channels_falls_back_to_local(self):
        """LLM 把通道全关还判 clarify → 规则兜底至少开本地+wiki，且 unclear 修成 concept。"""
        from app.services.intent_service import _build_retrieval_plan

        analysis = _analysis(
            resolved_query='介绍"OrthoC3"的作用',
            question_type="unclear",
            needs_clarification=True,
            dialogue_act="clarify",
            confidence=0.4,
        )
        plan = _build_retrieval_plan(analysis, include_web=True)
        assert plan.needs_clarification is False
        assert plan.use_local_docs is True
        assert plan.use_wiki is True
        assert plan.question_type == "concept"

    def test_real_ambiguous_question_without_quotes_still_clarifies(self):
        """没有引号点名的真模糊问题仍走澄清——规则不能放太宽。"""
        from app.services.intent_service import _build_retrieval_plan

        analysis = _analysis(
            resolved_query="讲讲它的作用",
            needs_clarification=True,
            dialogue_act="clarify",
        )
        plan = _build_retrieval_plan(analysis, include_web=True)
        assert plan.needs_clarification is True

    def test_quotes_in_other_acts_do_not_force_retrieval(self):
        """system_meta 等行为不因引号误开检索（引号兜底只作用于 clarify）。"""
        from app.services.intent_service import _build_retrieval_plan

        analysis = _analysis(
            resolved_query='你能分析「某论文」吗',
            question_type="capability",
            dialogue_act="system_meta",
        )
        plan = _build_retrieval_plan(analysis, include_web=True)
        assert plan.needs_clarification is False
        assert plan.use_local_docs is False
        assert plan.use_academic_search is False


def test_quoted_entity_full_document_degrades_to_local_retrieval():
    """点名实体但没绑文献：全文阅读降级为库内检索，而不是反问"哪篇文献"。"""
    from app.services.intent_service import _build_retrieval_plan

    analysis = _analysis(
        resolved_query="围绕「OrthoC3」，结合我文献库里的内容讲讲它的作用和相关证据",
        question_type="document_qa",
        needs_local_docs=True,
        needs_wiki=False,
        needs_full_document=True,
        needs_clarification=False,
        dialogue_act="domain",
        confidence=0.8,
    )
    plan = _build_retrieval_plan(analysis, include_web=True, document_ids=None)
    assert plan.needs_clarification is False
    assert plan.use_full_document is False
    assert plan.use_local_docs is True
    assert any("降级为库内检索" in r for r in plan.reason.split("；"))


def test_full_document_without_quotes_still_asks_which_paper():
    """没点名实体的精读请求（"帮我精读这篇"）仍应反问绑定哪篇。"""
    from app.services.intent_service import _build_retrieval_plan

    analysis = _analysis(
        resolved_query="帮我精读这篇论文",
        question_type="document_qa",
        needs_full_document=True,
        dialogue_act="domain",
        confidence=0.7,
    )
    plan = _build_retrieval_plan(analysis, include_web=True, document_ids=None)
    assert plan.needs_clarification is True


def test_quoted_entity_checked_against_original_query_too():
    """LLM 改写会丢引号：原问题里的「」也要参与点名判定。"""
    from app.services.intent_service import _build_retrieval_plan

    analysis = _analysis(
        # resolved_query 已被 LLM 改写得没有引号
        resolved_query="OrthoC3 的作用是什么？文献库中哪些数据支持？",
        question_type="document_qa",
        needs_local_docs=True,
        needs_full_document=True,
        dialogue_act="domain",
        confidence=0.8,
    )
    plan = _build_retrieval_plan(
        analysis,
        include_web=True,
        document_ids=None,
        query_text="围绕「OrthoC3」，结合我文献库里的内容讲讲它的作用和相关证据",
    )
    assert plan.needs_clarification is False
    assert plan.use_full_document is False
    assert plan.use_local_docs is True


@pytest.mark.asyncio
async def test_classification_turns_off_thinking_and_retries_without_it():
    """1B2：分类请求最低思考档位；网关不支持（400）时去掉参数重试。"""
    calls: list[dict] = []

    class _Resp:
        def __init__(self, status: int, content: str = "") -> None:
            self.status_code = status
            self._content = content

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self) -> dict:
            return {"choices": [{"message": {"content": self._content}}]}

    class _Client:
        async def post(self, *args, **kwargs):
            calls.append(kwargs.get("json") or {})
            if len(calls) == 1:
                return _Resp(400)
            return _Resp(
                200,
                '{"category":"knowledge","mode":"default","need_web":false,'
                '"confidence":0.9}',
            )

    with (
        patch("app.services.intent_service.settings.llm_api_key", "test-key"),
        patch(
            "app.services.intent_service.get_async_client",
            return_value=_Client(),
        ),
        patch(
            "app.services.cache_service.get_search_cache",
            return_value=type(
                "Cache",
                (),
                {"get_json": AsyncMock(return_value=None), "set_json": AsyncMock()},
            )(),
        ),
    ):
        decision = await classify_intent("某个冷门的灰区技术问题", include_web=True)

    assert calls[0]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in calls[1]
    assert decision.category == "knowledge"


def test_atomic_analysis_parses_route_and_signals():
    """2D：意图模型输出的执行路由与依据要透传；非法值回落到 rag。"""
    from app.services.intent_service import _parse_query_analysis

    analysis = _parse_query_analysis(
        {
            "resolved_query": "对比三种方法",
            "question_type": "comparison",
            "route": "suggest_agent",
            "route_signals": ["需要多轮精读与对比", "可能需要生成表格"],
            "confidence": 0.9,
        },
        "对比三种方法",
    )
    assert analysis.route == "suggest_agent"
    assert len(analysis.route_signals) == 2

    bad = _parse_query_analysis(
        {
            "resolved_query": "x",
            "question_type": "concept",
            "route": "does-not-exist",
            "confidence": 0.5,
        },
        "x",
    )
    assert bad.route == "rag"
    assert bad.route_signals == ()


def test_rule_analysis_falls_back_to_quick_tools_route():
    """无 LLM 时规则层也要识别轻工具路由（正则兜底，2D）。"""
    from app.services.intent_service import IntentDecision, _analysis_from_rule_decision

    decision = IntentDecision("literature", "default", True, True, False, "文献检索意图")
    analysis = _analysis_from_rule_decision(decision, "帮我导出这篇的 BibTeX")
    assert analysis.route == "quick_tools"

    plain = _analysis_from_rule_decision(
        decision, "PCB 缺陷检测有哪些轻量化方法"
    )
    assert plain.route == "rag"


def test_retrieval_plan_carries_route():
    from app.services.intent_service import _build_retrieval_plan

    analysis = _analysis(route="full_document", route_signals=("挂载文献",))
    plan = _build_retrieval_plan(
        analysis, include_web=True, document_ids=None, query_text="这篇的方法是什么"
    )

    assert plan.route == "full_document"
    assert plan.route_signals == ("挂载文献",)
