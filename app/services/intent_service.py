"""查询意图识别服务。

采用「默认不检索」策略：只有用户明确需要文献时才检索知识库/联网找论文，
纯概念/技术问题和寒暄闲聊都由 LLM 直接回答，避免寒暄也触发检索。

需要检索的两类场景：
- 针对已上传「这篇」文档的精读提问 → 检索本地文档
- 明确要找/搜/查/推荐相关文献 → 检索

意图识别采用三层策略：
  Layer 1（同步，~0ms）：精读 + 检索意图关键词命中 → 检索；寒暄黑名单命中 → 不检索
  Layer 2（同步，~0ms）：上述规则无法确定 → 进入灰色地带
  Layer 3（仅灰色地带触发）：LLM 判断「是否想找文献」+ Redis 缓存（TTL 1h），
                            失败/无 LLM 时默认不检索
"""

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from app.config import get_settings
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)
settings = get_settings()

# ──────────────────────────────────────────────────────────────────────────────
# Layer 1：非知识库模式（寒暄/闲聊黑名单）
# 不再限制 ^ 行首，用完整字符串匹配，覆盖更多口语表达
# ──────────────────────────────────────────────────────────────────────────────
_NON_KNOWLEDGE_PATTERNS = [
    # 问候
    r"^(你好|您好|嗨|哈喽|hello|hi|hey)\W*$",
    r"^(早上好|下午好|晚上好|good morning|good afternoon|good evening)\W*$",
    # 感谢
    r"^(谢谢|多谢|感谢|thx|thanks|thank you|谢了|谢谢你|感谢你)\W*$",
    # 告别
    r"^(再见|拜拜|bye|goodbye|see you|回见|下次见)\W*$",
    # 道歉/客气
    r"^(不好意思|抱歉|对不起|打扰了|sorry|不打扰了)\W*$",
    # 简短肯定/否定（严格匹配，避免误伤「对比实验」等学术短语）
    r"^(好的|好|ok|okay|嗯|哦|行|可以|明白|明白了|知道了|是的|没错|对对)\W*$",
    r"^(不是|不对|不行|不用了|没有|没)\W*$",
    # 元问题（关于系统本身）
    r"(你是谁|你能做什么|你是什么|介绍一下你自己|介绍一下自己|有什么功能|怎么用|帮助)",
    # 闲聊/情绪
    r"^(在吗|在不在|忙吗|吃了吗|最近怎么样|你好厉害|哈哈|哈哈哈|haha|lol|好棒|真棒|厉害了)\W*$",
    r"^(没事|没关系|随便|都行|无所谓|算了|好吧)\W*$",
    # 纯感叹
    r"^[！!。？?~～…\s]*$",
    # 确认类短句（5字以内且无学术词汇时匹配）
    r"^(继续|好的继续|知道了谢谢|收到|明白了谢谢)\W*$",
]

_NON_KNOWLEDGE_REGEX = re.compile("|".join(_NON_KNOWLEDGE_PATTERNS), re.IGNORECASE)

# 学术关键词：用于判断是否需要检索知识库，以及是否强制启用联网搜索。
# 合并了原 _KNOWLEDGE_KEYWORDS 和 _FORCE_WEB_KEYWORDS 的高信号部分，避免维护两份重叠列表。
_ACADEMIC_KEYWORDS = [
    # 文献/推荐
    "论文", "文献", "文章", "推荐", "相关论文", "最新论文",
    "recent", "latest", "survey", "review", "paper", "papers", "article", "publication", "综述",
    # 方法/模型
    "方法", "模型", "算法", "网络", "架构", "机制", "模块", "结构", "框架",
    "检测", "识别", "分类", "分割", "跟踪", "定位", "特征", "数据集", "实验", "性能",
    "精度", "准确率", "召回率", "f1", "map", "创新", "贡献", "对比", "比较", "分析",
    "总结", "介绍", "解释", "原理", "训练", "推理", "实时", "轻量化", "量化", "剪枝", "蒸馏",
    # 英文术语
    "object detection", "image classification", "semantic segmentation",
    "instance segmentation", "panoptic segmentation", "attention", "transformer", "cnn",
    "r-cnn", "fast r-cnn", "faster r-cnn", "yolo", "detr", "ssd", "retinanet",
    "resnet", "vit", "bert", "gpt", "llm", "mamba",
    "deep learning", "machine learning", "neural network",
    # 中文场景
    "卷积", "目标检测", "图像分类", "语义分割", "实例分割", "神经网络", "深度学习", "机器学习",
]


# ──────────────────────────────────────────────────────────────────────────────
# 检索意图关键词（默认不检索策略下，只有明确要找/搜/查文献时才检索）
# 注意：推荐类（推荐/顶刊/顶会）走独立的推荐路径，不在此列表
# ──────────────────────────────────────────────────────────────────────────────
_RETRIEVAL_INTENT_KEYWORDS = [
    # 找 + 文献
    "找论文", "找文献", "找文章", "找相关论文", "找几篇", "帮我找",
    # 搜 + 文献
    "搜论文", "搜文献", "搜文章", "搜索论文", "搜索文献", "搜一下",
    # 查 + 文献
    "查论文", "查文献", "查资料", "查找文献", "查一下文献",
    # 相关文献表达
    "相关论文", "相关文献", "相关研究", "相关工作", "参考文献",
    # 检索/综述
    "文献检索", "检索文献", "检索论文",
    # 英文
    "find papers", "find literature", "search papers", "search for papers",
    "related work", "related papers", "any papers", "relevant papers",
    "literature on", "papers on", "papers about",
]

# 模糊匹配：动词 + 可选词 + 文献目标词。
# 单独覆盖"有没有相关的文献"这类口语表达，避免被"相关文献"精确词漏掉。
_RETRIEVAL_INTENT_PATTERNS = [
    re.compile(
        r"(找|搜|查|看看有没有|有没有|有哪些|给我找|帮我找|帮我搜|帮我查)"
        r".{0,20}"
        r"(论文|文献|文章|paper|papers|publication)",
        re.IGNORECASE,
    ),
    re.compile(
        r"有没有"
        r".{0,20}"
        r"(相关的?|对应的?|类似的?)?"
        r"(论文|文献|文章)",
        re.IGNORECASE,
    ),
]


def _has_retrieval_intent(query_lower: str) -> bool:
    """是否含明确的文献检索意图（找/搜/查文献），支持精确关键词和模糊正则两种匹配。"""
    if any(kw in query_lower for kw in _RETRIEVAL_INTENT_KEYWORDS):
        return True
    return any(pattern.search(query_lower) for pattern in _RETRIEVAL_INTENT_PATTERNS)


def _rule_based_needs_knowledge(query: str) -> bool | None:
    """规则快速判断是否需要检索知识库（默认不检索策略）。

    仅两类情况判定为需要检索：
      1. 针对已上传文献的精读提问（"这篇…"）→ 检索本地文档
      2. 明确的文献检索意图（找/搜/查文献）→ 检索

    纯技术概念问题（如"YOLO 原理是什么"）不在此判定为检索，
    交给 LLM 直接用已有知识回答。

    Returns:
        True  — 明确需要检索
        False — 明确不需要检索（寒暄/闲聊）
        None  — 灰色地带，交给 Layer 3 LLM 兜底
    """
    query_stripped = query.strip()
    query_lower = query_stripped.lower()
    if not query_lower:
        return False

    # ① 针对已上传"这篇"文档的精读提问 → 检索本地文档
    if is_deep_reading_request(query_stripped):
        return True

    # 推荐类在 chat.py 中仍优先走独立推荐路径；这里也标记为需要知识，
    # 保障其它入口直接调用 needs_knowledge_base() 时不会落到灰色地带。
    if is_recommendation_request(query_stripped):
        return True

    # ② 明确的文献检索意图 → 检索
    if _has_retrieval_intent(query_lower):
        return True

    # 命中寒暄/闲聊黑名单 → 不检索
    if _NON_KNOWLEDGE_REGEX.search(query_lower):
        return False

    # 灰色地带（含纯技术概念问题、隐含找文献需求）→ 交给 Layer 3 LLM
    return None


_RECOMMENDATION_KEYWORDS = [
    # 中文推荐表达
    "推荐",
    "顶刊",
    "顶会",
    "顶刊顶会",
    "推荐论文",
    "相关论文",
    "最新论文",
    "热门论文",
    "给我推荐",
    "推荐几篇",
    "推荐一些",
    # 英文推荐表达
    "paper recommendation",
    "recommend papers",
    "recommend some papers",
    "top conferences",
    "top journals",
    "top venues",
]


def is_recommendation_request(query: str) -> bool:
    """判断用户是否在请求论文推荐。"""
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    return any(kw.lower() in query_lower for kw in _RECOMMENDATION_KEYWORDS)


# 时间敏感关键词：用户明确要求最新/近期/前沿进展
_RECENT_KEYWORDS = [
    # 中文
    "最新",
    "最近",
    "近年",
    "近期",
    "前沿",
    "进展",
    "新论文",
    "最新论文",
    "最新研究",
    "最新进展",
    "最新成果",
    "热点",
    "趋势",
    # 英文
    "latest",
    "recent",
    "newest",
    "state of the art",
    "state-of-the-art",
    "sota",
    "recent papers",
    "latest papers",
    "recent advances",
    "latest research",
]


def is_recent_request(query: str) -> bool:
    """判断用户是否明确要求最新/近期的论文或进展。"""
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    return any(kw.lower() in query_lower for kw in _RECENT_KEYWORDS)


# 经典/综述请求关键词：用户明确要求经典、传统、survey/综述类型，或明确要求更早年份的论文
_CLASSIC_KEYWORDS = [
    # 书面：经典/综述/回顾
    "经典",
    "传统",
    "早期",
    "综述",
    "回顾",
    "survey",
    "classic",
    "classical",
    "overview",
    "review",
    "traditional",
    "综述论文",
    "回顾性",
    "里程碑",
    "发展历程",
    "历史",
    # 口语：明确要求之前/更早的文章
    "之前",
    "以前",
    "更早",
    "较早",
    "早一点",
    "早几年",
    "前几年",
    "往年",
    "过去",
    "不限时间",
    "不限年份",
    "不用那么新",
    "older",
    "earlier",
    "old paper",
    "older paper",
    "foundational",
    "seminal",
    "基础性",
    "奠基性",
]


def is_classic_request(query: str) -> bool:
    """判断用户是否明确要求经典/综述/回顾性论文。"""
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    return any(kw.lower() in query_lower for kw in _CLASSIC_KEYWORDS)


_SURVEY_KEYWORDS = [
    # 明确要求生成综述文章
    "帮我写综述", "写一篇综述", "生成综述", "写综述", "综述文章", "综述报告",
    "给我一篇综述", "做一个综述", "整理综述",
    # 文献整理/梳理
    "帮我梳理", "梳理一下", "整理一下这个方向", "整理文献",
    "总结一下这个方向", "总结这个方向", "总结当前进展",
    "帮我总结", "综合分析一下",
    # 研究现状
    "研究现状", "研究进展", "发展现状", "当前进展", "领域进展",
    "这个方向有哪些方法", "主要方法有哪些", "有哪些主流方法", "主流方法有哪些",
    "主流算法", "主要算法", "方向概述",
    # 英文
    "write a survey", "literature survey", "literature review",
    "summarize the field", "overview of", "research overview",
    "state of the art overview", "survey paper",
]

# 用于区分综述请求和单纯推荐论文请求的排除词
# 包含这些词时优先走推荐路径，而非综述生成
_SURVEY_EXCLUSION_KEYWORDS = ["推荐", "找几篇", "推荐几篇", "来几篇", "recommend"]


def is_survey_request(query: str) -> bool:
    """判断用户是否在请求生成文献综述（区别于推荐论文列表）。

    命中综述关键词且不含推荐排除词时返回 True。
    """
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    # 含排除词时不触发综述（优先走推荐路径）
    if any(kw.lower() in query_lower for kw in _SURVEY_EXCLUSION_KEYWORDS):
        return False
    return any(kw.lower() in query_lower for kw in _SURVEY_KEYWORDS)


_WRITING_KEYWORDS = [
    # 明确的写作动作 + 对象（要求同时包含动作词）
    "帮我写摘要", "帮我生成摘要", "写个摘要", "写一下摘要",
    "帮我写引言", "帮我写introduction", "写个引言",
    "帮我写相关工作", "帮我写related work",
    "帮我写实验", "帮我写实验分析", "帮我写实验部分",
    "帮我写结论", "帮我写总结",
    "帮我写论文", "帮我撰写", "帮我起草",
    "帮我写一段", "帮我写一下",
    # 润色/修改（动作词本身已足够明确）
    "润色", "语言润色", "英文润色",
    "修改一下", "帮我改", "帮我修改",
    "polish", "proofread",
    "改写", "重写", "优化表述",
    # 翻译
    "翻译成英文", "translate to english", "英文翻译",
    # 投稿相关
    "cover letter", "投稿信", "回复审稿", "rebuttal",
]

# 排除词：含这些词时可能是问技术问题，而非写作任务
_WRITING_EXCLUSION_KEYWORDS = [
    "推荐", "找", "搜索", "检索", "查找", "有哪些", "什么是", "是什么",
    "怎么", "如何", "为什么", "原理", "算法", "方法",
]


def is_writing_request(query: str) -> bool:
    """判断用户是否在请求学术写作辅助（撰写/润色/翻译）。

    命中写作关键词且不含技术问答排除词时返回 True。
    """
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    if any(kw.lower() in query_lower for kw in _WRITING_EXCLUSION_KEYWORDS):
        return False
    return any(kw.lower() in query_lower for kw in _WRITING_KEYWORDS)


def force_web_search(query: str) -> bool:
    """判断查询是否属于应强制启用联网搜索的学术问题。

    命中论文/方法/算法/模型/检测/识别等学术关键词时返回 True，
    用于在前端关闭联网搜索开关的情况下仍保证学术问题能获取网络文献。
    """
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    return any(kw.lower() in query_lower for kw in _ACADEMIC_KEYWORDS)


@dataclass(frozen=True)
class ChatRouteDecision:
    """AI 聊天入口的统一分流结果。

    use_general_web 表示普通网页资料检索；use_academic_search 表示学术论文检索。
    两者必须在调用层分开处理，避免把普通网页伪装成论文证据。
    """

    mode: str
    use_general_web: bool
    use_academic_search: bool
    use_local_docs: bool
    reason: str


_REALTIME_WEB_KEYWORDS = [
    "当前", "现在", "今天", "最近", "最新", "实时", "目前", "此刻",
    "版本", "价格", "政策", "新闻", "公告", "发布", "更新", "是否还", "还维护",
    "current", "today", "latest", "recent", "now", "version", "price",
    "policy", "news", "release", "released", "updated", "maintained",
]


def is_non_knowledge_query(query: str) -> bool:
    """判断是否为寒暄、闲聊或系统元问题，不应触发检索。"""
    query_lower = query.strip().lower()
    return not query_lower or bool(_NON_KNOWLEDGE_REGEX.search(query_lower))


def is_realtime_knowledge_request(query: str) -> bool:
    """判断是否明显需要实时网页信息。"""
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    return any(kw.lower() in query_lower for kw in _REALTIME_WEB_KEYWORDS)


def should_use_web_search_for_chat(query: str, include_web: bool) -> bool:
    """聊天入口是否应为常规知识问答启用联网检索。

    推荐类请求仍由 chat.py 的独立推荐路径处理；这里面向普通问答：
    - 寒暄、感谢、系统元问题不检索；
    - 前端联网开关关闭时不检索；
    - 明确文献/论文检索不走普通网页检索，交给学术检索；
    - 其余常规知识类问题在开关打开时使用普通网页资料。
    """
    query_lower = query.strip().lower()
    if not include_web or not query_lower:
        return False
    if is_non_knowledge_query(query):
        return False
    if is_recommendation_request(query) or is_deep_reading_request(query):
        return False
    return not _has_retrieval_intent(query_lower)


async def classify_chat_route(query: str, include_web: bool) -> ChatRouteDecision:
    """统一判断 AI 智能问答应走哪条检索/回答路径。

    分流原则：
    - 推荐类请求由 chat.py 的推荐路径优先处理；
    - 文献/论文请求走学术检索；
    - 常规知识问答在联网开关打开时走普通网页搜索；
    - 寒暄/闲聊不检索。
    """
    query_stripped = query.strip()
    if is_non_knowledge_query(query_stripped):
        return ChatRouteDecision("casual", False, False, False, "非知识类闲聊或系统元问题")

    if is_recommendation_request(query_stripped):
        return ChatRouteDecision("paper_recommendation", False, True, False, "论文推荐意图")

    if is_deep_reading_request(query_stripped):
        return ChatRouteDecision("document_rag", False, include_web, True, "本地文档精读意图")

    # 聊天入口采用“开关控制普通联网”的体验：只有规则明确命中文献/论文意图时
    # 才走学术检索。灰色地带不再调用 LLM 文献意图判断，避免普通知识问答多一次延迟。
    needs_academic = _rule_based_needs_knowledge(query_stripped) is True
    if needs_academic:
        return ChatRouteDecision("academic_answer", False, True, True, "文献型问答意图")

    if not include_web:
        reason = "实时知识问题但联网开关关闭" if is_realtime_knowledge_request(query_stripped) else "普通模型问答"
        return ChatRouteDecision("general_llm", False, False, False, reason)

    if is_realtime_knowledge_request(query_stripped):
        return ChatRouteDecision("realtime_web", True, False, False, "实时知识问答")

    return ChatRouteDecision("general_web", True, False, False, "联网开关打开的常规知识问答")


async def _llm_based_needs_knowledge(query: str) -> bool:
    """Layer 3：LLM 分类 + Redis 缓存（TTL 1h）。

    仅当 Layer 1/2 无法确定时调用，判断用户是否想「找文献」。
    缓存命中时 ~1ms，缓存未命中时约 300-600ms（max_tokens=5，响应极快）。
    LLM 不可用或超时时默认回退 False（默认不检索策略）。
    """
    # 缓存 key：用 query 的 md5 前 16 位，避免存储原文
    cache_key = "intent:kb:" + hashlib.md5(query.strip().lower().encode()).hexdigest()[:16]

    # 尝试读缓存
    from app.services.cache_service import get_search_cache
    cache = get_search_cache()
    cached = await cache.get_json(cache_key)
    if cached is not None:
        logger.debug("意图识别缓存命中 key=%s result=%s", cache_key, cached)
        return bool(cached)

    if not settings.llm_api_key:
        # 无 LLM 时，灰色地带默认不检索（默认不检索策略）
        return False

    prompt = (
        "用户在和一个学术助手对话。判断这句话是否需要去检索文献库/联网找论文来回答。"
        "只回答 YES 或 NO，不要解释。\n"
        "YES = 用户想查找/搜索/推荐相关论文文献，或想了解某方向有哪些研究/相关工作。\n"
        "NO  = 寒暄闲聊、情绪表达、系统功能询问，或只是问某个概念/方法的原理"
        "（这类可以用已有知识直接回答，无需查文献）。\n\n"
        f"问题：{query}\n\n答："
    )

    try:
        client = get_async_client()
        response = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": 0.0,
                "max_tokens": 5,
            },
            timeout=5.0,  # 意图识别超时 5s，超时直接回退
        )
        response.raise_for_status()
        data = response.json()
        content = (
            data.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
            .upper()
        )
        result = content.startswith("YES")
        # 写缓存，TTL 1h
        await cache.set_json(cache_key, result, ttl=3600)
        logger.debug("意图识别 LLM 判断 query=%r result=%s", query[:50], result)
        return result
    except Exception as exc:
        logger.warning("LLM 意图分类失败，默认不检索: %s", exc)
        return False


async def needs_knowledge_base(query: str) -> bool:
    """判断查询是否需要检索知识库（默认不检索策略）。

    只有以下两类才检索：
      ① 精读「这篇」已上传文档  ② 明确要找/搜/查/推荐文献
    纯技术概念问题（如「YOLO 原理」）与寒暄一律不检索，交给 LLM 直接回答。

    三层策略：
      Layer 1+2（同步规则，~0ms）：明确检索意图 → True；其余明确场景 → False
      Layer 3（LLM + Redis 缓存）：灰色地带兜底，判断「是否想找文献」，
                                    失败/无 LLM 时默认 False（不检索）
    """
    rule_result = _rule_based_needs_knowledge(query)
    if rule_result is not None:
        return rule_result
    # 灰色地带：调用 LLM 判断是否想找文献
    return await _llm_based_needs_knowledge(query)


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
    """判断用户请求是否为论文推荐，以及时间偏好。

    优先使用 LLM；未启用或失败时回退到规则判断。

    Returns:
        {"intent": "recommend_recent|recommend_classic|recommend_balanced|not_recommendation", "confidence": float}
    """
    if not settings.recommendation_llm_intent_detection_enabled or not settings.llm_api_key:
        return _rule_classify_recommendation_intent(query)

    prompt = _RECOMMENDATION_INTENT_PROMPT.format(query=query)
    try:
        client = get_async_client()
        response = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": 0.0,
                "max_tokens": 60,
            },
            timeout=settings.recommendation_llm_timeout_seconds,
        )
        response.raise_for_status()
        data = response.json()
        content = (
            data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        )
        parsed = json.loads(content)
        intent = parsed.get("intent", "not_recommendation")
        confidence = float(parsed.get("confidence", 0.0))
        if intent in {
            "recommend_recent",
            "recommend_classic",
            "recommend_balanced",
            "not_recommendation",
        }:
            return {"intent": intent, "confidence": confidence}
    except Exception as exc:
        logger.warning("LLM 推荐意图分类失败: %s", exc)

    return _rule_classify_recommendation_intent(query)


_DEEP_READING_KEYWORDS = [
    # 精读/深读
    "精读", "精读一下", "仔细读", "深入分析", "详细分析",
    # 分析特定论文（"这篇"信号最强）
    "分析这篇", "分析这篇论文", "分析这篇文章", "分析一下这篇",
    "解读这篇", "解读这篇论文",
    # 创新点/贡献
    "创新点", "这篇的创新", "这篇论文的创新", "这篇文章的创新",
    "主要贡献", "核心贡献", "贡献是什么", "有什么贡献",
    # 这篇讲了什么
    "这篇讲了什么", "这篇说了什么", "这篇文章讲", "这篇论文讲",
    "这篇文章说", "这篇论文说", "这篇研究了什么",
    # 总结特定文章
    "总结这篇", "总结一下这篇", "这篇的总结",
    # 方法/实验
    "这篇的方法", "这篇用了什么方法", "这篇文章的方法", "这篇论文的方法",
    "这篇的实验", "这篇的结果", "这篇的实验结果",
    # 局限性
    "这篇的局限", "这篇有什么不足", "这篇的缺点",
]


def is_deep_reading_request(query: str) -> bool:
    """判断用户是否在请求对特定文献进行深度精读分析。

    通常含有"这篇"+"分析/创新点/方法"等信号词。
    """
    query_lower = query.strip().lower()
    if not query_lower:
        return False
    return any(kw.lower() in query_lower for kw in _DEEP_READING_KEYWORDS)


def _rule_classify_recommendation_intent(query: str) -> dict[str, Any]:
    """基于规则的推荐意图分类，作为 LLM 失败时的 fallback。"""
    if not is_recommendation_request(query):
        return {"intent": "not_recommendation", "confidence": 1.0}

    if is_recent_request(query):
        return {"intent": "recommend_recent", "confidence": 1.0}
    if is_classic_request(query):
        return {"intent": "recommend_classic", "confidence": 1.0}
    return {"intent": "recommend_balanced", "confidence": 1.0}
