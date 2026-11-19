"""意图识别服务（统一三类分流）。

三种意图：
  casual     — 寒暄/闲聊/系统功能询问，不检索任何资料
  knowledge  — 普通知识问答，默认直接用模型自身知识回答；仅有时效/版本/事实核验
               信号时才联网搜索，不需要给出论文引用
  literature — 文献类，需要检索学术论文，给出引用

literature 子模式（answer_mode）：
  default         — 普通学术问答 + 引用
  deep_reading    — 精读某篇具体文章（通常含"这篇"信号词）
  survey          — 生成综述/梳理某方向研究现状
  writing         — 写作辅助（摘要/润色/翻译等）
  recommendation  — 推荐顶刊顶会论文列表

分流策略（三层）：
  Layer 1（~0ms）：高精度规则，只覆盖确定性场景
  Layer 2（cached）：LLM 返回 {category, mode, need_web} JSON
                    Redis 缓存 TTL=1h，超时/失败回退 knowledge
"""

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from typing import Any

from app.config import get_settings
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)
settings = get_settings()

# 意图/分类只需要极短的结构化 JSON：显式用最低思考档位（2026-11-19）。
# 实测 MiniMax M3.1 Flash 不接受 "none"（400：requires adaptive thinking），
# "low" 是各网关公共的最低可用值；不支持该参数的网关（400/404/422）自动去掉
# 参数重试一次，保证老网关不受影响。
_CLASSIFY_REASONING_EFFORT = "low"
_CLASSIFY_RETRY_STATUS = frozenset({400, 404, 422})


async def _post_classification(
    payload: dict[str, Any], *, timeout: float
):
    """提交一次分类请求；reasoning_effort 不被支持时自动降级重试。"""
    client = get_async_client()
    response = await client.post(
        f"{settings.llm_base_url}/chat/completions",
        headers={"Authorization": f"Bearer {settings.llm_api_key}"},
        json=payload,
        timeout=timeout,
    )
    if (
        getattr(response, "status_code", None) in _CLASSIFY_RETRY_STATUS
        and "reasoning_effort" in payload
    ):
        retry = dict(payload)
        retry.pop("reasoning_effort", None)
        response = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json=retry,
            timeout=timeout,
        )
    response.raise_for_status()
    return response


# ---------------------------------------------------------------------------
# 寒暄/闲聊黑名单（高精度，只匹配非常明确的闲聊表达）
# ---------------------------------------------------------------------------
_NON_KNOWLEDGE_PATTERNS = [
    r"^(你好|您好|嗨|哈喽|hello|hi|hey)\W*$",
    r"^(早上好|下午好|晚上好|good morning|good afternoon|good evening)\W*$",
    r"^(谢谢|多谢|感谢|thx|thanks|thank you|谢了|谢谢你|感谢你)\W*$",
    r"^(再见|拜拜|bye|goodbye|see you|回见|下次见)\W*$",
    r"^(不好意思|抱歉|对不起|打扰了|sorry|不打扰了)\W*$",
    r"^(好的|好|ok|okay|嗯|哦|行|可以|明白|明白了|知道了|是的|没错|对对)\W*$",
    r"^(不是|不对|不行|不用了|没有|没)\W*$",
    r"(你是谁|你是什么|介绍一下你自己|介绍一下自己)",
    r"^(在吗|在不在|忙吗|吃了吗|最近怎么样|你好厉害|哈哈|哈哈哈|haha|lol|好棒|真棒|厉害了)\W*$",
    r"^(没事|没关系|随便|都行|无所谓|算了|好吧)\W*$",
    r"^[！!。？?~～…\s]*$",
    r"^(继续|好的继续|知道了谢谢|收到|明白了谢谢)\W*$",
]
_NON_KNOWLEDGE_REGEX = re.compile("|".join(_NON_KNOWLEDGE_PATTERNS), re.IGNORECASE)

# 系统能力/用法询问：问助手能做什么、平台有哪些功能。
# 这类问题不需要检索，尤其不能被判成"推荐论文"去调用外部学术源。
_CAPABILITY_PATTERNS = [
    re.compile(
        r"(你|您)(究竟|到底|都)?(能|可以|会)"
        r"(帮我|帮我们|为我们|给我)?"
        r"(做|干|提供)?(什么|哪些|啥|嘛)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(你|您|这个?系统|该?平台|本系统|本平台).{0,12}"
        r"(有什么|有哪些|具备哪些)(功能|能力|用途|帮助)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(系统|平台|网站).{0,12}(能|可以)(做|干)(什么|哪些|啥|嘛)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(这个|本)?(系统|平台|网站).{0,10}(怎么|如何)(使用|用|操作)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(怎么|如何)(使用|操作)(这个|本)?(系统|平台|网站)",
        re.IGNORECASE,
    ),
]


def is_capability_request(query: str) -> bool:
    """判断用户是否在询问助手/系统的能力与用法。"""
    stripped = query.strip()
    if not stripped:
        return False
    return any(p.search(stripped) for p in _CAPABILITY_PATTERNS)


# ---------------------------------------------------------------------------
# 精读意图：含"这篇"的高精度信号组合
# ---------------------------------------------------------------------------
_DEEP_READING_KEYWORDS = [
    "精读", "仔细读", "深入分析", "详细分析",
    "分析这篇", "解读这篇",
    "创新点", "这篇的创新", "这篇论文的创新",
    "主要贡献", "核心贡献",
    "这篇讲了什么", "这篇说了什么", "这篇研究了什么",
    "总结这篇", "总结一下这篇",
    "这篇的方法", "这篇用了什么方法",
    "这篇的实验", "这篇的结果",
    "这篇的局限", "这篇有什么不足",
]


def is_deep_reading_request(query: str) -> bool:
    """判断用户是否在请求对特定文献进行深度精读分析。"""
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    return any(kw.lower() in query_lower for kw in _DEEP_READING_KEYWORDS)


# ---------------------------------------------------------------------------
# 文献检索意图：明确要"找/搜/查"论文
# ---------------------------------------------------------------------------
_RETRIEVAL_INTENT_KEYWORDS = [
    "找论文", "找文献", "找文章", "找相关论文", "找几篇", "帮我找",
    "搜论文", "搜文献", "搜文章", "搜索论文", "搜索文献", "搜一下",
    "查论文", "查文献", "查资料", "查找文献", "查一下文献",
    "相关论文", "相关文献", "相关研究", "相关工作", "参考文献",
    "文献检索", "检索文献", "检索论文",
    "find papers", "find literature", "search papers", "search for papers",
    "related work", "related papers", "any papers", "relevant papers",
    "literature on", "papers on", "papers about",
]

_RETRIEVAL_INTENT_PATTERNS = [
    re.compile(
        r"(找|搜|查|看看有没有|有没有|有哪些|给我找|帮我找|帮我搜|帮我查)"
        r".{0,20}"
        r"(论文|文献|文章|paper|papers|publication)",
        re.IGNORECASE,
    ),
    re.compile(
        r"有没有.{0,20}(相关的?|对应的?|类似的?)?(论文|文献|文章)",
        re.IGNORECASE,
    ),
]


def _has_retrieval_intent(query_lower: str) -> bool:
    """明确的文献检索意图（找/搜/查文献）。"""
    if any(kw in query_lower for kw in _RETRIEVAL_INTENT_KEYWORDS):
        return True
    return any(p.search(query_lower) for p in _RETRIEVAL_INTENT_PATTERNS)


# ---------------------------------------------------------------------------
# 推荐意图
# ---------------------------------------------------------------------------
_RECOMMENDATION_KEYWORDS = [
    "推荐", "顶刊", "顶会", "顶刊顶会", "推荐论文",
    "相关论文", "最新论文", "热门论文",
    "给我推荐", "推荐几篇", "推荐一些",
    "paper recommendation", "recommend papers",
    "top conferences", "top journals", "top venues",
]


def is_recommendation_request(query: str) -> bool:
    """判断用户是否在请求论文推荐。"""
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    return any(kw.lower() in query_lower for kw in _RECOMMENDATION_KEYWORDS)


# ---------------------------------------------------------------------------
# 综述意图：明确要生成综述/梳理方向
# ---------------------------------------------------------------------------
_SURVEY_KEYWORDS = [
    "帮我写综述", "写一篇综述", "生成综述", "写综述",
    "给我一篇综述", "做一个综述", "整理综述",
    "帮我梳理", "梳理一下", "整理一下这个方向", "整理文献",
    "总结一下这个方向", "总结这个方向", "总结当前进展",
    "综合分析一下",
    "研究现状", "研究进展", "发展现状", "当前进展", "领域进展",
    "主流方法有哪些", "有哪些主流方法", "主流算法",
    "write a survey", "literature survey", "literature review",
    "summarize the field", "state of the art overview",
]


def is_survey_request(query: str) -> bool:
    """判断用户是否在请求生成文献综述。"""
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    # 含推荐排除词时走推荐路径
    if any(kw in query_lower for kw in ("推荐", "找几篇", "推荐几篇", "recommend")):
        return False
    # "写一篇〈主题〉综述" 这类主题词夹在动词与综述之间的常见句式
    if re.search(r"(帮我写|写|生成|整理|做).{0,12}综述", query_lower):
        return True
    return any(kw.lower() in query_lower for kw in _SURVEY_KEYWORDS)


# ---------------------------------------------------------------------------
# 写作辅助意图：明确的写作动作词
# ---------------------------------------------------------------------------
_WRITING_KEYWORDS = [
    "帮我写摘要", "帮我生成摘要", "写个摘要", "写一下摘要",
    "帮我写引言", "帮我写introduction", "写个引言",
    "帮我写相关工作", "帮我写related work",
    "帮我写实验", "帮我写实验分析",
    "帮我写结论", "帮我写总结",
    "帮我写论文", "帮我撰写", "帮我起草",
    "帮我写一段", "帮我写一下",
    "润色", "语言润色", "英文润色",
    "修改一下", "帮我改", "帮我修改",
    "polish", "proofread",
    "改写", "重写", "优化表述",
    "翻译成英文", "translate to english", "英文翻译",
    "cover letter", "投稿信", "回复审稿", "rebuttal",
]


def is_writing_request(query: str) -> bool:
    """判断用户是否在请求学术写作辅助。"""
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    return any(kw.lower() in query_lower for kw in _WRITING_KEYWORDS)


# ---------------------------------------------------------------------------
# 时间偏好：最新 / 经典
# ---------------------------------------------------------------------------
_RECENT_KEYWORDS = [
    "最新", "最近", "近年", "近期", "前沿", "进展",
    "新论文", "最新论文", "最新研究", "最新进展",
    "热点", "趋势",
    "latest", "recent", "newest",
    "state of the art", "state-of-the-art", "sota",
    "recent papers", "latest papers", "recent advances",
]


def is_recent_request(query: str) -> bool:
    """判断用户是否明确要求最新/近期的论文。"""
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    return any(kw.lower() in query_lower for kw in _RECENT_KEYWORDS)


_CLASSIC_KEYWORDS = [
    "经典", "传统", "早期", "综述", "回顾",
    "survey", "classic", "classical", "overview", "review", "traditional",
    "里程碑", "发展历程", "历史",
    "之前", "以前", "更早", "较早", "前几年", "往年", "过去",
    "older", "earlier", "foundational", "seminal",
    "基础性", "奠基性",
]


def is_classic_request(query: str) -> bool:
    """判断用户是否明确要求经典/综述/回顾性论文。"""
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    return any(kw.lower() in query_lower for kw in _CLASSIC_KEYWORDS)


# ---------------------------------------------------------------------------
# 常规知识问答的联网触发信号
# ---------------------------------------------------------------------------
_WEB_RETRIEVAL_KEYWORDS = [
    # 时效/版本
    "最新", "最近", "新发布", "新版", "新版本", "刚发布", "新出的",
    "版本", "价格", "多少钱", "官网", "教程", "用法", "配置",
    "趋势", "前沿", "进展", "现状", "热点", "sota",
    "state of the art", "state-of-the-art",
    "latest", "recent", "newest", "current",
    # 事实核验
    "是真的吗", "对不对", "是否正确", "靠谱吗", "有依据吗",
    "来源", "出处", "数据来源", "citation", "reference",
]

_YEAR_PATTERN = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def _needs_web_retrieval(query: str) -> bool:
    """判断常规知识问答是否需要联网检索（时效/版本/事实核验信号）。"""
    lower = query.strip().lower()
    if not lower:
        return False
    # 综述/文献倾向的问题交给 LLM 意图分类，不当作普通知识问答触发联网
    if any(term in lower for term in ("综述", "survey", "review")):
        return False
    if any(kw in lower for kw in _WEB_RETRIEVAL_KEYWORDS):
        return True
    return bool(_YEAR_PATTERN.search(lower))


# ---------------------------------------------------------------------------
# 统一意图决策（新架构）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class QueryAnalysis:
    """对用户问题的原子化分析结果。

    各检索能力独立判断；该对象只是分析建议，最终执行由 RetrievalPlan 决定。
    """

    resolved_query: str
    question_type: str
    needs_local_docs: bool
    needs_wiki: bool
    needs_academic_search: bool
    needs_general_web: bool
    needs_full_document: bool
    needs_citations: bool
    needs_clarification: bool
    answer_depth: str
    confidence: float
    clarification_question: str | None
    reasons: tuple[str, ...]
    # 对话行为：domain=正常领域问题；system_meta=问系统能力/身份；
    # greeting=寒暄；clarify=信息不足需澄清；other=无法归类的其他请求。
    dialogue_act: str = "domain"
    # 执行路由（2D）：rag=普通检索问答；quick_tools=只读小动作/读链接/看图；
    # suggest_agent=需要多步工具或产物；full_document=按全文回答附挂文献。
    route: str = "rag"
    route_signals: tuple[str, ...] = ()


@dataclass(frozen=True)
class RetrievalPlan:
    """经过策略层校验后的最终检索/回答计划。"""

    retrieval_query: str
    use_local_docs: bool
    use_wiki: bool
    use_academic_search: bool
    use_general_web: bool
    use_full_document: bool
    show_citations: bool
    needs_clarification: bool
    question_type: str
    answer_depth: str
    confidence: float
    reason: str
    dialogue_act: str = "domain"
    # 本次判定走的是规则层还是 LLM：可观测层据此统计"意图分类到底花了多少时间"
    analysis_route: str = "llm"
    # 执行路由（2D）：与 QueryAnalysis.route 同义，供聊天编排决定走哪条链路
    route: str = "rag"
    route_signals: tuple[str, ...] = ()


@dataclass(frozen=True)
class IntentDecision:
    """AI 问答统一意图分类结果。

    category:
        casual     — 寒暄/闲聊，不检索
        knowledge  — 普通知识问答，默认不联网；仅命中时效/版本/事实核验信号时
                     才启用通用网页检索，无论文引用
        literature — 文献类，检索学术论文，给出引用

    answer_mode（仅 literature 有意义，knowledge/casual 均为 default）:
        default        — 普通学术问答
        deep_reading   — 精读分析某篇
        survey         — 生成综述
        writing        — 写作辅助
        recommendation — 推荐论文列表
    """
    category: str
    answer_mode: str
    use_local_docs: bool
    use_academic_search: bool
    use_general_web: bool
    reason: str


def _fast_classify(query: str, include_web: bool) -> "IntentDecision | None":
    """Layer 1：规则快速分类，只覆盖高精度确定性场景。

    返回 None 表示灰色地带，交给 Layer 2 LLM 处理。
    """
    stripped = query.strip()
    lower = stripped.lower()

    if not lower:
        return IntentDecision("casual", "default", False, False, False, "空查询")

    # 系统能力/用法询问：不检索，直接介绍功能（必须在推荐/检索判断之前）
    if is_capability_request(stripped):
        return IntentDecision("casual", "capability", False, False, False, "系统能力询问")

    # 寒暄/闲聊
    if _NON_KNOWLEDGE_REGEX.search(lower):
        return IntentDecision("casual", "default", False, False, False, "寒暄/闲聊")

    # 精读：含明确的"这篇"分析信号
    if is_deep_reading_request(stripped):
        return IntentDecision("literature", "deep_reading", True, False, False, "精读意图")

    # 推荐：含推荐/顶刊/顶会
    if is_recommendation_request(stripped):
        return IntentDecision("literature", "recommendation", False, True, False, "论文推荐意图")

    # 明确检索：找/搜/查论文
    if _has_retrieval_intent(lower):
        return IntentDecision("literature", "default", True, True, False, "文献检索意图")

    # 明确综述：帮我写综述/梳理方向
    if is_survey_request(stripped):
        return IntentDecision("literature", "survey", True, True, False, "综述生成意图")

    # 明确写作：帮我写摘要/润色
    if is_writing_request(stripped):
        return IntentDecision("literature", "writing", True, True, False, "写作辅助意图")

    # 常规知识问答：命中明确时效/版本/事实核验信号时才走通用网页检索
    if _needs_web_retrieval(stripped):
        return IntentDecision(
            "knowledge",
            "default",
            False,
            False,
            include_web,
            "时效/版本/事实核验信号，需要联网",
        )

    # 灰色地带 → LLM
    return None


def _analysis_from_rule_decision(
    decision: IntentDecision, query: str
) -> QueryAnalysis:
    """把现有高置信规则决策转换为原子化分析。"""
    mode_to_type = {
        "deep_reading": "document_qa",
        "survey": "survey",
        "writing": "writing",
        "recommendation": "recommendation",
    }
    if decision.category == "casual":
        question_type = "capability" if decision.answer_mode == "capability" else "unclear"
        depth = "normal" if question_type == "capability" else "brief"
        if decision.answer_mode == "capability":
            dialogue_act = "system_meta"
        elif decision.reason in {"寒暄/闲聊", "空查询"}:
            dialogue_act = "greeting"
        else:
            dialogue_act = "other"
    elif decision.category == "knowledge":
        question_type = "real_time" if decision.use_general_web else "concept"
        depth = "normal"
        dialogue_act = "domain"
    else:
        question_type = mode_to_type.get(decision.answer_mode, "document_qa")
        depth = "detailed" if decision.answer_mode in {"deep_reading", "survey"} else "normal"
        dialogue_act = "domain"
    # 规则层也给出执行路由（无 LLM 时的兜底）：动作类小需求直接走轻工具
    from app.services.quick_intent import needs_quick_tools, query_has_url

    route = (
        "quick_tools"
        if decision.category != "casual"
        and (needs_quick_tools(query) or query_has_url(query))
        else "rag"
    )
    return QueryAnalysis(
        resolved_query=query.strip(),
        question_type=question_type,
        needs_local_docs=decision.use_local_docs,
        needs_wiki=decision.use_local_docs,
        needs_academic_search=decision.use_academic_search,
        needs_general_web=decision.use_general_web,
        needs_full_document=decision.answer_mode == "deep_reading",
        needs_citations=decision.use_academic_search,
        needs_clarification=False,
        answer_depth=depth,
        confidence=1.0,
        clarification_question=None,
        reasons=(decision.reason,),
        dialogue_act=dialogue_act,
        route=route,
        route_signals=("规则路由",),
    )


def retrieval_plan_to_intent_decision(plan: RetrievalPlan) -> IntentDecision:
    """将策略计划映射为旧 IntentDecision，供未迁移调用方兼容。"""
    mode = {
        "document_qa": "deep_reading" if plan.use_full_document else "default",
        "survey": "survey",
        "recommendation": "recommendation",
        "writing": "writing",
    }.get(plan.question_type, "default")
    if (
        plan.dialogue_act in {"system_meta", "greeting", "other"}
        or plan.question_type in {"unclear", "capability"}
    ) and not any((plan.use_local_docs, plan.use_academic_search, plan.use_general_web)):
        category = "casual"
    elif any((plan.use_local_docs, plan.use_academic_search, plan.use_full_document)):
        category = "literature"
    else:
        category = "knowledge"
    return IntentDecision(
        category,
        mode,
        plan.use_local_docs,
        plan.use_academic_search,
        plan.use_general_web,
        plan.reason,
    )


# 用户用「」/引号明确点名实体 → 即使句中出现代词也算指代明确（规则兜底，见 _build_retrieval_plan）
_QUOTED_ENTITY_RE = re.compile(r"[「\"“]([^」\"”]{1,60})[」\"”]")


def _build_retrieval_plan(
    analysis: QueryAnalysis,
    *,
    include_web: bool,
    document_ids: list[Any] | None = None,
    route: str = "llm",
    query_text: str | None = None,
) -> RetrievalPlan:
    """策略层校验原子分析，生成最终执行计划。"""
    local = analysis.needs_local_docs
    wiki = analysis.needs_wiki and local
    academic = analysis.needs_academic_search and include_web
    general = analysis.needs_general_web and include_web
    full_document = analysis.needs_full_document
    clarification = analysis.needs_clarification
    reasons = list(analysis.reasons)

    dialogue_act = analysis.dialogue_act
    if dialogue_act not in {"domain", "system_meta", "greeting", "clarify", "other"}:
        dialogue_act = "domain"

    # 规则兜底：问题里用「」/引号明确点名了对象（如「OrthoC3」），即使句中出现
    # "它/这个"也算指代明确。实测"围绕「X」讲讲它的作用"会被 LLM 判 clarify，
    # 出现该答不答——代词的指代对象就在当前问题里时不需要历史。
    # 用户用「」/引号明确点名了对象 → 即使句中出现代词也算指代明确。
    # 同时检查原问题与改写后的查询：LLM 改写会把引号丢掉（实测），只看
    # resolved_query 会漏。
    quoted_entity = bool(
        _QUOTED_ENTITY_RE.search(
            (analysis.resolved_query or "") + " " + (query_text or "")
        )
    )
    if dialogue_act == "clarify" and quoted_entity:
        dialogue_act = "domain"
        clarification = False
        if analysis.question_type == "unclear":
            analysis = dataclass_replace(analysis, question_type="concept")
        if not any((local, wiki, academic, general, full_document)):
            local = wiki = True
            reasons.append("引号点名对象启用本地知识兜底")
        reasons.append("问题已用引号点名对象，不澄清")

    # 规则层高置信精读（confidence=1.0）无挂载文献时仍保留全文意图，
    # 由生成层给出"未找到可分析论文"引导；只有 LLM 不确定的建议才转澄清。
    # 但引号点名的是"实体"而非单篇文献时（如"结合文献库讲讲「OrthoC3」的证据"），
    # 反问"哪篇文献"是答非所问——降级为库内检索取证。
    if full_document and not document_ids and analysis.confidence < 1.0:
        full_document = False
        if quoted_entity:
            clarification = False
            if not any((local, wiki)):
                local = wiki = True
            reasons.append("引号点名实体：全文阅读降级为库内检索")
        else:
            clarification = True
            reasons.append("需要全文但未绑定文献")

    if dialogue_act == "system_meta" or analysis.question_type == "capability":
        # 能力询问只介绍系统功能：任何检索建议都不执行（防止误走推荐/学术检索）
        local = wiki = academic = general = full_document = False
        clarification = False
        reasons.append("系统能力询问不检索")
    elif dialogue_act == "greeting":
        # 寒暄只做直接回应，不检索、不澄清
        local = wiki = academic = general = full_document = False
        clarification = False
        reasons.append("寒暄不检索")
    elif dialogue_act == "clarify":
        local = wiki = academic = general = full_document = False
        clarification = True
        reasons.append("信息不足，先澄清")
    elif dialogue_act == "other":
        # 无法归类的其他请求：不调用外部检索，但保留本地资料能力；
        # 没有本地资料时走直接回答，确保"其他"一定有出口。
        academic = general = full_document = False
        reasons.append(
            "其他类型仅使用本地资料" if (local or wiki) else "其他类型走直接回答"
        )
    elif analysis.question_type == "unclear" and any(
        (local, wiki, academic, general)
    ):
        local = wiki = academic = general = full_document = False
        clarification = True
        reasons.append("闲聊/不明确问题不应触发检索")
    if clarification:
        reasons.append("需要先澄清问题对象或范围")
    if not include_web:
        academic = general = False
        reasons.append("用户关闭联网")
    if (
        dialogue_act == "domain"
        and analysis.confidence < settings.intent_confidence_threshold
        and not any((local, wiki, academic, general, full_document))
        and analysis.question_type not in {"unclear", "real_time", "capability"}
    ):
        local = wiki = True
        reasons.append("低置信度技术问题启用本地知识兜底")

    return RetrievalPlan(
        retrieval_query=analysis.resolved_query,
        use_local_docs=local,
        use_wiki=wiki,
        use_academic_search=academic,
        use_general_web=general,
        use_full_document=full_document,
        show_citations=analysis.needs_citations or academic,
        needs_clarification=clarification,
        question_type=analysis.question_type,
        answer_depth=analysis.answer_depth,
        confidence=analysis.confidence,
        reason="；".join(reasons),
        analysis_route=route,
        dialogue_act=dialogue_act,
        route=analysis.route,
        route_signals=analysis.route_signals,
    )


_ATOMIC_QUERY_PROMPT = """你是科研问答路由分析器。不要做三分类，而要独立判断回答问题需要哪些能力。
只输出 JSON，不要解释：
{{
  "resolved_query": "结合历史后的完整问题，必须是可直接用于检索的问句（含具体主题词，如方法名/数据集名），不要描述用户心理或对话过程；无法解析时保留原问题",
  "dialogue_act": "domain|system_meta|greeting|clarify|other",
  "route": "rag|quick_tools|suggest_agent|full_document",
  "route_signals": ["简短理由"],
  "question_type": "concept|document_qa|experiment_detail|comparison|survey|recommendation|writing|real_time|capability|unclear",
  "needs_local_docs": true,
  "needs_wiki": true,
  "needs_academic_search": false,
  "needs_general_web": false,
  "needs_full_document": false,
  "needs_citations": false,
  "needs_clarification": false,
  "answer_depth": "brief|normal|detailed",
  "confidence": 0.0,
  "clarification_question": null,
  "reasons": ["简短理由"]
}}

规则：每个 needs 字段独立判断；最新版本/价格/官网用 general_web，找论文/综述/推荐用 academic_search；
先判断 dialogue_act：正常领域问题=domain；问助手/系统能做什么/身份/功能=system_meta；寒暄=greeting；
缺少对象、范围或指代不明=clarify；确实无法归类但仍需回应用户=other（不要硬套 recommendation）。
system_meta/greeting/other 的所有 needs 必须为 false；capability 的 needs 也全部为 false。
route 决定实际走哪条链路：quick_tools=只要一个小动作（导出引用/存笔记/读某篇全文/列文献/
读一个链接/看一张图），不需要多轮研究；suggest_agent=需要多步检索/精读/生成文件/前后对比，
建议用户切工作模式；full_document=针对挂载文献或明确点名的某篇，需按全文回答；rag=其余普通问答。
route 与 needs 不冲突：例如读链接可以 route=quick_tools 且 needs_general_web=true。
挂载文献时由后端强制全文；问题含“它/这篇/上面”等且【历史与当前问题都无法确定对象】时 dialogue_act=clarify；
但若当前问题本身已用「」或引号明确点名了实体/文献名（代词指的就是它），视为指代明确，dialogue_act=domain，不要 clarify。
用户研究方向：{direction_label}
用户联网开关：{include_web}
最近用户消息：{history}
当前问题：{query}"""


def _parse_query_analysis(data: dict[str, Any], query: str) -> QueryAnalysis:
    """解析并约束 LLM 原子分析，非法值回到安全默认值。"""
    allowed_types = {"concept", "document_qa", "experiment_detail", "comparison", "survey", "recommendation", "writing", "real_time", "capability", "unclear"}
    question_type = data.get("question_type", "unclear")
    if question_type not in allowed_types:
        question_type = "unclear"
    dialogue_act = str(data.get("dialogue_act") or "domain").strip()
    if dialogue_act not in {"domain", "system_meta", "greeting", "clarify", "other"}:
        dialogue_act = "domain"
    depth = data.get("answer_depth", "normal")
    if depth not in {"brief", "normal", "detailed"}:
        depth = "normal"
    try:
        confidence = max(0.0, min(float(data.get("confidence", 0.0)), 1.0))
    except (TypeError, ValueError):
        confidence = 0.0
    reasons = data.get("reasons", [])
    if not isinstance(reasons, list):
        reasons = []
    normalized_reasons = tuple(str(reason) for reason in reasons if str(reason).strip())
    route = str(data.get("route") or "rag").strip()
    if route not in {"rag", "quick_tools", "suggest_agent", "full_document"}:
        route = "rag"
    raw_signals = data.get("route_signals") or []
    route_signals = (
        tuple(str(s)[:80] for s in raw_signals[:4] if str(s).strip())
        if isinstance(raw_signals, list)
        else ()
    )
    return QueryAnalysis(
        resolved_query=str(data.get("resolved_query") or query).strip() or query.strip(),
        question_type=question_type,
        needs_local_docs=bool(data.get("needs_local_docs", False)),
        needs_wiki=bool(data.get("needs_wiki", False)),
        needs_academic_search=bool(data.get("needs_academic_search", False)),
        needs_general_web=bool(data.get("needs_general_web", False)),
        needs_full_document=bool(data.get("needs_full_document", False)),
        needs_citations=bool(data.get("needs_citations", False)),
        needs_clarification=bool(data.get("needs_clarification", False)),
        answer_depth=depth,
        confidence=confidence,
        clarification_question=str(data.get("clarification_question") or "").strip() or None,
        reasons=normalized_reasons or ("LLM 原子化分析",),
        dialogue_act=dialogue_act,
        route=route,
        route_signals=route_signals,
    )


async def _llm_analyze_query(
    query: str,
    *,
    include_web: bool,
    research_direction: str | None,
    previous_messages: list[dict[str, str]] | None,
) -> QueryAnalysis:
    """灰区的原子化 LLM 分析；失败交给调用方使用旧兼容回退。"""
    from app.constants import DIRECTION_LABELS
    from app.services.cache_service import get_search_cache

    direction = DIRECTION_LABELS.get(research_direction or "", "通用")
    history = " | ".join(
        str(msg.get("content", ""))[:500]
        for msg in (previous_messages or [])[-4:]
        if msg.get("content")
    ) or "（无历史）"
    cache_key = "query-analysis:v2:" + (research_direction or "default") + ":" + hashlib.sha256(
        f"{query.strip().lower()}|{history}".encode()
    ).hexdigest()[:16]
    cache = get_search_cache()
    cached = await cache.get_json(cache_key)
    if isinstance(cached, dict):
        return _parse_query_analysis(cached, query)
    if not settings.llm_api_key:
        raise RuntimeError("LLM 不可用")
    prompt = _ATOMIC_QUERY_PROMPT.format(
        direction_label=direction,
        include_web=include_web,
        history=history,
        query=query,
    )
    response = await _post_classification(
        {
            "model": settings.llm_model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "temperature": 0.0,
            "max_tokens": 1500,
            "reasoning_effort": _CLASSIFY_REASONING_EFFORT,
        },
        timeout=15.0,
    )
    content = response.json().get("choices", [{}])[0].get("message", {}).get("content", "")
    from app.services.rag_service import strip_think_tags

    data = json.loads(
        re.sub(r"^```(?:json)?\s*|\s*```$", "", strip_think_tags(content))
    )
    if not isinstance(data, dict):
        raise ValueError("原子分析结果不是对象")
    # 旧网关/旧缓存仍可能返回 category/mode JSON：交给兼容分类器处理。
    if "category" in data and "question_type" not in data:
        raise ValueError("收到旧版 category 分类结果")
    await cache.set_json(cache_key, data, ttl=3600)
    return _parse_query_analysis(data, query)


def _has_history(previous_messages: list[dict[str, str]] | None) -> bool:
    """对话中是否存在历史消息（上下文解析的触发条件，不做内容猜测）。"""
    return any(
        (msg.get("content") or "").strip() for msg in previous_messages or []
    )


async def analyze_query(
    query: str,
    *,
    include_web: bool = True,
    research_direction: str | None = None,
    document_ids: list[Any] | None = None,
    previous_messages: list[dict[str, str]] | None = None,
) -> tuple[QueryAnalysis, RetrievalPlan]:
    """原子化分析入口：规则优先，灰区暂复用旧 LLM 分类并经过策略层校验。

    第一阶段保留旧 LLM 分类实现，先把原子化策略接入兼容层；后续再替换
    LLM JSON schema，不改变现有调用方返回的 IntentDecision。
    """
    rule_decision = _fast_classify(query, include_web)
    if rule_decision is not None:
        analysis = _analysis_from_rule_decision(rule_decision, query)
        # 多轮对话的上下文是默认能力：只要存在对话历史，检索/知识类问题一律
        # 结合历史做主题解析——由 LLM 自行判断是延续上文还是新话题（自包含
        # 问题解析结果即原查询），不靠指代词猜测。路径决策仍由规则层定。
        if rule_decision.category in ("literature", "knowledge") and _has_history(
            previous_messages
        ):
            try:
                llm_resolved = await _llm_analyze_query(
                    query,
                    include_web=include_web,
                    research_direction=research_direction,
                    previous_messages=previous_messages,
                )
                resolved = (llm_resolved.resolved_query or "").strip()
                if resolved and resolved != query.strip():
                    analysis = dataclass_replace(
                        analysis,
                        resolved_query=resolved,
                        reasons=analysis.reasons + ("结合对话历史解析主题",),
                    )
            except Exception as exc:
                logger.warning(
                    "结合历史的主题解析失败，按原查询执行: %s", exc
                )
    else:
        try:
            analysis = await _llm_analyze_query(
                query,
                include_web=include_web,
                research_direction=research_direction,
                previous_messages=previous_messages,
            )
        except Exception as exc:
            logger.warning("原子化意图分析失败，兼容回退: %s", exc)
            legacy = await _llm_classify(query, include_web, research_direction)
            analysis = _analysis_from_rule_decision(legacy, query)
            analysis = dataclass_replace(
                analysis,
                confidence=settings.intent_confidence_threshold - 0.01
                if "低于阈值" in legacy.reason
                else 0.8,
                reasons=(legacy.reason,),
            )
    # 挂载文献只对领域问题强制全文分析；问系统能力/寒暄/待澄清时不应被改写成精读
    if document_ids and analysis.dialogue_act == "domain":
        analysis = dataclass_replace(
            analysis,
            question_type="document_qa",
            needs_local_docs=True,
            needs_wiki=True,
            needs_full_document=True,
            needs_academic_search=False,
            needs_general_web=False,
            needs_clarification=False,
            reasons=analysis.reasons + ("用户挂载文献，强制全文分析",),
        )
    return analysis, _build_retrieval_plan(
        analysis,
        include_web=include_web,
        document_ids=document_ids,
        route="rule" if rule_decision is not None else "llm",
        query_text=query,
    )


_LLM_INTENT_PROMPT = """你在帮助科研实验室的学生使用学术管理系统。
判断以下问题属于哪类，并返回 JSON：

类别：
- casual    ：寒暄/闲聊/问系统功能，完全不需要检索
- knowledge ：问概念/原理/方法，直接用自身知识回答，不需要检索；只有问到最新版本、
              年份、数字、价格、趋势等时效性事实时才需要联网搜索
- literature：要查/找/了解相关论文，需要给出论文引用

literature 子类型（mode）：
- default        ：普通学术问答带引用
- survey         ：生成综述或梳理某方向研究现状
- recommendation ：推荐论文列表

判断原则：
- "YOLO是什么" / "Transformer原理如何" → knowledge，need_web=false（概念，直接回答）
- "目标检测有哪些主流方法" → knowledge，need_web=false（除非明确说要找文献）
- "当前 FastAPI 最新版本是什么" → knowledge，need_web=true（时效事实）
- "2024 年目标检测有哪些新进展" → knowledge，need_web=true（年份+时效）
- "有没有相关文献" / "帮我找论文" → literature/default
- "推荐顶刊顶会论文" → literature/recommendation
- "梳理一下目标检测研究现状" → literature/survey
- "你好" / "谢谢" / "你是什么" → casual

confidence 是你对本次分类的把握（0.0~1.0）；拿不准时如实给低分，系统会用低置信度
降级策略（附带本地文献检索），不要强行给出确定分类。

只输出 JSON，禁止解释（casual/knowledge 的 mode 填 "default"，literature 的 need_web 填 false）：
{{"category": "casual|knowledge|literature", "mode": "default|survey|recommendation", "need_web": true|false, "confidence": 0.0-1.0}}

用户研究方向：{direction_label}
问题：{query}"""


async def _llm_classify(
    query: str, include_web: bool, research_direction: str | None = None
) -> IntentDecision:
    """Layer 2：LLM 分类灰色地带，Redis 缓存 TTL=1h。失败回退 knowledge。

    缓存 key 包含研究方向：同一问题在不同方向下可能应走不同路径（且分类
    prompt 本身带方向上下文），不能跨方向共享分类结果。
    """
    from app.constants import DIRECTION_LABELS

    direction_label = DIRECTION_LABELS.get(research_direction or "", "通用")
    cache_key = (
        "intent:v4:"
        + (research_direction or "default")
        + ":"
        + hashlib.sha256(query.strip().lower().encode()).hexdigest()[:16]
    )

    from app.services.cache_service import get_search_cache
    cache = get_search_cache()
    cached = await cache.get_json(cache_key)
    if cached is not None:
        try:
            cat = cached.get("category", "knowledge")
            mode = cached.get("mode", "default")
            need_web = bool(cached.get("need_web", False))
            confidence = float(cached.get("confidence", 1.0))
            return _decide_with_confidence(
                cat, mode, include_web, "LLM缓存命中", need_web, confidence
            )
        except Exception:
            pass

    if not settings.llm_api_key:
        return _knowledge_default("无LLM，默认knowledge")

    prompt = _LLM_INTENT_PROMPT.format(query=query, direction_label=direction_label)
    try:
        response = await _post_classification(
            {
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": 0.0,
                "max_tokens": 400,
                "reasoning_effort": _CLASSIFY_REASONING_EFFORT,
            },
            timeout=10.0,
        )
        content = (
            response.json()
            .get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        )
        from app.services.rag_service import strip_think_tags

        parsed = json.loads(strip_think_tags(content))
        cat = parsed.get("category", "knowledge")
        mode = parsed.get("mode", "default")
        need_web = bool(parsed.get("need_web", False))
        try:
            confidence = float(parsed.get("confidence", 1.0))
        except (TypeError, ValueError):
            confidence = 1.0
        if cat not in ("casual", "knowledge", "literature"):
            cat = "knowledge"
        if mode not in ("default", "survey", "recommendation", "deep_reading", "writing"):
            mode = "default"

        await cache.set_json(
            cache_key,
            {"category": cat, "mode": mode, "need_web": need_web, "confidence": confidence},
            ttl=3600,
        )
        logger.debug(
            "意图LLM分类 query=%r direction=%s → %s/%s need_web=%s conf=%.2f",
            query[:50],
            research_direction,
            cat,
            mode,
            need_web,
            confidence,
        )
        return _decide_with_confidence(
            cat, mode, include_web, "LLM分类", need_web, confidence
        )

    except Exception as exc:
        logger.warning("意图LLM分类失败，回退knowledge: %s", exc)
        return _knowledge_default(f"LLM失败回退: {exc}")


def _decide_with_confidence(
    cat: str,
    mode: str,
    include_web: bool,
    reason: str,
    need_web: bool,
    confidence: float,
) -> IntentDecision:
    """根据 category/mode/置信度构建决策。

    低置信度的 knowledge 分类说明问题介于"纯知识"与"查文献"之间：降级为
    附带本地文献检索的 literature/default，让回答至少有本地资料兜底，
    而不是静默变成无检索的自由回答。规则层（高精度）不走此降级。
    """
    if cat == "knowledge" and confidence < settings.intent_confidence_threshold:
        return IntentDecision(
            "literature",
            "default",
            use_local_docs=True,
            use_academic_search=False,
            use_general_web=False,
            reason=f"{reason}（置信度 {confidence:.2f} 低于阈值，附带本地文献检索）",
        )
    return _build_decision(cat, mode, include_web, reason, need_web)


def _knowledge_default(reason: str) -> IntentDecision:
    """knowledge 类别兜底：LLM 不可用或分类失败时直接按自身知识回答，不联网。"""
    return IntentDecision("knowledge", "default", False, False, False, reason)


def _build_decision(
    cat: str,
    mode: str,
    include_web: bool,
    reason: str,
    need_web: bool = False,
) -> IntentDecision:
    """根据 category + mode + need_web 构建完整 IntentDecision。"""
    if cat == "casual":
        return IntentDecision("casual", "default", False, False, False, reason)
    if cat == "literature":
        # 精读只需本地文档，其余均需学术搜索
        use_local = mode in ("default", "deep_reading", "survey", "writing")
        use_academic = mode in ("default", "survey", "writing", "recommendation")
        return IntentDecision("literature", mode, use_local, use_academic, False, reason)
    # knowledge
    return IntentDecision(
        "knowledge",
        "default",
        False,
        False,
        bool(include_web and need_web),
        reason,
    )


async def classify_intent(
    query: str,
    include_web: bool = True,
    research_direction: str | None = None,
    document_ids: list[Any] | None = None,
    previous_messages: list[dict[str, str]] | None = None,
) -> IntentDecision:
    """统一意图分类入口。

    返回包含 category、answer_mode 和检索标志的完整决策。
    chat.py 直接使用此函数，无需再调用 _select_answer_mode。

    Args:
        query: 用户输入
        include_web: 联网搜索开关（控制 knowledge 类是否使用普通网页检索）
        research_direction: 用户研究方向，用于分类上下文与缓存隔离
        document_ids: 已挂载文献，用于策略层强制全文规则
        previous_messages: 最近对话，用于原子化 LLM 解析上下文
    """
    analysis, plan = await analyze_query(
        query,
        include_web=include_web,
        research_direction=research_direction,
        document_ids=document_ids,
        previous_messages=previous_messages,
    )
    return retrieval_plan_to_intent_decision(plan)


# ---------------------------------------------------------------------------
# 向后兼容层（供现有 chat.py 和测试使用，逐步迁移）
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# 推荐意图 LLM 精细分类（时间偏好：最新/经典/均衡）
# ---------------------------------------------------------------------------

_RECOMMENDATION_INTENT_PROMPT = """判断用户以下请求中，对论文推荐的时间偏好和意图。

用户请求：{query}

选项：
- recommend_recent：推荐最新、近年、前沿、SOTA、热点、趋势的论文。
- recommend_classic：推荐经典、传统、综述、survey、里程碑、早期、不限时间的论文。
- recommend_balanced：未明确时间偏好，或同时提到新老论文。
- not_recommendation：不是论文推荐请求。

只输出以下 JSON，不要解释：
{{"intent": "recommend_recent|recommend_classic|recommend_balanced|not_recommendation", "confidence": 0.0-1.0}}
"""


async def classify_recommendation_intent(query: str) -> dict[str, Any]:
    """判断推荐意图的时间偏好（最新/经典/均衡）。"""
    if not settings.recommendation_llm_intent_detection_enabled or not settings.llm_api_key:
        return _rule_classify_recommendation_intent(query)

    prompt = _RECOMMENDATION_INTENT_PROMPT.format(query=query)
    try:
        response = await _post_classification(
            {
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": 0.0,
                "max_tokens": 400,
                "reasoning_effort": _CLASSIFY_REASONING_EFFORT,
            },
            timeout=settings.recommendation_llm_timeout_seconds,
        )
        content = (
            response.json()
            .get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        )
        from app.services.rag_service import strip_think_tags

        parsed = json.loads(strip_think_tags(content))
        intent = parsed.get("intent", "not_recommendation")
        confidence = float(parsed.get("confidence", 0.0))
        if intent in {"recommend_recent", "recommend_classic", "recommend_balanced", "not_recommendation"}:
            return {"intent": intent, "confidence": confidence}
    except Exception as exc:
        logger.warning("LLM推荐意图分类失败: %s", exc)

    return _rule_classify_recommendation_intent(query)


def _rule_classify_recommendation_intent(query: str) -> dict[str, Any]:
    """基于规则的推荐意图分类（LLM 失败时的 fallback）。"""
    if not is_recommendation_request(query):
        return {"intent": "not_recommendation", "confidence": 1.0}
    if is_recent_request(query):
        return {"intent": "recommend_recent", "confidence": 1.0}
    if is_classic_request(query):
        return {"intent": "recommend_classic", "confidence": 1.0}
    return {"intent": "recommend_balanced", "confidence": 1.0}
