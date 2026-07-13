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
from app.constants import TOP_VENUES
from app.models.bookmark import PaperBookmark
from app.models.document import Document
from app.models.recommendation import RecommendedPaper
from app.services import search_service
from app.services.journal_service import get_journal_tier, score_venue_quality
from app.services.stop_words import get_common_stop_words

logger = logging.getLogger(__name__)
settings = get_settings()

# 通用停用词，用于从标题提取关键词
_STOP_WORDS = get_common_stop_words()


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

    base = _DIRECTION_BASE_QUERY.get(research_direction, "machine learning")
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
    hint = (user_hint or "").strip()
    if hint and hint.lower() not in seen:
        queries.append(hint)

    # 兜底：确保至少有一个查询
    if not queries:
        queries.append("machine learning")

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
    return [
        p
        for p in papers
        if _paper_matches_direction(p, research_direction, keywords, min_keyword_matches=2)
    ]


def _parse_year(published_date: str | None) -> int | None:
    """从 published_date 字符串解析年份。"""
    if not published_date:
        return None
    match = re.search(r"\d{4}", str(published_date))
    if match:
        return int(match.group(0))
    return None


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
    venue_score = score_venue_quality(tier)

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
    strict: bool = False,
    prefer_recent: bool = False,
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

    Returns:
        推荐论文列表
    """
    # prefer_recent 模式需要独立缓存语义；若缓存以旧论文为主则强制刷新
    if not refresh:
        cached = await _load_cached_recommendations(db, user_id, limit=limit)
        if cached:
            if not prefer_recent:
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
                return cached
            logger.info("用户 %s 缓存以旧论文为主，强制刷新以获取最新推荐", user_id)
            refresh = True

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

    # 提取关键词用于相关性打分
    keywords: list[str] = []
    for title in document_titles:
        keywords.extend(_extract_keywords(title, max_keywords=5))
    keywords = list(dict.fromkeys(keywords))[:10]

    # 并发搜索，控制并发量避免触发外部 API 限流
    search_results: list[dict[str, Any]] = []
    semaphore = asyncio.Semaphore(2)
    # 年份下限：只搜近 N 年，从根源避免老论文进入候选池
    from_year = datetime.utcnow().year - settings.recommendation_search_from_years

    async def _search_one(query: str) -> list[dict[str, Any]]:
        async with semaphore:
            try:
                if research_direction and research_direction in TOP_VENUES:
                    result = await search_service.search_top_papers(
                        query,
                        research_direction,
                        limit=limit,
                        prefer_recent=prefer_recent,
                        from_publication_year=from_year,
                    )
                else:
                    result = await search_service.search_papers(
                        query,
                        limit=limit,
                        prefer_recent=prefer_recent,
                        from_publication_year=from_year,
                    )
                return result.get("papers", [])
            except Exception as exc:
                logger.warning("推荐搜索失败 query=%s: %s", query, exc)
                return []

    results = await asyncio.gather(*(_search_one(q) for q in queries))
    for papers in results:
        search_results.extend(papers)

    # 严格模式：过滤掉非顶刊顶会论文
    if strict and research_direction and research_direction in TOP_VENUES:
        top_venues = TOP_VENUES[research_direction]
        search_results = [
            p for p in search_results if search_service._match_venue(p.get("venue", ""), top_venues)
        ]

    # 去重
    seen_ids: set[str] = set()
    unique_papers: list[dict[str, Any]] = []
    for paper in search_results:
        pid = paper.get("paper_id", "")
        if not pid or pid in seen_ids:
            continue
        seen_ids.add(pid)
        unique_papers.append(paper)

    # 查询已收藏 ID，过滤掉已收藏
    bookmark_result = await db.execute(
        select(PaperBookmark.paper_id).where(PaperBookmark.user_id == user_id)
    )
    bookmarked_ids = {row[0] for row in bookmark_result.all()}
    unique_papers = [p for p in unique_papers if p.get("paper_id") not in bookmarked_ids]

    # 过滤掉 arXiv 预印本（推荐场景下无 venue 无引用，质量太低）
    unique_papers = [
        p for p in unique_papers
        if p.get("source") != "arxiv" and "arxiv.org" not in (p.get("url") or "")
    ]

    # 方向/主题相关性二次过滤，避免外部 API 返回跑偏结果
    pre_filter_count = len(unique_papers)
    relevant_papers = await classify_paper_relevance(
        unique_papers,
        user_query=", ".join(queries),
        research_direction=research_direction,
        keywords=keywords,
    )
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
            # 用户已明确指定研究方向，过滤后无结果应保持空，不回退到未过滤结果
            unique_papers = []
            logger.info(
                "方向 %s 相关性过滤后无匹配论文，返回空结果",
                research_direction,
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

    # 计算分数并保存到缓存
    recommended_records: list[RecommendedPaper] = []
    for paper in unique_papers:
        scores = await score_paper_quality(
            db, paper, keywords=keywords, prefer_recent=prefer_recent
        )
        # 剔除相关性明显不足的论文，避免低相关结果进入候选池；
        # 若用户未提供任何关键词，则跳过相关性阈值过滤，避免把方向基础查询的所有结果都剔除
        if keywords and scores["relevance_score"] < _MIN_RELEVANCE_SCORE:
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

    # 最新优先模式按年份倒序为主；普通模式按综合分数降序
    if prefer_recent:
        recommended_records.sort(
            key=lambda r: (_parse_year(r.published_date) or 0, r.overall_score),
            reverse=True,
        )
    else:
        recommended_records.sort(key=lambda r: r.overall_score, reverse=True)

    # 缓存池：多保存 pool_multiplier 倍的论文，供随机抽取使用
    pool_size = limit * settings.recommendation_pool_multiplier
    pool_records = recommended_records[:pool_size]

    # 空结果不写入缓存，避免 24 小时内反复返回空
    if not pool_records:
        logger.info("用户 %s 推荐结果为空，不写入缓存", user_id)
        return []

    # 写入缓存（先清空旧记录，保存完整候选池）
    await db.execute(delete(RecommendedPaper).where(RecommendedPaper.user_id == user_id))
    for record in pool_records:
        db.add(record)
    await db.commit()

    logger.info(
        "为用户 %s 生成 %d 条推荐 pool，本次返回 %d 条 (direction=%s, prefer_recent=%s)",
        user_id,
        len(pool_records),
        limit,
        research_direction,
        prefer_recent,
    )
    # 本次从候选池随机取 limit 篇返回
    return _random_sample_from_pool(pool_records, limit, prefer_recent=prefer_recent)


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
    if not pool:
        return []
    return _random_sample_from_pool(pool, limit)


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
