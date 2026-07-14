"""查询意图识别服务。

用于区分：
- 常规寒暄 / 闲聊 / 元问题（不需要检索知识库）
- 学术 / 文献 / 技术问题（需要检索知识库）
"""

import json
import logging
import re
from typing import Any

from app.config import get_settings
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)
settings = get_settings()

# 常见寒暄、感谢、告别、元问题等不需要检索知识库的查询模式
_NON_KNOWLEDGE_PATTERNS = [
    # 问候
    r"^(你好|您好|嗨|哈喽|hello|hi|hey|morning|afternoon|evening)",
    # 感谢
    r"^(谢谢|多谢|感谢|thx|thanks|thank you)",
    # 告别
    r"^(再见|拜拜|bye|goodbye|see you)",
    # 道歉/客气
    r"^(不好意思|抱歉|对不起|打扰了|sorry)",
    # 肯定/否定/附和
    r"^(好的|ok|okay|嗯|哦|行|可以|明白了|知道了|是的|不是|没错|对|不对)",
    # 元问题（关于系统本身，不含学术内容）
    r"^(你是谁|你能做什么|你是什么|介绍一下自己|有什么功能|怎么用|帮助|help)",
    # 闲聊
    r"^(在吗|在不在|忙吗|吃了吗|今天天气|最近怎么样)",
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


def _rule_based_needs_knowledge(query: str) -> bool:
    """基于规则的意图判断。

    对学术场景采取保守策略：未知查询默认需要检索，避免漏掉潜在学术问题。
    """
    query_lower = query.strip().lower()
    if not query_lower:
        return False

    # 如果命中非知识库模式，直接判定为不需要检索
    if _NON_KNOWLEDGE_REGEX.match(query_lower):
        return False

    # 如果包含明确学术关键词，判定为需要检索
    for kw in _ACADEMIC_KEYWORDS:
        if kw.lower() in query_lower:
            return True

    # 无法确定时，默认需要知识库
    return True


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


async def _llm_based_needs_knowledge(query: str) -> bool:
    """使用 LLM 判断查询是否需要检索知识库。

    当规则无法确定时使用。如果 LLM 不可用，默认返回 True（保守策略）。
    """
    if not settings.llm_api_key:
        return True

    prompt = f"""判断以下用户问题是否需要检索学术知识库来回答。

问题：{query}

请只回答 "YES" 或 "NO"。
- YES：问题涉及学术概念、论文内容、技术方法、实验结果等，需要检索知识库。
- NO：问题是问候、感谢、告别、闲聊、关于系统功能的一般性问题等，不需要检索知识库。

回答："""

    try:
        client = get_async_client()
        response = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={
                "model": settings.llm_model,
                "messages": [
                    {"role": "user", "content": prompt},
                ],
                "stream": False,
                "temperature": 0.0,
                "max_tokens": 10,
            },
        )
        response.raise_for_status()
        data = response.json()
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip().upper()
        return content.startswith("YES")
    except Exception as exc:
        logger.warning("LLM 意图分类失败，默认需要检索: %s", exc)
        return True


async def needs_knowledge_base(query: str) -> bool:
    """判断查询是否需要检索知识库。

    使用简化的规则快速判断；不再调用 LLM，避免延迟。
    """
    return _rule_based_needs_knowledge(query)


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
