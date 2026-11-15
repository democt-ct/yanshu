"""论文推荐服务：基于用户研究方向与上传文献生成实时推荐。"""

import asyncio
import logging
import re
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.constants import STRICT_TOP_VENUES, TOP_VENUES
from app.models.bookmark import PaperBookmark
from app.models.document import Document
from app.models.recommendation import RecommendedPaper
from app.services import search_service
from app.services.journal_ranking_service import (
    get_venue_ranking,
    is_q1_q2,
    ranking_data_available,
    score_zone_quality,
    zone_tier_label,
)
from app.services.journal_service import get_journal_tier, score_venue_quality
from app.services.stop_words import get_common_stop_words

logger = logging.getLogger(__name__)
settings = get_settings()

# 通用停用词，用于从标题提取关键词
_STOP_WORDS = get_common_stop_words()

_RECOMMENDATION_REQUEST_WORDS = {
    "recommend",
    "recommendation",
    "paper",
    "papers",
    "article",
    "articles",
    "论文",
    "文献",
    "文章",
    "推荐",
    "几篇",
    "一些",
    "最新",
    "相关",
}

_DOMAIN_QUERY_EXPANSIONS: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (
        ("金属表面缺陷", "金属缺陷", "metal surface defect", "metal defect"),
        (
            "metal surface defect detection",
            "industrial surface defect detection",
            "steel surface defect detection",
            "surface defect inspection",
        ),
    ),
    (
        ("表面缺陷", "surface defect"),
        (
            "surface defect detection",
            "surface anomaly detection",
            "industrial defect detection",
            "surface defect inspection",
        ),
    ),
    (
        ("工业缺陷", "industrial defect"),
        (
            "industrial defect detection",
            "industrial anomaly detection",
            "visual defect detection",
        ),
    ),
    (
        ("缺陷检测", "defect detection"),
        (
            "defect detection",
            "industrial defect detection",
            "visual defect detection",
        ),
    ),
    # 医学图像分割扩展
    (
        ("医学图像分割", "medical image segmentation"),
        (
            "medical image segmentation",
            "medical segmentation deep learning",
            "u-net medical segmentation",
            "3d medical image segmentation",
        ),
    ),
    (
        ("ct分割", "mri分割", "肿瘤分割", "器官分割", "病理分割"),
        (
            "medical image segmentation",
            "organ segmentation deep learning",
            "tumor segmentation",
            "pathology image segmentation",
        ),
    ),
    # 深度聚类扩展
    (
        ("深度聚类", "deep clustering"),
        (
            "deep clustering",
            "deep embedded clustering",
            "self-supervised clustering",
            "contrastive clustering representation learning",
        ),
    ),
    # 传统聚类扩展
    (
        ("聚类算法", "传统聚类", "clustering algorithm"),
        (
            "clustering algorithm",
            "k-means clustering",
            "spectral clustering",
            "hierarchical clustering density",
        ),
    ),
    (
        ("谱聚类", "spectral clustering"),
        (
            "spectral clustering graph",
            "spectral clustering algorithm",
        ),
    ),
    (
        ("对比学习", "自监督学习", "contrastive learning"),
        (
            "contrastive learning clustering",
            "self-supervised representation learning clustering",
            "contrastive self-supervised learning",
        ),
    ),
]

_CHINESE_TOPIC_TERMS = (
    # 检测类
    "金属表面缺陷",
    "工业缺陷",
    "表面缺陷",
    "钢材缺陷",
    "缺陷检测",
    "异常检测",
    "目标检测",
    "小目标检测",
    # 医学分割类
    "医学图像分割",
    "图像分割",
    "ct分割",
    "mri分割",
    "病理分割",
    "肿瘤分割",
    "器官分割",
    # 聚类类
    "深度聚类",
    "聚类算法",
    "传统聚类",
    "谱聚类",
    "密度聚类",
    "层次聚类",
    "对比学习",
    "自监督学习",
)


def _extract_keywords(text: str, max_keywords: int = 5) -> list[str]:
    """从文本中提取有意义的关键词（中英文兼顾）。"""
    if not text:
        return []

    text_lower = text.lower()
    # 英文词（长度 >=3）与中文词（长度 >=2）
    english_tokens = re.findall(r"[a-zA-Z]{3,}", text_lower)
    chinese_tokens = re.findall(r"[一-鿿]{2,}", text_lower)
    tokens = english_tokens + chinese_tokens

    # 统计词频并过滤停用词
    freq: dict[str, int] = {}
    for token in tokens:
        if token in _STOP_WORDS:
            continue
        freq[token] = freq.get(token, 0) + 1

    # 按频率降序，频率相同按字母序
    sorted_tokens = sorted(freq.items(), key=lambda x: (-x[1], x[0]))
    return [token for token, _ in sorted_tokens[:max_keywords]]


def _expand_topic_queries(topic: str) -> list[str]:
    """Return academic query variants for common user topic phrases."""
    normalized = (topic or "").lower()
    expansions: list[str] = []
    for triggers, queries in _DOMAIN_QUERY_EXPANSIONS:
        if any(trigger.lower() in normalized for trigger in triggers):
            expansions.extend(queries)
    if topic:
        expansions.append(topic)
    return list(dict.fromkeys(query for query in expansions if query))


def _has_domain_expansion(topic: str) -> bool:
    normalized = (topic or "").lower()
    return any(
        any(trigger.lower() in normalized for trigger in triggers)
        for triggers, _queries in _DOMAIN_QUERY_EXPANSIONS
    )


def _split_chinese_topic_terms(topic: str) -> list[str]:
    """Extract concrete Chinese topic phrases instead of one oversized token."""
    terms: list[str] = []
    for term in _CHINESE_TOPIC_TERMS:
        if term in topic:
            terms.append(term)
    if terms:
        return terms
    return re.findall(r"[一-鿿]{2,4}", topic)


def _extract_user_topic(user_hint: str) -> str:
    """移除推荐请求的套话，保留可直接交给学术搜索的主题。"""
    topic = (user_hint or "").strip().lower()
    if not topic:
        return ""

    topic = re.sub(
        r"(?:请|帮我|给我|麻烦|想要|帮忙|推荐|找|看看|来|一下|当前|几篇|一些|相关|最新|近年|经典|论文|文献|文章)+",
        " ",
        topic,
        flags=re.IGNORECASE,
    )
    topic = re.sub(
        r"\b(?:please|recommend(?:ation)?|find|show|me|some|about|papers?|articles?)\b",
        " ",
        topic,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", topic).strip(" ，。,.!?？！的")


def _extract_topic_keywords(user_hint: str, max_keywords: int = 5) -> list[str]:
    """提取当次请求的主题词，排除“推荐论文”等通用表达。"""
    topic = _extract_user_topic(user_hint)
    keywords: list[str] = []
    expanded_queries = _expand_topic_queries(topic)
    if expanded_queries and expanded_queries != [topic]:
        for query in expanded_queries:
            for token in re.findall(r"[a-zA-Z]{3,}", query.lower()):
                if token not in _STOP_WORDS and token not in keywords:
                    keywords.append(token)
    for term in _split_chinese_topic_terms(topic):
        if term not in keywords:
            keywords.append(term)
    for keyword in _extract_keywords(topic, max_keywords=max_keywords):
        if keyword not in _RECOMMENDATION_REQUEST_WORDS and keyword not in keywords:
            keywords.append(keyword)
    return keywords[:max_keywords]


def _build_search_queries(
    research_direction: str | None,
    document_titles: list[str],
    user_hint: str = "",
    max_keywords: int = 3,
) -> list[str]:
    """根据研究方向、文献标题和用户提示构建推荐搜索查询。

    策略：
    - 每个方向一条基础查询；
    - 从用户上传文献提取关键词，与方向主题组合成更具体的查询短语；
    - 可选注入用户原始请求（user_hint）增加个性化；
    - 若关键词无法组合，则回退到方向基础查询。
    """
    queries: list[str] = []
    seen: set[str] = set()

    base = _DIRECTION_BASE_QUERY.get(research_direction, "")
    topic = _extract_user_topic(user_hint)
    if topic:
        domain_expanded = _has_domain_expansion(topic)
        for topic_query in _expand_topic_queries(topic):
            topic_query_lower = topic_query.lower()
            if topic_query_lower not in seen:
                queries.append(topic_query)
                seen.add(topic_query_lower)
            if base and not domain_expanded and topic_query_lower != base.lower():
                primary_query = f"{base} {topic_query}".strip()
                if primary_query.lower() not in seen:
                    queries.append(primary_query)
                    seen.add(primary_query.lower())

    if base and base.lower() not in seen:
        queries.append(base)
        seen.add(base.lower())

    base_words = set(base.lower().split())

    # 从用户上传文献标题提取关键词，与方向主题组合
    all_keywords: list[str] = []
    for title in document_titles:
        all_keywords.extend(_extract_keywords(title, max_keywords=max_keywords))

    seen_kw: set[str] = set()
    unique_keywords: list[str] = []
    for kw in all_keywords:
        kw_lower = kw.lower()
        if kw_lower in seen_kw:
            continue
        seen_kw.add(kw_lower)
        unique_keywords.append(kw)

    for kw in unique_keywords[:max_keywords]:
        if kw.lower() in base_words:
            # 关键词已是方向主题的一部分，避免冗余查询
            continue
        combined = f"{base} {kw}".strip()
        combined_lower = combined.lower()
        if combined_lower not in seen:
            seen.add(combined_lower)
            queries.append(combined)

    # 可选注入用户原始请求（如“小目标检测”“实时检测”）
    if topic and topic.lower() not in seen:
        queries.append(topic)

    # 兜底：确保至少有一个查询
    if not queries:
        queries.append(topic or "machine learning")

    return queries[: max_keywords + 2]


async def build_recommendation_queries(
    research_direction: str | None,
    document_titles: list[str],
    user_hint: str = "",
    *,
    max_keywords: int = 3,
) -> list[str]:
    """构建推荐搜索查询（纯规则实现，零 LLM 调用）。"""
    return _build_search_queries(
        research_direction=research_direction,
        document_titles=document_titles,
        user_hint=user_hint,
        max_keywords=max_keywords,
    )


# 方向基础查询：每个方向只保留一条代表性查询。
_DIRECTION_BASE_QUERY: dict[str, str] = {
    "object_detection": "object detection",
    "medical_segmentation": "medical image segmentation",
    "traditional_clustering": "clustering algorithm",
    "deep_clustering": "deep clustering",
    "embodied_intelligence": "embodied intelligence robot learning",
}


# 方向核心词：用于校验推荐结果是否偏离主题。
# 扁平列表，每个术语只要在标题或摘要中命中即视为相关。
# 优先保留具体、不易歧义的短语/术语；移除模型缩写等易在摘要中被顺带提及的词。
_DIRECTION_CORE_TERMS: dict[str, list[str]] = {
    "object_detection": [
        "object detection",
        "small object detection",
        "tiny object detection",
        "oriented object detection",
        "rotated object detection",
        "3d object detection",
        "video object detection",
        "aerial object detection",
        "remote sensing object detection",
        "infrared object detection",
        "industrial defect detection",
        "surface defect detection",
        "pcb defect detection",
        "defect detection",
        "目标检测",
        "小目标检测",
        "缺陷检测",
        "anchor-free",
        "anchor free",
        "feature pyramid network",
        "non-maximum suppression",
        "nms",
        "iou",
        "bounding box",
        "bbox regression",
    ],
    "medical_segmentation": [
        "medical image segmentation",
        "medical segmentation",
        "clinical segmentation",
        "ct segmentation",
        "mri segmentation",
        "pathology segmentation",
        "lesion segmentation",
        "organ segmentation",
        "tumor segmentation",
        "cell segmentation",
        "3d medical image segmentation",
        "semi-supervised medical image segmentation",
        "few-shot medical image segmentation",
        "nnunet",
        "nn-u-net",
        "transunet",
        "swin-unet",
        "medical sam",
        "sam medical",
        "病理分割",
        "医学分割",
        "语义分割",
        "图像分割",
    ],
    "traditional_clustering": [
        "k-means",
        "kmeans++",
        "dbscan",
        "hierarchical clustering",
        "agglomerative clustering",
        "spectral clustering",
        "mean shift",
        "affinity propagation",
        "gaussian mixture model",
        "fuzzy c-means",
        "clustering algorithm",
        "data clustering",
        "聚类算法",
        "层次聚类",
        "k均值",
    ],
    "deep_clustering": [
        "deep embedded clustering",
        "self-supervised clustering",
        "contrastive clustering",
        "representation clustering",
        "neural clustering",
        "deep clustering",
        "深度聚类",
        "神经聚类",
    ],
    "embodied_intelligence": [
        "embodied intelligence",
        "embodied ai",
        "embodied agent",
        "robot learning",
        "robotic manipulation",
        "vision-language-action",
        "vision language action model",
        "vla model",
        "imitation learning",
        "reinforcement learning robot",
        "sim-to-real",
        "sim2real",
        "robot policy learning",
        "manipulation policy",
        "navigation agent",
        "embodied navigation",
        "object manipulation",
        "dexterous manipulation",
        "diffusion policy",
        "world model",
        "具身智能",
        "具身",
        "机器人学习",
        "机器人操作",
        "模仿学习",
        "策略学习",
    ],
}


def _term_matches(text: str, term: str) -> bool:
    """检查文本中是否包含指定术语，避免短英文缩写被误匹配为其他单词的子串。

    - 中文术语使用子串匹配；
    - 英文多词短语使用子串匹配；
    - 单个英文术语使用单词边界匹配，避免 "iou" 匹配到 "previous"、
      "detr" 匹配到 "dextran"。
    """
    text_lower = text.lower()
    term_lower = term.lower()

    # 中文术语：子串匹配即可
    if any("一" <= c <= "鿿" for c in term):
        return term_lower in text_lower

    # 多词短语使用子串匹配（本身已较具体）
    if " " in term_lower or "-" in term_lower:
        return term_lower in text_lower

    # 单个英文术语使用单词边界
    pattern = r"\b" + re.escape(term_lower) + r"(?:[^a-z]|$)"
    return bool(re.search(pattern, text_lower))


def _paper_matches_direction(
    paper: dict[str, Any],
    research_direction: str | None,
    keywords: list[str],
    min_keyword_matches: int = 2,
) -> bool:
    """判断论文是否与研究方向/用户关注主题相关。

    策略：
    - 研究方向明确且存在于方向核心词表时，命中任意一个核心术语即视为相关；
    - 未命中核心术语时，若命中至少 min_keyword_matches 个用户关键词，也视为相关；
    - 无研究方向时，要求标题/摘要中至少命中 min_keyword_matches 个用户关键词；
    - 既无方向也无关键词时默认放行，保持通用推荐可用性。
    """
    title = (paper.get("title") or "").lower()
    abstract = (paper.get("abstract") or "").lower()
    text = f"{title} {abstract}"

    if research_direction and research_direction in _DIRECTION_CORE_TERMS:
        for term in _DIRECTION_CORE_TERMS[research_direction]:
            if _term_matches(text, term):
                return True
        if keywords:
            keyword_matches = sum(1 for kw in keywords if _term_matches(text, kw))
            return keyword_matches >= min_keyword_matches
        return False

    if keywords:
        matches = sum(1 for kw in keywords if _term_matches(text, kw))
        return matches >= min_keyword_matches

    return True


async def classify_paper_relevance(
    papers: list[dict[str, Any]],
    user_query: str,
    research_direction: str | None,
    keywords: list[str],
    topic_keywords: list[str] | None = None,
    *,
    min_confidence: float = 0.7,
) -> list[dict[str, Any]]:
    """判断论文列表是否与研究方向/用户关注主题相关（纯规则实现，零 LLM 调用）。

    Args:
        papers: 候选论文列表
        user_query: 用户原始请求或合并后的查询字符串（保留参数兼容，未使用）
        research_direction: 用户研究方向
        keywords: 用户关键词
        min_confidence: 保留参数兼容，未使用

    Returns:
        通过相关性判断的论文子集
    """
    topic_keywords = topic_keywords or []
    # 当次用户已经给出细分主题时，需要命中足够多的主题信号；
    # 对短英文主题保持严格，对中英混合扩展主题允许同义表达命中，避免中文原词把英文论文误过滤掉。
    if len(topic_keywords) <= 3:
        required_topic_matches = len(topic_keywords)
    else:
        required_topic_matches = max(2, (len(topic_keywords) + 1) // 2)

    return [
        paper
        for paper in papers
        if _paper_matches_direction(paper, research_direction, keywords, min_keyword_matches=2)
        and (
            not topic_keywords
            or sum(
                1
                for keyword in topic_keywords
                if _term_matches(
                    f"{paper.get('title') or ''} {paper.get('abstract') or ''}", keyword
                )
            )
            >= required_topic_matches
        )
    ]


def _parse_year(published_date: str | None) -> int | None:
    """从 published_date 字符串解析年份。"""
    if not published_date:
        return None
    match = re.search(r"\d{4}", str(published_date))
    if match:
        return int(match.group(0))
    return None


def _tier_priority(tier: str | None) -> int:
    """期刊等级排序优先级：中科院1区最高，其余依次；未知最低（仅作补位）。"""
    text = str(tier or "")
    if "中科院1区" in text:
        return 5
    if "中科院2区" in text:
        return 4
    if text.upper().startswith("CCF-A"):
        return 4
    if "中科院3区" in text:
        return 3
    if text.upper().startswith("CCF-B"):
        return 2
    if "中科院4区" in text:
        return 2
    if text.upper().startswith("CCF-C"):
        return 1
    return 0


def _score_novelty(published_date: str | None) -> float:
    """根据发表年份计算新颖度分数（0-1）。

    越新的论文分数越高，只考虑最近 N 年，更早的论文统一给低分。
    """
    year = _parse_year(published_date)
    if year is None:
        return 0.5

    current_year = datetime.utcnow().year
    recent_cutoff = current_year - settings.recommendation_recent_years

    if year >= current_year:
        return 1.0
    if year < recent_cutoff:
        # 超过 recent_years 的论文，年份越老分数越低，最低 0.2
        return max(0.2, 0.5 - 0.05 * (recent_cutoff - year))

    # 在 recent_years 窗口内线性递减
    return round(0.6 + 0.4 * (year - recent_cutoff) / settings.recommendation_recent_years, 2)


def _score_impact(cited_by_count: int | None) -> float:
    """根据被引次数计算影响力分数（0-1）。"""
    count = cited_by_count or 0
    if count >= 1000:
        return 1.0
    if count >= 500:
        return 0.9
    if count >= 200:
        return 0.8
    if count >= 100:
        return 0.7
    if count >= 50:
        return 0.6
    if count >= 20:
        return 0.5
    if count >= 10:
        return 0.4
    if count >= 5:
        return 0.35
    return 0.3


def _build_scoring_keywords(
    queries: list[str],
    keywords: list[str],
    research_direction: str | None,
) -> list[str]:
    """合并中文主题词、生成查询里的英文词和方向核心词。

    学术搜索会把中文主题翻译成英文，候选论文标题/摘要通常是英文；
    只用中文关键词打分会让所有候选都被判为 0 相关。
    """
    scoring_keywords = list(keywords)
    for query in queries:
        for token in re.findall(r"[a-zA-Z][a-zA-Z0-9\-]{2,}", query.lower()):
            if token not in _STOP_WORDS and token not in scoring_keywords:
                scoring_keywords.append(token)
    for term in _DIRECTION_CORE_TERMS.get(research_direction or "", [])[:6]:
        if term not in scoring_keywords:
            scoring_keywords.append(term)
    return scoring_keywords[:16]


def _score_relevance(
    paper: dict[str, Any],
    keywords: list[str],
) -> float:
    """计算论文与关键词的相关性分数（0-1）。

    标题命中权重更高，因为标题通常比摘要更能代表论文主题。
    """
    if not keywords:
        return 0.5

    title = (paper.get("title") or "").lower()
    abstract = (paper.get("abstract") or "").lower()

    title_matches = sum(2 for kw in keywords if kw.lower() in title)
    abstract_matches = sum(1 for kw in keywords if kw.lower() in abstract)
    total_matches = title_matches + abstract_matches

    return round(min(1.0, 0.3 + 0.15 * total_matches), 2)


# 推荐结果最低相关性阈值，低于此值的论文不进入候选池
_MIN_RELEVANCE_SCORE = 0.6


def _calculate_overall_score(
    venue_score: float,
    impact_score: float,
    novelty_score: float,
    relevance_score: float,
) -> float:
    """加权计算综合推荐分数。"""
    return round(
        venue_score * settings.recommendation_venue_weight
        + impact_score * settings.recommendation_impact_weight
        + novelty_score * settings.recommendation_novelty_weight
        + relevance_score * settings.recommendation_relevance_weight,
        3,
    )


def _calculate_overall_score_prefer_recent(
    venue_score: float,
    impact_score: float,
    novelty_score: float,
    relevance_score: float,
) -> float:
    """最新优先模式下的综合推荐分数。

    提升新颖度权重，降低影响力权重，避免高引用老论文垄断头部位置。
    """
    boost = settings.recommendation_prefer_recent_novelty_boost
    total = (
        settings.recommendation_venue_weight
        + settings.recommendation_impact_weight
        + settings.recommendation_novelty_weight
        + settings.recommendation_relevance_weight
        + boost
    )
    return round(
        (
            venue_score * settings.recommendation_venue_weight
            + impact_score * max(0.0, settings.recommendation_impact_weight - boost * 0.5)
            + novelty_score * (settings.recommendation_novelty_weight + boost)
            + relevance_score * settings.recommendation_relevance_weight
        )
        / total,
        3,
    )


def _sort_papers_for_recent(
    papers: list[dict[str, Any]],
    score_key: str = "overall_score",
) -> list[dict[str, Any]]:
    """按年份降序为主、同年份按综合分数降序排序，确保最新论文优先露出。"""

    def _key(paper: dict[str, Any]) -> tuple[int, float]:
        year = _parse_year(paper.get("published_date")) or 0
        score = paper.get(score_key, 0.0) or 0.0
        return (year, score)

    return sorted(papers, key=_key, reverse=True)


def _filter_recent_papers(
    papers: list[dict[str, Any]],
    recent_years: int,
    min_ratio: float,
    limit: int,
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """过滤并保证近 N 年论文占比不低于阈值。

    strict=True（默认推荐模式）：
        严格锁定近 N 年，不自动放宽时间窗口。哪怕结果数量较少，
        也只返回近 N 年的论文，让用户看到的都是最新内容。

    strict=False（用户明确要求经典/综述/更早文献时）：
        近年论文不足时逐步放宽到 N+1、N+2 年，直到满足最低数量阈值。

    两种模式均按年份降序排列，最新论文排在前面。
    """
    current_year = datetime.utcnow().year
    cutoff = current_year - recent_years

    if strict:
        # 严格模式：直接卡近 N 年，不放宽
        result = [
            p for p in papers
            if _parse_year(p.get("published_date")) is not None
            and _parse_year(p.get("published_date")) >= cutoff
        ]
        result.sort(
            key=lambda p: (_parse_year(p.get("published_date")) or 0, p.get("overall_score", 0.0)),
            reverse=True,
        )
        if len(result) >= max(1, int(limit * min_ratio)):
            return result

        # 近 N 年不足时，优先补充到近 N+2 年的高相关论文，而不是直接全部放开
        logger.info(
            "strict 模式近 %d 年仅 %d 篇，补充近 %d 年论文",
            recent_years,
            len(result),
            recent_years + 2,
        )
        relaxed_cutoff = cutoff - 2
        candidates = [
            p for p in papers
            if _parse_year(p.get("published_date")) is not None
            and _parse_year(p.get("published_date")) >= relaxed_cutoff
        ]
        candidates.sort(
            key=lambda p: (_parse_year(p.get("published_date")) or 0, p.get("overall_score", 0.0)),
            reverse=True,
        )
        # 合并并去重，近年论文排在前面
        seen_ids = {id(p) for p in result}
        for p in candidates:
            if id(p) not in seen_ids:
                result.append(p)
                seen_ids.add(id(p))
        if result:
            return result

        logger.warning("strict 模式近 %d 年无论文，返回全部候选（按年份降序）", recent_years)
        fallback = [p for p in papers if _parse_year(p.get("published_date")) is not None]
        fallback.sort(
            key=lambda p: (_parse_year(p.get("published_date")) or 0, p.get("overall_score", 0.0)),
            reverse=True,
        )
        return fallback

    # 非严格模式：逐步放宽，直到满足最低数量阈值
    result: list[dict[str, Any]] = []
    for extra in range(0, 5):
        relaxed_cutoff = cutoff - extra
        candidates = [
            p for p in papers
            if _parse_year(p.get("published_date")) is not None
            and _parse_year(p.get("published_date")) >= relaxed_cutoff
        ]
        candidates.sort(
            key=lambda p: (_parse_year(p.get("published_date")) or 0, p.get("overall_score", 0.0)),
            reverse=True,
        )
        if len(candidates) >= max(1, int(limit * min_ratio)):
            result = candidates
            break
        if not result or len(candidates) > len(result):
            result = candidates

    return result


async def score_paper_quality(
    db: AsyncSession,
    paper: dict[str, Any],
    keywords: list[str] | None = None,
    *,
    prefer_recent: bool = False,
) -> dict[str, float]:
    """为单篇论文计算质量/推荐分数。

    Args:
        db: 数据库会话
        paper: 论文字典
        keywords: 相关性关键词
        prefer_recent: 是否使用最新优先的加权方式

    Returns:
        {"venue_score": ..., "impact_score": ..., "novelty_score": ...,
         "relevance_score": ..., "overall_score": ..., "tier": ...}
    """
    venue = paper.get("venue", "")
    tier = await get_journal_tier(db, venue)
    # 中科院分区优先生效（2026-11-15）：有分区时用"中科院X区"做等级标签，
    # 质量分取两者较高值，保证一二区论文排得靠前、卡片能直接显示分区。
    ranking = await get_venue_ranking(db, venue)
    zone = (ranking or {}).get("zone")
    if zone:
        tier = zone_tier_label(zone) or tier
    venue_score = max(score_venue_quality(tier), score_zone_quality(zone))

    cited_by_count = paper.get("cited_by_count") or 0
    impact_score = _score_impact(cited_by_count)

    novelty_score = _score_novelty(paper.get("published_date"))

    relevance_score = _score_relevance(paper, keywords or [])

    if prefer_recent:
        overall_score = _calculate_overall_score_prefer_recent(
            venue_score, impact_score, novelty_score, relevance_score
        )
    else:
        overall_score = _calculate_overall_score(
            venue_score, impact_score, novelty_score, relevance_score
        )

    return {
        "venue_score": venue_score,
        "impact_score": impact_score,
        "novelty_score": novelty_score,
        "relevance_score": relevance_score,
        "overall_score": overall_score,
        "tier": tier,
    }


async def get_recommended_papers(
    db: AsyncSession,
    user_id: UUID,
    research_direction: str | None = None,
    user_hint: str | None = None,
    limit: int = 10,
    refresh: bool = False,
    strict: bool = True,
    prefer_recent: bool = False,
    q1q2_only: bool | None = None,
    stats: dict[str, Any] | None = None,
) -> list[RecommendedPaper]:
    """获取用户的论文推荐。

    Args:
        db: 数据库会话
        user_id: 用户 ID
        research_direction: 用户研究方向
        user_hint: 用户原始请求文本，用于注入搜索查询增加个性化
        limit: 返回数量
        refresh: 是否强制刷新缓存
        strict: 是否严格只返回顶刊顶会论文
        prefer_recent: 是否优先返回最新论文（提升新颖度权重并严格过滤近 N 年）
        stats: 可选的漏斗统计输出，记录每个阶段的数量与空结果原因，
            供上层生成"是来源不可用还是筛选过严"的提示。

    Returns:
        推荐论文列表
    """
    funnel = {} if stats is None else stats
    # prefer_recent 模式需要独立缓存语义；若缓存以旧论文为主则强制刷新
    # 当次对话主题不同于默认推荐时，通用缓存不能作为候选来源或写入目标。
    # 否则下一次不同主题的提问会复用这批候选，或覆盖默认推荐页的缓存。
    use_default_cache = not _extract_user_topic(user_hint or "")
    if not refresh and use_default_cache:
        cached = await _load_cached_recommendations(db, user_id, limit=limit)
        if cached:
            if not prefer_recent:
                funnel.update(cache_hit=True, final=len(cached), empty_reason=None)
                return cached
            recent_count = sum(
                1
                for rec in cached
                if rec.published_date
                and _parse_year(rec.published_date) is not None
                and _parse_year(rec.published_date)
                >= datetime.utcnow().year - settings.recommendation_recent_years_strict
            )
            if recent_count >= max(1, int(len(cached) * settings.recommendation_recent_min_ratio)):
                funnel.update(cache_hit=True, final=len(cached), empty_reason=None)
                return cached
            logger.info("用户 %s 缓存以旧论文为主，强制刷新以获取最新推荐", user_id)
            refresh = True
    funnel.setdefault("cache_hit", False)

    # 获取用户已上传文献标题
    result = await db.execute(
        select(Document.title)
        .where(Document.user_id == user_id)
        .where(Document.title.isnot(None))
        .order_by(Document.created_at.desc())
        .limit(20)
    )
    document_titles = [row[0] for row in result.all() if row[0]]

    # 构建搜索查询（纯规则实现，零 LLM 调用）
    queries = await build_recommendation_queries(
        research_direction=research_direction,
        document_titles=document_titles,
        user_hint=user_hint or "",
    )

    # 上传文献提供长期兴趣；当次输入提供本次推荐的硬约束。
    keywords: list[str] = []
    for title in document_titles:
        keywords.extend(_extract_keywords(title, max_keywords=5))
    topic_keywords = _extract_topic_keywords(user_hint or "")
    keywords = list(dict.fromkeys([*topic_keywords, *keywords]))[:10]

    # 相关性打分不能只看中文主题词：学术搜索会把中文主题翻译成英文，
    # 返回的论文标题/摘要是英文。把生成查询里的英文词与方向核心词并入
    # 打分词表，避免"小目标检测"命中不了 "small object detection" 论文，
    # 导致候选池在最后一步被相关性阈值清零。
    scoring_keywords = _build_scoring_keywords(
        queries, keywords, research_direction
    )

    # 并发搜索，控制并发量避免触发外部 API 限流
    search_results: list[dict[str, Any]] = []
    source_statuses: list[dict[str, Any]] = []
    semaphore = asyncio.Semaphore(2)
    async def _search_one(query: str) -> list[dict[str, Any]]:
        async with semaphore:
            try:
                # 对话中的推荐也必须复用统一学术搜索，避免只走
                # OpenAlex/顶刊旧链路而错过其他已接入来源。
                result = await search_service.search_academic(
                    query,
                    limit=max(limit * 2, 10),
                    direction=research_direction,
                    only_top_venues=True,
                )
                for status in result.get("source_statuses") or []:
                    source_statuses.append({"query": query, **status})
                return result.get("papers", [])
            except Exception as exc:
                logger.warning("推荐搜索失败 query=%s: %s", query, exc)
                source_statuses.append(
                    {"query": query, "id": "search", "status": "failed", "error": str(exc)[:120]}
                )
                return []

    funnel["queries"] = list(queries)
    results = await asyncio.gather(*(_search_one(q) for q in queries))
    for papers in results:
        search_results.extend(papers)
    funnel["search_results"] = len(search_results)
    funnel["source_statuses"] = source_statuses

    # 核心期刊 Feed（beat 每日预取）置顶合并：推荐获得最新一期顶刊论文，
    # 即使通用检索返回陈旧/不足结果。去重交给下方 paper_id 逻辑。
    if research_direction:
        try:
            from app.services.journal_feed_service import get_direction_feed

            feed_papers = await get_direction_feed(research_direction, limit=limit)
            funnel["feed_papers"] = len(feed_papers or [])
            if feed_papers:
                search_results = feed_papers + search_results
                logger.info(
                    "方向 %s 期刊 Feed 合并 %d 篇入候选池",
                    research_direction,
                    len(feed_papers),
                )
        except Exception as exc:
            funnel["feed_papers"] = 0
            logger.warning("期刊 Feed 读取失败，跳过合并: %s", exc)
    else:
        funnel["feed_papers"] = 0

    # 严格模式：过滤掉非顶刊顶会论文
    if strict and research_direction and research_direction in STRICT_TOP_VENUES:
        top_venues = STRICT_TOP_VENUES[research_direction]
        search_results = [
            p for p in search_results if search_service._match_venue(p.get("venue", ""), top_venues)
        ]
    funnel["after_venue_filter"] = len(search_results)

    # 去重
    seen_ids: set[str] = set()
    unique_papers: list[dict[str, Any]] = []
    for paper in search_results:
        pid = paper.get("paper_id", "")
        if not pid or pid in seen_ids:
            continue
        seen_ids.add(pid)
        unique_papers.append(paper)
    funnel["after_dedup"] = len(unique_papers)

    # 查询已收藏 ID，过滤掉已收藏
    bookmark_result = await db.execute(
        select(PaperBookmark.paper_id).where(PaperBookmark.user_id == user_id)
    )
    bookmarked_ids = {row[0] for row in bookmark_result.all()}
    unique_papers = [p for p in unique_papers if p.get("paper_id") not in bookmarked_ids]
    funnel["after_bookmark"] = len(unique_papers)

    # 过滤掉 arXiv 预印本（推荐场景下无 venue 无引用，质量太低）
    unique_papers = [
        p for p in unique_papers
        if p.get("source") != "arxiv" and "arxiv.org" not in (p.get("url") or "")
    ]
    funnel["after_arxiv"] = len(unique_papers)

    # 方向/主题相关性二次过滤，避免外部 API 返回跑偏结果
    pre_filter_count = len(unique_papers)
    relevant_papers = await classify_paper_relevance(
        unique_papers,
        user_query=", ".join(queries),
        research_direction=research_direction,
        keywords=keywords,
        topic_keywords=topic_keywords,
    )
    expanded_match = False
    if relevant_papers:
        unique_papers = relevant_papers
        logger.info(
            "方向 %s 相关性过滤后保留 %d/%d 篇",
            research_direction,
            len(relevant_papers),
            pre_filter_count,
        )
    else:
        if research_direction:
            # 第二阶段仅放宽“细分主题必须全部命中”的条件，仍要求命中
            # 研究方向核心词或至少一个用户关键词，避免无关论文凑数。
            expanded = [
                paper
                for paper in unique_papers
                if _paper_matches_direction(
                    paper, research_direction, keywords, min_keyword_matches=1
                )
            ]
            unique_papers = expanded
            expanded_match = bool(expanded)
            logger.info(
                "方向 %s 严格过滤无结果，扩展召回保留 %d 篇",
                research_direction,
                len(expanded),
            )
        else:
            # 无研究方向时，回退结果至少命中 1 个用户关键词，避免全部放行
            fallback_papers = [
                p for p in unique_papers
                if _paper_matches_direction(p, None, keywords, min_keyword_matches=1)
            ]
            unique_papers = fallback_papers
            logger.info(
                "无研究方向，相关性过滤后无结果，回退到至少命中 1 个关键词的 %d 篇论文",
                len(fallback_papers),
            )
    funnel["after_relevance"] = len(unique_papers)

    # 一二区优先（2026-11-15 用户拍板）：合格的（中科院大类 1-2 区期刊、
    # 领域顶会）排前面；不足 limit 时用其余相关候选**补位**，而不是直接空手
    # （此前严格过滤实测 20 篇只剩 1 篇）。每篇的等级由 journal_tier 标注。
    # 分区表未导入（空表）时跳过这套逻辑。
    zone_preferred = 0
    if q1q2_only is None:
        q1q2_only = settings.recommendation_q1q2_only
    if q1q2_only and await ranking_data_available(db):
        accepted_venues = list(STRICT_TOP_VENUES.get(research_direction or "", [])) or list(
            TOP_VENUES.get(research_direction or "", [])
        )
        preferred: list[dict[str, Any]] = []
        fallback: list[dict[str, Any]] = []
        for paper in unique_papers:
            venue = paper.get("venue") or ""
            if is_q1_q2(await get_venue_ranking(db, venue)) or (
                accepted_venues and search_service._match_venue(venue, accepted_venues)
            ):
                preferred.append(paper)
            else:
                fallback.append(paper)
        zone_preferred = len(preferred)
        unique_papers = preferred + fallback
    funnel["after_zone_filter"] = len(unique_papers)
    funnel["q1q2_preferred"] = zone_preferred
    funnel["q1q2_backfilled"] = len(unique_papers) - zone_preferred

    # 时间过滤：
    #   prefer_recent=True（默认）→ strict 模式，严格锁近 2 年，不自动放宽
    #   prefer_recent=False（用户明确要经典/综述/更早文献）→ 允许逐步放宽
    if prefer_recent:
        unique_papers = _filter_recent_papers(
            unique_papers,
            recent_years=settings.recommendation_recent_years_strict,
            min_ratio=settings.recommendation_recent_min_ratio,
            limit=limit,
            strict=True,
        )
    else:
        unique_papers = _filter_recent_papers(
            unique_papers,
            recent_years=settings.recommendation_recent_years,
            min_ratio=settings.recommendation_recent_min_ratio,
            limit=limit,
            strict=False,
        )
    funnel["after_time"] = len(unique_papers)

    # 计算分数并保存到缓存
    recommended_records: list[RecommendedPaper] = []
    for paper in unique_papers:
        scores = await score_paper_quality(
            db, paper, keywords=scoring_keywords, prefer_recent=prefer_recent
        )
        # 剔除相关性明显不足的论文，避免低相关结果进入候选池；
        # 若用户未提供任何关键词，则跳过相关性阈值过滤，避免把方向基础查询的所有结果都剔除。
        # 英文检索词已并入 scoring_keywords，正常相关的英文论文能达到阈值；
        # 只有扩展召回时才放宽到 0.45。
        min_relevance = 0.45 if expanded_match else _MIN_RELEVANCE_SCORE
        if scoring_keywords and scores["relevance_score"] < min_relevance:
            logger.debug(
                "论文 '%s' 相关性分数 %.2f 低于阈值 %.2f，跳过",
                paper.get("title", "")[:50],
                scores["relevance_score"],
                _MIN_RELEVANCE_SCORE,
            )
            continue
        record = RecommendedPaper(
            user_id=user_id,
            query=", ".join(queries),
            source=paper.get("source", "unknown"),
            paper_id=paper.get("paper_id", ""),
            title=paper.get("title", ""),
            authors=paper.get("authors", ""),
            abstract=paper.get("abstract", ""),
            url=paper.get("url", ""),
            pdf_url=paper.get("pdf_url"),
            published_date=paper.get("published_date"),
            venue=paper.get("venue"),
            cited_by_count=paper.get("cited_by_count") or 0,
            relevance_score=scores["relevance_score"],
            venue_score=scores["venue_score"],
            impact_score=scores["impact_score"],
            novelty_score=scores["novelty_score"],
            overall_score=scores["overall_score"],
            journal_tier=scores["tier"],
        )
        recommended_records.append(record)

    # 最新优先模式按年份倒序为主；普通模式按"期刊等级优先 + 综合分数"降序
    # （一二区优先、其余补位，同级再比综合分）
    if prefer_recent:
        recommended_records.sort(
            key=lambda r: (
                _parse_year(r.published_date) or 0,
                _tier_priority(r.journal_tier),
                r.overall_score,
            ),
            reverse=True,
        )
    else:
        recommended_records.sort(
            key=lambda r: (_tier_priority(r.journal_tier), r.overall_score),
            reverse=True,
        )

    funnel["after_scoring"] = len(recommended_records)

    # 缓存池：多保存 pool_multiplier 倍的论文，供随机抽取使用
    pool_size = limit * settings.recommendation_pool_multiplier
    pool_records = recommended_records[:pool_size]

    # 空结果不写入缓存，避免 24 小时内反复返回空
    if not pool_records:
        funnel["final"] = 0
        real_statuses = [
            status.get("status")
            for status in source_statuses
            if status.get("status") in {"searched", "failed"}
        ]
        if not funnel.get("search_results") and not funnel.get("feed_papers"):
            funnel["empty_reason"] = (
                "sources_unavailable"
                if real_statuses and all(status == "failed" for status in real_statuses)
                else "no_candidates"
            )
        elif funnel.get("after_dedup") == 0:
            funnel["empty_reason"] = "no_candidates"
        elif funnel.get("after_bookmark") == 0:
            funnel["empty_reason"] = "all_bookmarked"
        elif funnel.get("after_arxiv") == 0:
            funnel["empty_reason"] = "no_candidates"
        elif funnel.get("after_venue_filter") == 0:
            funnel["empty_reason"] = "venue_filter"
        elif (
            q1q2_only
            and funnel.get("after_relevance")
            and funnel.get("after_zone_filter") == 0
        ):
            funnel["empty_reason"] = "no_q1q2"
        elif funnel.get("after_relevance") == 0:
            funnel["empty_reason"] = "relevance_filter"
        elif funnel.get("after_time") == 0:
            funnel["empty_reason"] = "time_filter"
        else:
            funnel["empty_reason"] = "relevance_threshold"
        logger.info(
            "用户 %s 推荐结果为空，不写入缓存（reason=%s, funnel=%s）",
            user_id,
            funnel.get("empty_reason"),
            {
                k: funnel.get(k)
                for k in (
                    "search_results",
                    "feed_papers",
                    "after_venue_filter",
                    "after_dedup",
                    "after_bookmark",
                    "after_arxiv",
                    "after_relevance",
                    "after_time",
                    "after_scoring",
                )
            },
        )
        return []

    if use_default_cache:
        # 默认推荐页缓存完整候选池；带用户主题的对话推荐保持一次一主题的隔离。
        await db.execute(delete(RecommendedPaper).where(RecommendedPaper.user_id == user_id))
        for record in pool_records:
            db.add(record)
        await db.commit()

    funnel["final"] = len(pool_records)
    funnel["empty_reason"] = None
    logger.info(
        "为用户 %s 生成 %d 条推荐 pool，本次返回 %d 条 (direction=%s, prefer_recent=%s)",
        user_id,
        len(pool_records),
        limit,
        research_direction,
        prefer_recent,
    )
    # 返回排序最高的论文，避免同一主题的推荐每次顺序和内容都随机变化。
    return pool_records[:limit]


async def _load_cached_recommendations(
    db: AsyncSession,
    user_id: UUID,
    limit: int = 10,
) -> list[RecommendedPaper]:
    """加载最近 24 小时内生成的推荐缓存池，随机抽取 limit 篇。

    每次从候选池中随机抽取，保证同一批候选论文能以不同顺序/子集展示。
    """
    from datetime import timedelta

    cutoff = datetime.utcnow() - timedelta(hours=24)
    # 取候选池（比 limit 多），稍后随机抽取
    pool_limit = limit * settings.recommendation_pool_multiplier
    result = await db.execute(
        select(RecommendedPaper)
        .where(RecommendedPaper.user_id == user_id)
        .where(RecommendedPaper.created_at >= cutoff)
        .order_by(RecommendedPaper.overall_score.desc())
        .limit(pool_limit)
    )
    pool = list(result.scalars().all())
    return pool[:limit]


def _random_sample_from_pool(
    pool: list[RecommendedPaper],
    limit: int,
    *,
    prefer_recent: bool = False,
) -> list[RecommendedPaper]:
    """从候选池按分层随机策略抽取 limit 篇论文。

    策略：
    1. 按年份分组：近 3 年 / 3~5 年 / 更早
    2. 每组内随机打乱
    3. 轮询抽取（近年优先），凑满 limit 篇
    这样每次返回结果不同，但整体仍偏向近年高质量论文。
    """
    import random

    current_year = datetime.utcnow().year
    strict_cutoff = current_year - settings.recommendation_recent_years_strict
    mid_cutoff = current_year - settings.recommendation_recent_years

    groups: dict[str, list[RecommendedPaper]] = {
        "近3年": [],
        "近5年": [],
        "较早": [],
    }
    for rec in pool:
        year = _parse_year(rec.published_date) or 0
        if year >= strict_cutoff:
            groups["近3年"].append(rec)
        elif year >= mid_cutoff:
            groups["近5年"].append(rec)
        else:
            groups["较早"].append(rec)

    # 组内随机打乱
    for group in groups.values():
        random.shuffle(group)

    # 轮询抽取
    result: list[RecommendedPaper] = []
    tier_order = ["近3年", "近5年", "较早"]
    while len(result) < limit and any(groups[t] for t in tier_order):
        for tier in tier_order:
            if groups[tier] and len(result) < limit:
                result.append(groups[tier].pop(0))

    return result


async def get_paper_quality_report(
    db: AsyncSession,
    paper: dict[str, Any],
    keywords: list[str] | None = None,
) -> dict[str, Any]:
    """生成单篇论文质量分析报告。

    Args:
        db: 数据库会话
        paper: 论文字典，需包含 title/venue/cited_by_count/published_date 等
        keywords: 可选的关键词列表，用于相关性打分

    Returns:
        包含分数、等级、解释的报告字典
    """
    scores = await score_paper_quality(db, paper, keywords=keywords)

    overall_score = scores["overall_score"]
    level = "优秀"
    if overall_score < 0.6:
        level = "一般"
    elif overall_score < 0.8:
        level = "良好"

    tier = scores["tier"]

    explanations = []
    if tier:
        explanations.append(f"期刊/会议等级为 {tier}， venue 质量得分 {scores['venue_score']:.2f}")
    else:
        explanations.append(f"未能识别期刊/会议等级， venue 质量得分 {scores['venue_score']:.2f}")

    cited_by_count = paper.get("cited_by_count") or 0
    explanations.append(f"被引 {cited_by_count} 次，影响力得分 {scores['impact_score']:.2f}")

    year = _parse_year(paper.get("published_date"))
    if year:
        explanations.append(f"发表于 {year} 年，新颖度得分 {scores['novelty_score']:.2f}")
    else:
        explanations.append(f"发表时间未知，新颖度得分 {scores['novelty_score']:.2f}")

    explanations.append(f"与关注主题的相关性得分 {scores['relevance_score']:.2f}")

    return {
        "paper": paper,
        "scores": scores,
        "level": level,
        "explanations": explanations,
    }
