"""学术搜索服务：对接 OpenAlex、arXiv 与导航驱动的公开学术来源。"""

import asyncio
import hashlib
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote_plus
from uuid import UUID

import httpx

from app.config import get_settings
from app.constants import STRICT_TOP_VENUES, TOP_VENUES, VENUE_ALIASES
from app.services.academic_sources import (  # noqa: F401 — 历史导入路径兼容
# noqa: F401 — 历史导入路径兼容
ARXIV_API_URL,
CROSSREF_API_URL,
PUBMED_EFETCH_URL,
PUBMED_ESEARCH_URL,
SEMANTIC_SCHOLAR_API_URL,
SearchApiError,
_clean_crossref_text,
_doi_resolver_url,
_extract_retry_after,
_fetch_with_retry,
_location_landing_url,
_normalize_doi,
_parse_arxiv_xml,
_parse_pubmed_xml,
_preferred_semantic_scholar_url,
effective_semantic_scholar_key,
search_arxiv,
search_crossref,
search_pubmed,
search_semantic_scholar,
)
from app.services.browser_academic_search_service import (
    browser_source_label,
    browser_source_ready,
    search_browser_source,
)
from app.services.cache_service import build_search_cache_key, get_search_cache
from app.services.external_auth_service import mark_expired_standalone
from app.services.http_client import get_async_client
from app.services.source_throttle import get_source_throttle
from app.services.stop_words import get_common_stop_words

logger = logging.getLogger(__name__)
settings = get_settings()

# 通用停用词
_STOP_WORDS = get_common_stop_words()

# 中文提问套话片段：只由这些字构成的窗口不进缓存 key
# （"哪些/相比/讲讲/区别"等表述差异会让同一主题的缓存无法命中）。
_CHINESE_FUNCTION_WORDS = frozenset(
    {
        "哪些", "哪几", "哪篇", "哪点", "如何", "怎么", "怎样", "为什", "什么",
        "相比", "比较", "区别", "差异", "不同", "讲讲", "说说", "介绍",
        "一下", "可以", "能否", "是否", "请问", "帮我", "我想", "需要", "进行",
        "有哪", "有些", "多少", "几个", "这个", "那个", "这些", "那些",
    }
)

# 不调用 LLM 的常见中英文学术检索词。这里的词组既用于 API 查询，也用于
# 后续严格相关性判断；没有命中时会保留用户原始查询，而不会用宽泛方向词凑结果。
_ACADEMIC_QUERY_ALIASES: dict[str, tuple[str, ...]] = {
    "金属表面缺陷": (
        "metal surface defect detection",
        "industrial surface defect detection",
        "steel surface defect detection",
        "metal surface inspection",
    ),
    "表面缺陷": (
        "surface defect detection",
        "surface anomaly detection",
        "industrial defect detection",
        "surface defect inspection",
    ),
    "钢材缺陷": ("steel surface defect detection",),
    "缺陷检测": ("defect detection",),
    "目标检测": ("object detection",),
    "医学图像分割": ("medical image segmentation",),
    "图像分割": ("image segmentation",),
    "深度聚类": ("deep clustering",),
    "传统聚类": ("traditional clustering",),
}

# 用户指定的公开学术站点。它们没有稳定的匿名 API，因此通过站点限定的
# 公开网页检索作为最佳努力补充；任一站点失败都不会影响结构化 API 结果。
NAVIGATION_ACADEMIC_SOURCES: dict[str, dict[str, str]] = {
    "ruanmao": {"label": "学术导航", "domain": "ac.ruanmao.net", "search_url": "https://ac.ruanmao.net/", "mode": "navigation", "abstract": "no", "group": "navigation"},
    "yanweb": {"label": "科研导航", "domain": "www.yanweb.top", "search_url": "https://www.yanweb.top/", "mode": "navigation", "abstract": "no", "group": "navigation"},
    "openalex": {"label": "OpenAlex", "domain": "openalex.org", "search_url": "https://openalex.org/works?search={query}", "mode": "automatic", "abstract": "yes", "group": "global"},
    "pubmed": {"label": "PubMed", "domain": "pubmed.ncbi.nlm.nih.gov", "search_url": "https://pubmed.ncbi.nlm.nih.gov/?term={query}", "mode": "automatic", "abstract": "yes", "group": "biomedicine"},
    "x_mol": {"label": "X-MOL", "domain": "www.x-mol.com", "search_url": "https://www.x-mol.com/paper/search/q?option={query}", "mode": "verification", "abstract": "yes", "group": "china"},
    "google_scholar": {"label": "Google Scholar", "domain": "scholar.google.com", "search_url": "https://scholar.google.com/scholar?q={query}", "mode": "restricted", "abstract": "unknown", "group": "global"},
    "cnki": {"label": "中国知网", "domain": "kns.cnki.net", "search_url": "https://kns.cnki.net/kns8s/defaultresult/index?kw={query}", "mode": "restricted", "abstract": "unknown", "group": "china"},
    "wanfang": {"label": "万方数据", "domain": "www.wanfangdata.com.cn", "search_url": "https://www.wanfangdata.com.cn/search/searchList.do?searchType=all&searchWord={query}", "mode": "restricted", "abstract": "unknown", "group": "china"},
    "web_of_science": {"label": "Web of Science", "domain": "www.webofscience.com", "search_url": "https://www.webofscience.com/wos/woscc/basic-search?query={query}", "mode": "restricted", "abstract": "unknown", "group": "global"},
    "sciencedirect": {"label": "ScienceDirect", "domain": "www.sciencedirect.com", "search_url": "https://www.sciencedirect.com/search?qs={query}", "mode": "restricted", "abstract": "unknown", "group": "global"},
    "crossref": {"label": "Crossref", "domain": "search.crossref.org", "search_url": "https://search.crossref.org/?q={query}", "mode": "automatic", "abstract": "yes", "group": "global"},
}

SEARCH_MODES = {"structured", "redirect"}
ACADEMIC_TIME_RANGES = {"2y", "5y", "all"}
ACADEMIC_SEARCH_CACHE_VERSION = "v5"

# Backward-compatible alias for templates and callers added before the navigation registry.
PUBLIC_ACADEMIC_SOURCES = NAVIGATION_ACADEMIC_SOURCES


def normalize_academic_time_range(time_range: str | None) -> str:
    """Return a supported user-visible academic recommendation time range."""
    return time_range if time_range in ACADEMIC_TIME_RANGES else "2y"


def academic_from_year(time_range: str | None, *, current_year: int | None = None) -> int | None:
    """Resolve the inclusive publication-year lower bound for a time-range choice."""
    normalized = normalize_academic_time_range(time_range)
    if normalized == "all":
        return None
    year = current_year or datetime.now(UTC).year
    return year - (1 if normalized == "2y" else 4)


def _paper_publication_year(paper: dict[str, Any]) -> int | None:
    """Extract a usable four-digit publication year from a normalized paper record."""
    match = re.search(r"(?:19|20)\d{2}", str(paper.get("published_date") or ""))
    return int(match.group(0)) if match else None


def _filter_papers_by_from_year(
    papers: list[dict[str, Any]], from_year: int | None
) -> list[dict[str, Any]]:
    """Apply the recommendation time window as a hard filter when configured."""
    if from_year is None:
        return papers
    return [
        paper
        for paper in papers
        if (publication_year := _paper_publication_year(paper)) is not None
        and publication_year >= from_year
    ]


def _recommendation_sort_key(paper: dict[str, Any]) -> tuple[float, bool, bool, int, float]:
    """Favor topical, recent work while normalizing citations for publication age."""
    publication_year = _paper_publication_year(paper) or 0
    age = max(datetime.now(UTC).year - publication_year + 1, 1) if publication_year else 99
    normalized_impact = math.log1p(paper.get("cited_by_count", 0) or 0) / math.sqrt(age)
    return (
        float(paper.get("relevance_score", 0) or 0),
        # 同等相关性下，结构化 API 记录排在网页快照（weak_source）之前。
        not paper.get("weak_source"),
        paper.get("journal_tier") == "顶刊/顶会",
        publication_year,
        normalized_impact,
    )

_CONTRIBUTION_CUES = (
    "we propose",
    "we present",
    "we introduce",
    "our method",
    "our approach",
    "novel",
    "new method",
    "contribution",
)








# 高引用阈值：作为 SCI 一二区 / 高影响力论文的代理指标
HIGH_CITATION_THRESHOLD = 100

OPENALEX_API_URL = "https://api.openalex.org/works"


async def _run_source(
    source: str,
    operation: Any,
    *,
    timeout: float | None = None,
    fresh: bool = False,
    cooldown: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run one source within the shared search budget and return safe status.

    cooldown=False：不读也不写该来源的冷却标记。用于本地聚合器（SearXNG）——
    它的失败与查询词相关，冷却只会让之后本可成功的检索连坐成空结果。
    """
    started = time.perf_counter()
    cache = get_search_cache()
    cooldown_key = f"search:cooldown:{source}"
    def status(value: str, count: int = 0) -> dict[str, Any]:
        meta = NAVIGATION_ACADEMIC_SOURCES.get(source, {})
        return {
            "id": source,
            "label": meta.get("label", source.replace("_", " ").title()),
            "status": value,
            "result_count": count,
            # 源级耗时：没有它就无法区分"某个源退避白等"与"整体就是慢"。
            "elapsed_ms": max(0, int((time.perf_counter() - started) * 1000)),
        }

    # fresh=True（用户主动“重新检索”）时跳过冷却读，强制全部来源重来。
    # 这是用户显式、低频的操作，不会像自动重试那样形成风暴；失败后仍会照常
    # 写冷却标记，保护后续自动请求。
    if cooldown and not fresh and await cache.get_json(cooldown_key):
        # 命中冷却时不再 await 传入的协程：显式关闭，杜绝
        # "coroutine ... was never awaited" 警告与潜在资源泄漏。
        if asyncio.iscoroutine(operation):
            operation.close()
        return [], status("cooldown")
    try:
        # 结果预算约束整次页面检索的响应时间；单来源超时是它的上限。
        # 为重试和响应组装预留少量时间，避免一个慢来源拖住所有已完成来源。
        default_timeout = max(
            1.0,
            min(settings.search_timeout_seconds, settings.search_academic_budget_seconds) - 2,
        )
        result = await asyncio.wait_for(operation, timeout=timeout or default_timeout)
        return result, status("searched", len(result))
    except SearchApiError as exc:
        if exc.is_rate_limit:
            # 真正的 429 限流：尊重服务端 Retry-After，并以 [min, max] 上下限约束，
            # 避免 Retry-After 过小引发 429 风暴、过大又长封禁。
            ttl = min(
                max(
                    exc.retry_after or settings.search_source_cooldown_min_seconds,
                    settings.search_source_cooldown_min_seconds,
                ),
                settings.search_source_cooldown_seconds,
            )
            reason = "rate_limit"
        else:
            # 非限流（HTTP 5xx 等）：软冷却，避免一次瞬态失败长封禁。
            ttl = settings.search_source_soft_cooldown_seconds
            reason = type(exc).__name__
        if cooldown:
            await cache.set_json(cooldown_key, {"reason": reason}, ttl=int(ttl))
        logger.warning("search_source_failed source=%s error=%s: %s", source, type(exc).__name__, exc)
        return [], status("failed")
    except (TimeoutError, httpx.HTTPError) as exc:
        # 超时/网络错误多为瞬态：软冷却给上游喘息，但不再 5 分钟长封禁，
        # 一次 dblp 超时不再让所有用户 5 分钟拿不到结果。
        if cooldown:
            await cache.set_json(
                cooldown_key,
                {"reason": type(exc).__name__},
                ttl=settings.search_source_soft_cooldown_seconds,
            )
        logger.warning("search_source_failed source=%s error=%s: %s", source, type(exc).__name__, exc)
        return [], status("failed")
    except Exception as exc:
        logger.warning("search_source_failed source=%s error=%s: %s", source, type(exc).__name__, exc)
        return [], status("failed")








async def _search_openalex_multi_strategy_raw(
    keyword: str,
    limit: int = 15,
    *,
    prefer_recent: bool = False,
    from_publication_year: int | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """使用多种排序策略搜索 OpenAlex，返回结果与错误信息。

    并发执行多种排序策略，但用信号量限制最大并发数，降低触发 429 的概率。
    当 prefer_recent 为 True 时，优先使用 publication_date:desc 获取最新论文。
    当 from_publication_year 指定时，只返回该年份及之后的论文。
    """
    if prefer_recent:
        strategies = [
            "publication_date:desc",
            "relevance_score:desc",
            "cited_by_count:desc",
        ]
    else:
        strategies = [
            "relevance_score:desc",
            "cited_by_count:desc",
            "publication_date:desc",
        ]

    seen_ids: set[str] = set()
    all_papers: list[dict[str, Any]] = []
    errors: list[str] = []
    semaphore = asyncio.Semaphore(2)
    # 单策略超时：某策略命中 429 触发重试睡眠（约 6s）会被在此截断丢弃，
    # 其余策略照常返回，避免“一个慢策略拖垮整个 multi-strategy 被 _run_source
    # 的 wait_for 整体掐死 → openalex 返回 0”的级联。正常策略多在 1-3s 内完成。
    # 取 per-source 预算的一半，保证 semaphore=2 下最坏两批策略总时长 ≤ 外层 wrapper，
    # 正常策略（多 1-3s）不受影响。
    per_source_budget = max(1.0, min(settings.search_timeout_seconds, settings.search_academic_budget_seconds) - 2)
    strategy_timeout = max(3.0, per_source_budget / 2)

    async def _search_with_strategy(sort: str) -> list[dict[str, Any]]:
        async with semaphore:
            try:
                return await asyncio.wait_for(
                    search_openalex(
                        keyword,
                        limit=limit,
                        sort=sort,
                        from_publication_year=from_publication_year,
                    ),
                    timeout=strategy_timeout,
                )
            except TimeoutError:
                errors.append(f"OpenAlex 策略 {sort} 超时跳过")
                return []

    outcomes = await asyncio.gather(
        *(_search_with_strategy(sort) for sort in strategies),
        return_exceptions=True,
    )

    for outcome in outcomes:
        if isinstance(outcome, SearchApiError):
            errors.append(str(outcome))
            continue
        if isinstance(outcome, Exception):
            errors.append(f"OpenAlex 策略异常: {outcome}")
            continue
        for paper in outcome:
            pid = paper.get("paper_id", "")
            if pid and pid in seen_ids:
                continue
            if pid:
                seen_ids.add(pid)
            all_papers.append(paper)

    return all_papers, errors


async def search_openalex_multi_strategy(
    keyword: str,
    limit: int = 15,
    *,
    prefer_recent: bool = False,
    from_publication_year: int | None = None,
) -> list[dict[str, Any]]:
    """使用多种排序策略搜索 OpenAlex，仅返回结果列表（兼容 search_papers）。"""
    papers, _ = await _search_openalex_multi_strategy_raw(
        keyword, limit, prefer_recent=prefer_recent, from_publication_year=from_publication_year
    )
    return papers


def classify_paper_tier(paper: dict[str, Any], top_venues: list[str] | None = None) -> str:
    """给论文打等级标签。

    等级：
    - 顶刊/顶会：venue 匹配白名单
    - 高引用：引用数超过阈值，作为 SCI 一二区 / 高影响力代理
    - 其他：普通论文
    """
    venue = paper.get("venue", "")
    matched_venue = _match_top_venue(venue, top_venues or [])
    if matched_venue:
        paper["top_venue_match"] = matched_venue
        return "顶刊/顶会"

    paper.pop("top_venue_match", None)

    cited_by_count = paper.get("cited_by_count", 0) or 0
    if cited_by_count >= HIGH_CITATION_THRESHOLD:
        return "高引用"

    return "其他"


def rank_papers_diverse(
    papers: list[dict[str, Any]],
    keyword: str,
    limit: int = 10,
    top_venues: list[str] | None = None,
) -> list[dict[str, Any]]:
    """对论文分层并按相关性稳定排序。

    策略：
    1. 按等级分成三组：顶刊顶会 / 高引用 / 其他
    2. 组内按主题相关性、引用量、发表时间排序，避免随机结果掩盖主题匹配
    3. 轮询抽取各组，优先保证顶刊顶会和高引用论文露出
    """
    if not papers:
        return []

    # 按等级分组
    tiers: dict[str, list[dict[str, Any]]] = {"顶刊/顶会": [], "高引用": [], "其他": []}
    for paper in papers:
        tier = classify_paper_tier(paper, top_venues)
        paper["journal_tier"] = tier
        tiers.setdefault(tier, []).append(paper)

    for tier_papers in tiers.values():
        tier_papers.sort(
            key=lambda paper: (
                paper.get("relevance_score", 0),
                paper.get("cited_by_count", 0) or 0,
                paper.get("published_date", ""),
            ),
            reverse=True,
        )

    # 轮询抽取，优先高等级
    result: list[dict[str, Any]] = []
    tier_order = ["顶刊/顶会", "高引用", "其他"]
    while len(result) < limit and any(tiers[t] for t in tier_order):
        for tier in tier_order:
            if tiers[tier] and len(result) < limit:
                result.append(tiers[tier].pop(0))

    return result












# 缓存 key 专用的英文功能词（闭合词表：冠词/介词/连词/助动词/疑问词/vs）。
# 不用 _STOP_WORDS：那张通用表混了 boy/oil/sit 这类实词，且缺 of/on/in。
_CACHE_EN_FUNCTION_WORDS = frozenset(
    {
        "a", "an", "the", "of", "on", "in", "to", "is", "are", "was", "were",
        "be", "been", "being", "and", "or", "with", "for", "about", "between",
        "vs", "versus", "what", "which", "how", "why", "when", "where", "who",
    }
)

# 中文单字虚词：整块只有一个字且属虚词时丢弃（"和"/"的"不该单独进 key）。
_CHINESE_SINGLE_FUNCTION_CHARS = frozenset(
    {
        "的", "和", "与", "及", "或", "在", "是", "有", "对", "把", "被",
        "了", "吗", "呢", "就", "都", "也", "还",
    }
)


def _normalize_cache_query(query: str) -> str:
    """把自然语言提问归一化成稳定的检索词元串，用作缓存 key。

    聊天里同一主题的提问措辞各异（"YOLOv8 相比 YOLOv5 有哪些改进" /
    "讲讲 YOLOv8 和 YOLOv5 的区别"），原始字符串做 key 会导致缓存永不命中
    （实测未命中 12s vs 命中 15ms）。

    英文/型号块（yolov8、sa-fpn）整块保留并小写，只丢闭合词表里的功能词；
    中文块**整块保留，不做内部切分**——切出来的 2-4 字碎片既不成词，又会让
    "小目标检测"和"小目标"生成两份互不相干的 key；整块本身就是虚词时才丢弃。

    因此本函数**不做语义归一**："有哪些改进"与"的区别"仍会被当成不同主题，
    宁可缓存漏命中，也绝不错配结果。语义级归一由 build_academic_queries
    负责（当前为 LLM 翻译，阶段 2.2 起改为 LLM 抽取检索关键词），本函数只做
    词形层收敛。结果为空时回退原始查询。
    """
    text = query.strip().lower()
    if not text:
        return text
    tokens: list[str] = []
    for block in re.split(r"[\s,，、。？?！!：:；;（）()\[\]【】\"']+", text):
        if not block:
            continue
        if re.search(r"[a-z0-9]", block):
            # 英文/数字/型号混排块整体保留（除非整块是功能词）
            if block not in _STOP_WORDS and block not in _CACHE_EN_FUNCTION_WORDS:
                tokens.append(block)
            continue
        # 纯中文块：整块保留，不做内部切分
        if block in _CHINESE_FUNCTION_WORDS or block in _CHINESE_SINGLE_FUNCTION_CHARS:
            continue
        tokens.append(block)
    if not tokens:
        return " ".join(text.split())
    return " ".join(sorted(set(tokens)))


async def search_papers(
    keyword: str,
    limit: int = 10,
    *,
    prefer_recent: bool = False,
    from_publication_year: int | None = None,
    fresh: bool = False,
    cache_terms: list[str] | None = None,
) -> dict[str, Any]:
    """统一联网学术搜索入口。

    1. OpenAlex + Semantic Scholar 并发搜索，两路来源合并去重
    2. OpenAlex 覆盖顶刊顶会和高引用论文；Semantic Scholar 补充 venue/引用结构化数据
    3. 按等级分层排序，保证多样性

    Args:
        keyword: 搜索关键词
        limit: 返回最大数量
        prefer_recent: 是否优先获取最新的发表的论文
        from_publication_year: 年份下限（仅返回该年份及之后的论文）
        fresh: 为 True 时跳过缓存读、强制重新抓取（供“重新检索”入口）
        cache_terms: 语义缓存词（LLM 从用户原始问句抽取的实体词）。
            提供时启用二级缓存 key：词形 key 立即查（零 LLM 成本），
            未命中再查语义 key——同一主题的不同措辞（"改进" vs "区别"）
            借此命中同一份缓存。抓取成功后同时写入两级 key。

    Returns:
        包含 papers、total、arxiv_count、semantic_count、openalex_count 的搜索结果
    """
    # 候选池大小会影响后续顶刊过滤，不能让小请求的缓存截断大请求。
    # 一级（词形）key：归一化词元，同措辞重复提问零成本命中。
    cache_key = build_search_cache_key(
        (
            f"academic:{ACADEMIC_SEARCH_CACHE_VERSION}:limit{limit}:"
            f"recent{int(prefer_recent)}:{from_publication_year or 'all'}"
        ),
        _normalize_cache_query(keyword),
    )
    # 二级（语义）key：抽取词集合排序拼接，顺序无关。key 不同才能多一级查找。
    semantic_key: str | None = None
    if cache_terms:
        terms = sorted({t.strip().lower() for t in cache_terms if t.strip()})
        if terms:
            candidate = build_search_cache_key(
                (
                    f"academic:{ACADEMIC_SEARCH_CACHE_VERSION}:limit{limit}:"
                    f"recent{int(prefer_recent)}:{from_publication_year or 'all'}"
                ),
                " ".join(terms),
            )
            if candidate != cache_key:
                semantic_key = candidate

    lookup_keys = [cache_key, *(k for k in (semantic_key,) if k)]
    # fresh=True 时跳过缓存读，强制重新抓取最新结果；抓取后仍会写入缓存，
    # 让后续普通检索受益。空结果不写缓存，避免一次失败污染缓存。
    if not fresh:
        for key in lookup_keys:
            cached = await get_search_cache().get_json(key)
            if cached and isinstance(cached.get("papers"), list):
                logger.info(
                    "search_cache hit key=%s level=%s",
                    key[-40:],
                    "semantic" if key != cache_key else "lexical",
                )
                cached["source_statuses"] = [
                    {
                        "id": "cache",
                        "label": "cache",
                        "status": "cached",
                        "result_count": len(cached["papers"]),
                        "elapsed_ms": 0,
                    }
                ]
                return cached
        logger.info(
            "search_cache miss keys=%d terms=%s",
            len(lookup_keys),
            sorted({t.strip().lower() for t in (cache_terms or [])})[:3],
        )

    # Concurrent, budgeted official metadata sources. A slow source must not
    # cancel results already obtained from the others.
    per_source_budget = max(1.0, min(settings.search_timeout_seconds, settings.search_academic_budget_seconds) - 2)
    openalex_task = asyncio.ensure_future(_run_source("openalex", search_openalex_multi_strategy(
        keyword,
        limit=max(limit * 2, 20),          # 从 limit*3 降到 limit*2，由 SS 补充剩余
        prefer_recent=prefer_recent,
        from_publication_year=from_publication_year,
    ), fresh=fresh))
    # Semantic Scholar 只在配了真实 key 时启用（2026-11-20 决定：
    # 占位符 key 会走匿名限流池恒被 429，白白拖慢整页——无 key 直接跳过）。
    from app.services.academic_sources import effective_semantic_scholar_key

    if effective_semantic_scholar_key():
        ss_task = asyncio.ensure_future(
            _run_source(
                "semantic_scholar",
                search_semantic_scholar(keyword, limit=min(limit + 5, 15)),
                fresh=fresh,
                timeout=max(3.0, per_source_budget * 0.6),
            )
        )
    else:

        async def _skip_s2() -> list:
            return []

        ss_task = asyncio.ensure_future(
            _run_source("semantic_scholar", _skip_s2(), fresh=fresh, timeout=2.0)
        )
    crossref_task = asyncio.ensure_future(_run_source("crossref", search_crossref(keyword, limit=limit), fresh=fresh))

    # 页面级硬截止：即使某来源的 wait_for 因故未及时返回，整页也不会超过预算。
    # 超时后取消未完成任务，取已完成来源的结果——慢源不再拖垮整页响应。
    page_budget = max(1.0, settings.search_academic_budget_seconds)
    done, pending = await asyncio.wait(
        [openalex_task, ss_task, crossref_task],
        timeout=page_budget,
    )
    for task in pending:
        task.cancel()
    # _run_source 内部已兜底所有异常，正常不会抛；这里仍防御性取值。
    def _outcome(
        task: asyncio.Future, label: str
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if task in done and not task.cancelled():
            try:
                return task.result()  # type: ignore[no-any-return]
            except Exception as exc:  # noqa: BLE001
                logger.warning("search_source_unexpected source=%s error=%s", label, exc)
        return [], {"id": label, "label": label, "status": "failed", "result_count": 0}

    openalex_results, openalex_status = _outcome(openalex_task, "openalex")
    ss_results, ss_status = _outcome(ss_task, "semantic_scholar")
    crossref_results, crossref_status = _outcome(crossref_task, "crossref")

    # 过滤掉 arxiv 链接
    openalex_results = [p for p in openalex_results if "arxiv.org" not in (p.get("url") or "")]

    # 合并两路结果，Semantic Scholar 去掉 arXiv 预印本
    ss_results = [p for p in ss_results if "arxiv.org" not in (p.get("url") or "")]
    all_raw = openalex_results + ss_results + crossref_results

    # 在排序和截断前跨来源合并。否则同一论文会反复占用候选池，顶刊筛选
    # 可能因候选被重复记录挤占而误报为空。
    merged_papers = _merge_academic_papers(all_raw)
    query_groups = _query_terms(await build_academic_queries(keyword))
    all_papers: list[dict[str, Any]] = []
    for paper in merged_papers:
        relevance = score_paper_relevance(paper, query_groups)
        # 已能解析出主题术语时，坚持严格匹配；没有可靠的本地术语规则时
        # 才保留来源原始排序，避免未知中文查询被规则误伤。
        if query_groups and relevance <= 0:
            continue
        paper["relevance_score"] = relevance or paper.get("relevance_score", 1)
        all_papers.append(paper)

    # 构建通用顶刊顶会白名单（所有方向的并集），让顶刊顶会优先展示
    common_top_venues = set()
    for venues in TOP_VENUES.values():
        common_top_venues.update(venues)

    # 分层 + 多样性排序，传入通用顶刊顶会白名单
    ranked = rank_papers_diverse(
        all_papers, keyword, limit=limit, top_venues=list(common_top_venues)
    )

    # 摘要补全：OpenAlex/Crossref 常缺 abstract；先 DOI 批量查 Crossref，
    # 仍缺的再按标题问 Semantic Scholar（S2 本轮已失败/冷却则跳过）。
    if ranked:
        ranked = await _backfill_missing_abstracts(
            ranked,
            allow_semantic_scholar=ss_status.get("status") == "searched",
        )

    source_statuses = [openalex_status, ss_status, crossref_status]
    # 降级判定：任一来源未正常返回（failed/cooldown）即视为降级。降级结果只缓存
    # 短 TTL，来源恢复后能尽快重取新结果，杜绝“冷却恢复但缓存继续吐旧降级结果”。
    degraded = any(s["status"] != "searched" for s in source_statuses)
    result = {
        "papers": ranked,
        "total": len(ranked),
        "arxiv_count": 0,
        "semantic_count": len(ss_results),
        "openalex_count": len(openalex_results),
        "crossref_count": len(crossref_results),
        "source_statuses": source_statuses,
        "degraded": degraded,
    }
    if ranked:
        ttl = (
            settings.search_cache_degraded_ttl_seconds
            if degraded
            else settings.search_cache_ttl_seconds
        )
        cache = get_search_cache()
        await cache.set_json(cache_key, result, ttl=ttl)
        # 语义 key 同步写入：下一次换措辞的提问才能命中
        if semantic_key:
            await cache.set_json(semantic_key, result, ttl=ttl)
    return result


# ---------- OpenAlex 顶刊顶会搜索 ----------


async def search_openalex(
    keyword: str,
    limit: int = 10,
    sort: str = "relevance_score:desc",
    offset: int = 0,
    from_publication_year: int | None = None,
) -> list[dict[str, Any]]:
    """搜索 OpenAlex 论文，带 API Key 与智能重试。"""
    # 使用简单搜索语法：OpenAlex 对普通空格分隔查询解析更准确，
    # 避免 default.search:"a" AND default.search:"b" 被解析成异常条件。
    search_value = keyword.strip()

    # 构建 filter 参数：类型限制 + 可选年份范围
    # OpenAlex 不支持 from_publication_year，需使用 publication_year:YYYY-YYYY
    filter_parts = ["type:article"]
    if from_publication_year:
        current_year = datetime.utcnow().year
        filter_parts.append(f"publication_year:{from_publication_year}-{current_year}")

    params = {
        "search": search_value,
        "per-page": limit,
        "sort": sort,
        "filter": ",".join(filter_parts),
        "select": "id,doi,title,authorships,abstract_inverted_index,publication_year,"
        "primary_location,best_oa_location,open_access,cited_by_count",
        "mailto": settings.openalex_mailto,
    }
    if offset:
        params["page"] = (offset // limit) + 1
    if settings.openalex_api_key:
        params["api_key"] = settings.openalex_api_key

    try:
        client = get_async_client()
        response = await _fetch_with_retry(
            client,
            OPENALEX_API_URL,
            params=params,
            source="OpenAlex",
            # 单次 3.5s：卡死连接在源预算内失败并重试一次新连接
            request_timeout=3.5,
        )
        data = response.json()
        return _parse_openalex_results(data)
    except SearchApiError:
        raise
    except Exception as exc:
        raise SearchApiError("OpenAlex", str(exc)) from exc


def _parse_openalex_results(data: dict[str, Any]) -> list[dict[str, Any]]:
    """解析 OpenAlex API 响应。"""
    papers: list[dict[str, Any]] = []
    for item in data.get("results", []) or []:
        # 作者列表
        authors = []
        for auth in item.get("authorships", []) or []:
            if not auth:
                continue
            author_info = auth.get("author") or {}
            author_name = author_info.get("display_name")
            if author_name:
                authors.append(author_name)

        #  venue 信息
        primary_location = item.get("primary_location") or {}
        source = primary_location.get("source") or {}
        venue_name = source.get("display_name", "")

        # OpenAlex 是元数据来源，不应把用户带到它的聚合页。优先使用论文的
        # 首要落地页，其次 DOI 与开放获取落地页，最后才回退到 OpenAlex。
        oa_id = (item.get("id") or "").replace("https://openalex.org/", "")
        primary_landing_url = _location_landing_url(primary_location)
        best_oa_location = item.get("best_oa_location") or {}
        open_access_url = _location_landing_url(best_oa_location)
        doi = _normalize_doi(item.get("doi"))
        url = (
            _doi_resolver_url(doi)
            or primary_landing_url
            or open_access_url
            or (f"https://openalex.org/works/{oa_id}" if oa_id else "")
        )

        # 解析摘要（OpenAlex 使用 inverted index）
        abstract = ""
        abs_idx = item.get("abstract_inverted_index")
        if abs_idx and isinstance(abs_idx, dict):
            abstract = _reconstruct_abstract_from_inverted_index(abs_idx)

        papers.append(
            {
                "source": "openalex",
                "paper_id": oa_id,
                "title": item.get("title") or "",
                "authors": ", ".join(authors) if authors else "",
                "abstract": abstract,
                "doi": doi,
                "url": url,
                "published_date": str(item.get("publication_year") or ""),
                "venue": venue_name,
                "cited_by_count": item.get("cited_by_count", 0) or 0,
                "open_access": (item.get("open_access") or {}).get("is_oa", False),
                "open_access_url": open_access_url,
            }
        )

    return papers










def canonical_publication_url(paper: dict[str, Any]) -> str:
    """Resolve a user-facing publication URL, preferring DOI publisher landing pages."""
    doi = _normalize_doi(paper.get("doi"))
    if not doi:
        doi = _normalize_doi(paper.get("paper_id"))
    if doi:
        return _doi_resolver_url(doi)
    url = paper.get("url")
    if isinstance(url, str) and url.strip().startswith(("https://", "http://")):
        return url.strip()
    return ""


def _publication_url_priority(url: str) -> int:
    """Rank article links above metadata-aggregator record pages."""
    if not url:
        return 0
    lower = url.lower()
    if "doi.org/" in lower:
        return 100
    if any(domain in lower for domain in ("openalex.org/", "semanticscholar.org/", "dblp.org/")):
        return 10
    if "arxiv.org/" in lower:
        return 40
    if "pubmed.ncbi.nlm.nih.gov/" in lower:
        return 50
    return 70




def _reconstruct_abstract_from_inverted_index(
    inverted_index: dict[str, list[int]],
) -> str:
    """从 OpenAlex 的 inverted index 重建摘要文本。

    OpenAlex 将摘要存储为 {word: [positions]} 的形式，需要按位置重建句子。
    """
    if not isinstance(inverted_index, dict) or not inverted_index:
        return ""

    # 找到最大位置
    max_pos = 0
    for positions in inverted_index.values():
        if positions:
            max_pos = max(max_pos, max(positions))

    if max_pos == 0:
        return ""

    # 按位置填充单词
    words = [""] * (max_pos + 1)
    for word, positions in inverted_index.items():
        for pos in positions:
            words[pos] = word

    return " ".join(words)


async def _backfill_abstracts_with_semantic_scholar(
    papers: list[dict[str, Any]], limit: int = 10
) -> list[dict[str, Any]]:
    """对 OpenAlex 结果中缺失摘要的论文，使用 Semantic Scholar 按标题回填。

    仅回填前 limit 篇缺失摘要的论文；每次查询都过 Semantic Scholar 的
    来源级节流（串行 + 启动间隔），避免一次回填并发打出请求风暴。
    注意：当前没有线上调用方，保留给后续摘要补全链路复用。
    """
    api_key = effective_semantic_scholar_key()
    if not api_key:
        return papers

    to_backfill: list[tuple[int, dict[str, Any]]] = []
    for idx, paper in enumerate(papers):
        if idx >= limit:
            break
        abstract = (paper.get("abstract") or "").strip()
        if not abstract or abstract in ("null", "None"):
            to_backfill.append((idx, paper))

    if not to_backfill:
        return papers

    headers: dict[str, str] = {"x-api-key": api_key}
    client = get_async_client()

    async def _fetch_one(idx: int, paper: dict[str, Any]) -> None:
        title = paper.get("title", "").strip()
        if not title:
            return
        try:
            async with get_source_throttle("Semantic Scholar"):
                response = await client.get(
                    SEMANTIC_SCHOLAR_API_URL,
                    params={
                        "query": title,
                        "limit": 3,
                        "fields": "title,abstract",
                    },
                    headers=headers,
                )
            response.raise_for_status()
            data = response.json()
            for item in data.get("data", []):
                if item.get("title", "").strip().lower() == title.lower() and item.get("abstract"):
                    paper["abstract"] = item["abstract"]
                    break
        except Exception as exc:
            logger.debug("Semantic Scholar 回填摘要失败: %s", exc)

    await asyncio.gather(*(_fetch_one(idx, paper) for idx, paper in to_backfill))
    return papers


async def _backfill_missing_abstracts(
    papers: list[dict[str, Any]],
    *,
    allow_semantic_scholar: bool = True,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """给缺摘要的论文补摘要（批次6）：先按 DOI 批量查 Crossref，再按标题问 S2。

    只处理前 limit 篇，最多一次 Crossref 请求；任何失败都保留原样，
    不让补摘要拖垮或中断主检索。结果直接写入 paper["abstract"]。
    """
    missing = [
        paper for paper in papers[:limit]
        if not str(paper.get("abstract") or "").strip()
        or str(paper.get("abstract")).strip().lower() in ("null", "none")
    ]
    if not missing:
        return papers

    by_doi: dict[str, dict[str, Any]] = {}
    for paper in missing:
        doi = _normalize_doi(paper.get("doi") or paper.get("paper_id"))
        if doi:
            by_doi[doi.lower()] = paper

    if by_doi:
        try:
            client = get_async_client()
            response = await asyncio.wait_for(
                _fetch_with_retry(
                    client,
                    CROSSREF_API_URL,
                    params={
                        "filter": "doi:" + ",".join(sorted(by_doi)),
                        "select": "DOI,abstract",
                        "rows": len(by_doi),
                    },
                    source="Crossref",
                ),
                timeout=8.0,
            )
            for item in response.json().get("message", {}).get("items", []) or []:
                doi = (_normalize_doi(item.get("DOI")) or "").lower()
                abstract = _clean_crossref_text(item.get("abstract"))
                if doi and abstract and doi in by_doi:
                    by_doi[doi]["abstract"] = abstract
        except Exception as exc:  # noqa: BLE001 —— 补摘要失败不影响主结果
            logger.debug("Crossref 摘要回填失败: %s", exc)

    # Crossref 常有记录但出版商未存摘要；OpenAlex 的 inverted index 覆盖更全，
    # 按 DOI 批量再查一次（单请求，主检索里的 OpenAlex 超时也不影响这里）。
    remaining_doi = {
        doi: paper for doi, paper in by_doi.items()
        if not str(paper.get("abstract") or "").strip()
    }
    if remaining_doi:
        try:
            client = get_async_client()
            openalex_params: dict[str, Any] = {
                "filter": "doi:" + "|".join(sorted(remaining_doi)),
                "select": "doi,abstract_inverted_index",
                "per-page": len(remaining_doi),
                "mailto": settings.openalex_mailto,
            }
            # 补摘要也走 API Key：匿名池会被限流到几小时（实测 Retry-After 34681s）
            if settings.openalex_api_key:
                openalex_params["api_key"] = settings.openalex_api_key
            response = await asyncio.wait_for(
                _fetch_with_retry(
                    client,
                    OPENALEX_API_URL,
                    params=openalex_params,
                    source="OpenAlex",
                ),
                timeout=8.0,
            )
            for item in response.json().get("results", []) or []:
                doi = (_normalize_doi(item.get("doi")) or "").lower()
                abstract = _reconstruct_abstract_from_inverted_index(
                    item.get("abstract_inverted_index")
                )
                if doi and abstract and doi in remaining_doi:
                    remaining_doi[doi]["abstract"] = abstract
        except Exception as exc:  # noqa: BLE001
            logger.debug("OpenAlex 摘要回填失败: %s", exc)

    if allow_semantic_scholar:
        remaining = [
            paper for paper in missing
            if not str(paper.get("abstract") or "").strip()
        ]
        if remaining:
            await _backfill_abstracts_with_semantic_scholar(remaining, limit=5)
    return papers


def _venue_key(venue: str) -> str:
    """生成稳定的 venue 比较键，忽略年份、标点和论文集前缀。"""
    key = venue.casefold()
    key = re.sub(r"\b(?:19|20)\d{2}\b", " ", key)
    key = re.sub(r"\bproceedings of(?: the)?\b", " ", key)
    return re.sub(r"[^\w]+", " ", key).strip()


def _normalize_venue_name(venue: str) -> str:
    """将 OpenAlex 的 venue 变体映射为维护的标准名称。"""
    venue_key = _venue_key(venue)
    if not venue_key:
        return ""

    for alias, standard in VENUE_ALIASES.items():
        if venue_key == _venue_key(alias):
            return standard
    return venue.strip()


def _match_top_venue(venue: str, top_venues: list[str]) -> str | None:
    """返回白名单中的标准 venue；只接受可解释的精确、别名或缩写匹配。"""
    venue_key = _venue_key(venue)
    if not venue_key:
        return None

    normalized_key = _venue_key(_normalize_venue_name(venue))
    for top in top_venues:
        top_key = _venue_key(top)
        if top_key in {venue_key, normalized_key}:
            return top

        # CCF 会议等短缩写可作为独立 token 出现在 OpenAlex 的正式名称中。
        # 仅限纯缩写（CVPR、KDD 这类全大写形式）可用 token 匹配；普通单词型刊名
        # （如 Science、Nature）不走此规则，否则任何含该单词的 venue（如
        # Measurement Science and Technology）都会被误判为顶刊。
        top_alpha = re.sub(r"[^A-Za-z]", "", top)
        if (
            len(top_key) <= 10
            and top_alpha.isupper()
            and re.search(rf"(?<!\w){re.escape(top_key)}(?!\w)", venue_key)
        ):
            return top
    return None


def _match_venue(venue: str, top_venues: list[str]) -> bool:
    """判断 venue 是否匹配白名单中的任意顶刊/顶会。"""
    return _match_top_venue(venue, top_venues) is not None


_TRANSLATE_CACHE: dict[str, list[str]] = {}


async def _llm_response_text(response: Any) -> str:
    """读取 OpenAI 兼容响应的正文；推理模型可能只给 reasoning，content 为空。

    content 缺失时返回空串，调用方按"本次 LLM 失败"处理，避免 None 进入后续解析。
    """
    data = response.json()
    choices = data.get("choices") or []
    message = (choices[0] or {}).get("message") or {} if choices else {}
    content = message.get("content")
    return content if isinstance(content, str) else ""


async def _post_search_llm(payload: dict[str, Any], *, timeout: float = 6.0) -> Any:
    """轻量检索辅助 LLM 调用：默认 low 思考档位，不支持的网关自动去参重试。"""
    client = get_async_client()
    body = dict(payload)
    body.setdefault("reasoning_effort", "low")
    resp = await client.post(
        f"{settings.llm_base_url}/chat/completions",
        headers={"Authorization": f"Bearer {settings.llm_api_key}"},
        json=body,
        timeout=timeout,
    )
    if getattr(resp, "status_code", None) in (400, 404, 422) and "reasoning_effort" in body:
        retry = dict(body)
        retry.pop("reasoning_effort", None)
        resp = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json=retry,
            timeout=timeout,
        )
    resp.raise_for_status()
    return resp


async def translate_query_to_english(keyword: str) -> list[str] | None:
    """用 LLM 把中文研究主题翻译为英文学术检索短语（2~3 个变体）。

    结果按查询词缓存（进程内）；失败返回 None，调用方回退词表/原查询。
    """
    import re as _re

    key = keyword.strip().lower()
    if not key or not _re.search(r"[一-鿿]", key):
        return None  # 非中文无需翻译
    if key in _TRANSLATE_CACHE:
        return _TRANSLATE_CACHE[key]
    if not settings.llm_api_key:
        return None

    prompt = (
        "把下面的中文研究主题翻译成 2~3 个适合学术数据库检索的英文短语"
        "（使用学术界标准术语，每行一个，不要编号和解释）：\n\n"
        f"{keyword.strip()}"
    )
    try:
        from app.services.rag_service import strip_think_tags

        resp = await _post_search_llm(
            {
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": 0.0,
                "max_tokens": 300,
            },
            timeout=6.0,
        )
        content = strip_think_tags(await _llm_response_text(resp))
        queries = [
            q.strip()
            for q in content.splitlines()
            if q.strip() and _re.search(r"[a-zA-Z]{3,}", q)
        ]
        queries = [re.sub(r"^\d+[.、)\s]*", "", q).strip() for q in queries][:3]
        if not queries:
            return None
        _TRANSLATE_CACHE[key] = queries
        logger.info("中文检索词翻译 %r -> %s", keyword.strip()[:30], queries)
        return queries
    except Exception as exc:
        logger.warning("检索词翻译失败 %r: %s", keyword.strip()[:30], exc)
        return None


# 检索词抽取结果缓存（进程内，同 translate_query_to_english 的口径）
_KEYWORD_EXTRACT_CACHE: dict[str, list[str]] = {}


async def extract_search_keywords(query: str) -> list[str] | None:
    """抽取 2~3 个学术实体词用作语义缓存 key。

    优化：对纯英文/数字短查询（不含中文且词数 <= 4，如 "amdetr" / "object detection"）
    直接 0ms 本地切词，避免白等大模型 6~15 秒；仅对自然语言长句/中文问句走低思考档位 LLM。
    """
    import re as _re

    key = query.strip().lower()
    if not key:
        return None
    if key in _KEYWORD_EXTRACT_CACHE:
        return _KEYWORD_EXTRACT_CACHE[key]

    # 纯英文/数字短词直出：零 LLM 延迟
    if not _re.search(r"[一-鿿]", key):
        latin_tokens = [
            t for t in _re.findall(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", key) if t not in _STOP_WORDS and len(t) >= 2
        ]
        if 1 <= len(latin_tokens) <= 4:
            terms = list(dict.fromkeys(latin_tokens))[:3]
            _KEYWORD_EXTRACT_CACHE[key] = terms
            return terms

    if not settings.llm_api_key:
        return None

    prompt = (
        "从下面的研究问题中抽取 2~3 个学术检索核心词（模型名/方法名/数据集名/任务名等实体），"
        "每行一个，全小写，英文优先（中文专有名词可保留中文），不要整句、不要解释：\n\n"
        f"{query.strip()}"
    )
    try:
        from app.services.rag_service import strip_think_tags

        resp = await _post_search_llm(
            {
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": 0.0,
                "max_tokens": 300,
            },
            timeout=6.0,
        )
        content = strip_think_tags(await _llm_response_text(resp))
        terms: list[str] = []
        for line in content.splitlines():
            term = _re.sub(r"^[\d\s.、)·\-*]+", "", line.strip()).strip().strip(".").lower()
            # 只留"看起来像实体词"的短语：拒绝长句（>4 词）与超长行，
            # 防止模型把整句塞回来；"object detection" 这类正常术语保留
            if 2 <= len(term) <= 60 and len(term.split()) <= 4 and term not in terms:
                terms.append(term)
            if len(terms) >= 3:
                break
        if len(terms) < 1:
            return None
        _KEYWORD_EXTRACT_CACHE[key] = terms
        logger.info("检索词抽取 %r -> %s", query.strip()[:30], terms)
        return terms
    except Exception as exc:
        logger.warning("检索词抽取失败 %r: %s", query.strip()[:30], exc)
        return None


async def build_academic_queries(keyword: str) -> list[str]:
    """将中文研究主题扩展为适合学术 API 的英文短语。

    优先 LLM 翻译（自动覆盖任何中文主题）；翻译失败时回退词表；
    英文查询原样返回。
    """
    normalized = keyword.strip().lower()
    queries: list[str] = []
    translated = await translate_query_to_english(keyword)
    if translated:
        queries.extend(translated)
    if not queries:
        for chinese_term, aliases in _ACADEMIC_QUERY_ALIASES.items():
            if chinese_term in normalized:
                queries.extend(aliases)
    if not queries:
        queries.append(keyword.strip())
    return list(dict.fromkeys(query for query in queries if query))


def _query_terms(queries: list[str]) -> list[tuple[str, ...]]:
    """把每个查询短语拆成可用于标题/摘要严格匹配的英文术语组。"""
    groups: list[tuple[str, ...]] = []
    for query in queries:
        tokens = tuple(
            token
            for token in re.findall(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", query.lower())
            if token not in _STOP_WORDS and len(token) >= 3
        )
        if tokens:
            groups.append(tokens)
    return groups


_CJK_RUN_RE = re.compile(r"[一-鿿]{2,}")


def chinese_search_text(query: str) -> str:
    """取出可用于中文库直查的中文原话；非中文请求返回空串。

    中文库（X-MOL 等）对中文原词最敏感：先经 LLM 翻成英文再查，中文期刊
    基本搜不到。这里只在"中文为主"时才用原话直查，英文/中英混排仍走翻译
    后的检索式，避免把"YOLOv8 的改进"这类句子丢给中文库。
    """
    text = (query or "").strip()
    if not text:
        return ""
    cjk = len(re.findall(r"[一-鿿]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if cjk < 2 or cjk < latin:
        return ""
    return text[:80]


def _cjk_bigrams(text: str) -> set[str]:
    """连续汉字切段后取二字组，作为中文标题/摘要的相关性判据。"""
    grams: set[str] = set()
    for run in _CJK_RUN_RE.findall(text or ""):
        grams.update(run[index : index + 2] for index in range(len(run) - 1))
    return grams


def cjk_relevance_score(paper: dict[str, Any], chinese_query: str) -> int:
    """中文查询对中文论文的相关性打分（与英文术语组打分同量纲）。

    与 score_paper_relevance 的"术语组必须全部命中"不同，中文没有分词器：
    先看整句是否出现在标题里，再退到二字组覆盖率。分数刻意压在英文标题
    完全命中的档位附近，让中文原词搜到的论文能进结果，而不是被英文结果挤掉。
    """
    phrase = re.sub(r"\s+", "", chinese_query or "")
    if len(phrase) < 2:
        return 0
    title = re.sub(r"\s+", "", paper.get("title") or "")
    abstract = paper.get("abstract") or paper.get("snippet") or ""
    if phrase in title:
        return 20 + min(len(phrase), 8)
    query_grams = _cjk_bigrams(phrase)
    if not query_grams:
        return 0
    title_coverage = len(query_grams & _cjk_bigrams(title)) / len(query_grams)
    if title_coverage >= 0.75:
        return 15
    if title_coverage >= 0.5:
        return 10
    combined = _cjk_bigrams(f"{title} {abstract}")
    if len(query_grams & combined) / len(query_grams) >= 0.75:
        return 10
    return 0


def top_text_relevance(texts: list[str], query: str) -> int:
    """一组文本（本地分块/摘要）对查询的 top1 相关性分（阶段 3.2）。

    复用 score_paper_relevance 的严格打分口径：把文本当"标题+摘要"的
    伪论文打分。供"本地证据是否不足"判据使用——看 top1 分数而非命中条数
    （6 块全相关与 6 块全不相关是两种情况）。
    """
    groups = _query_terms([query])
    if not groups:
        return 0
    best = 0
    for text in texts or []:
        if not text:
            continue
        score = score_paper_relevance({"title": "", "abstract": str(text)}, groups)
        if score > best:
            best = score
    return best


_COMPACT_MODEL_SUFFIX_RE = re.compile(
    r"^([a-z0-9]{1,8})(detr|unet|yolo|bert|gpt|llm|rag|vit|sam|clip|nerf|gan|vae|gnn|cnn|rnn|lstm|former|net)$",
    re.IGNORECASE,
)


def _expand_compact_academic_query(query: str) -> str | None:
    """将无连字符的连写模型词展开为连字符变体（如 amdetr -> am-detr），解决上游倒排索引 0 召回。"""
    tokens = (query or "").strip().split()
    if not tokens or len(tokens) > 4:
        return None
    changed = False
    out: list[str] = []
    for tok in tokens:
        if "-" in tok or "_" in tok:
            out.append(tok)
            continue
        m = _COMPACT_MODEL_SUFFIX_RE.match(tok)
        if m:
            out.append(f"{m.group(1)}-{m.group(2)}")
            changed = True
        else:
            out.append(tok)
    return " ".join(out) if changed else None


def _compact_alnum(text: str) -> str:
    """去掉连字符/下划线/空格/标点，支持 amdetr <-> AM-DETR <-> AM DETR 紧凑模糊匹配。"""
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _token_in_text(token: str, raw_text: str, compact_text: str) -> bool:
    """判断单个词项是否命中原文或去符号紧凑文本。"""
    if token in raw_text:
        return True
    compact_tok = _compact_alnum(token)
    return len(compact_tok) >= 4 and compact_tok in compact_text


def score_paper_relevance(
    paper: dict[str, Any], query_groups: list[tuple[str, ...]]
) -> int:
    """按具体主题给论文打分；标题命中比摘要命中权重更高。

    同时支持紧凑去符号匹配（如 amdetr 命中 AM-DETR / AM DETR）。
    """
    if not query_groups:
        return 0
    title = (paper.get("title") or "").lower()
    # 网页快照来源没有 abstract，用 snippet 参与相关性判定，否则永远被严格过滤掉。
    abstract = (paper.get("abstract") or paper.get("snippet") or "").lower()
    combined = f"{title} {abstract}"
    compact_title = _compact_alnum(title)
    compact_abstract = _compact_alnum(abstract)
    compact_combined = f"{compact_title}{compact_abstract}"
    best_score = 0
    for group in query_groups:
        title_hits = sum(_token_in_text(token, title, compact_title) for token in group)
        abstract_hits = sum(_token_in_text(token, abstract, compact_abstract) for token in group)
        all_hits = sum(_token_in_text(token, combined, compact_combined) for token in group)
        # 必须完整命中一个具体术语组，才能进入严格结果；这能挡住泛化的目标检测论文。
        if title_hits == len(group):
            best_score = max(best_score, 20 + len(group))
        elif abstract_hits == len(group):
            best_score = max(best_score, 10 + len(group))
        elif all_hits == len(group):
            # 标题和摘要合计完整命中：保留，但排序低于单字段完整命中。
            best_score = max(best_score, 10 + title_hits)
    return best_score


def _fuzzy_relevance_score(
    paper: dict[str, Any],
    query_groups: list[tuple[str, ...]],
    chinese_query: str = "",
) -> int:
    """模糊兜底打分：仅在严格匹配 0 结果时启用，避免把搜索引擎模糊召回全过滤成 0 篇。

    支持：1) 多词部分命中（>= 50%）；2) 词干前缀/拼写近似（SequenceMatcher >= 0.78）；
    3) 中文二字组宽松覆盖（>= 35%）。分数严格低于严格匹配档位（1~8 分）。
    """
    from difflib import SequenceMatcher

    title = (paper.get("title") or "").lower()
    abstract = (paper.get("abstract") or paper.get("snippet") or "").lower()
    combined = f"{title} {abstract}"
    words = set(re.findall(r"[a-z0-9]{3,}", combined))
    compact_words = {_compact_alnum(w) for w in re.findall(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", combined)}

    best = 0
    for group in query_groups:
        if not group:
            continue
        hits = 0.0
        for token in group:
            ctok = _compact_alnum(token)
            if token in combined or (len(ctok) >= 4 and ctok in _compact_alnum(combined)):
                hits += 1.0
                continue
            # 词干前缀或拼写近似匹配（如 amdetr vs mdert / detect vs detection）
            if len(ctok) >= 4:
                best_ratio = 0.0
                for cand in compact_words:
                    if not cand or abs(len(cand) - len(ctok)) > 4:
                        continue
                    if cand.startswith(ctok[:5]) or ctok.startswith(cand[:5]):
                        best_ratio = max(best_ratio, 0.85)
                        break
                    r = SequenceMatcher(None, ctok, cand).ratio()
                    if r > best_ratio:
                        best_ratio = r
                if best_ratio >= 0.78:
                    hits += 0.8
                elif len(token) >= 5 and any(w.startswith(token[:5]) for w in words):
                    hits += 0.6
        coverage = hits / len(group)
        if coverage >= 0.5:
            best = max(best, max(2, int(round(coverage * 8))))

    if best == 0 and chinese_query:
        phrase = re.sub(r"\s+", "", chinese_query)
        q_grams = _cjk_bigrams(phrase)
        if q_grams:
            cov = len(q_grams & _cjk_bigrams(combined)) / len(q_grams)
            if cov >= 0.35:
                best = max(2, int(round(cov * 8)))
    return best


def add_paper_insight(paper: dict[str, Any]) -> None:
    """从原始摘要提取论文自述的贡献句，不调用 LLM，也不杜撰创新点。"""
    abstract = " ".join((paper.get("abstract") or "").split())
    if not abstract:
        paper["insight"] = "摘要缺失，暂无法从原文提取文章要点。"
        return
    sentences = re.split(r"(?<=[.!?。！？])\s+", abstract)
    insight = next(
        (sentence for sentence in sentences if any(cue in sentence.lower() for cue in _CONTRIBUTION_CUES)),
        sentences[0],
    )
    paper["insight"] = insight[:420]


def filter_papers_by_keywords(
    papers: list[dict[str, Any]],
    keyword: str,
    min_match_count: int = 1,
) -> list[dict[str, Any]]:
    """按关键词匹配过滤论文，剔除明显不相关的结果。

    Args:
        papers: 待过滤论文列表
        keyword: 原始搜索关键词
        min_match_count: 标题或摘要中至少命中几个关键词

    Returns:
        过滤后的论文列表
    """
    import re

    # 提取有意义的关键词：长度 >=2 的中英文词，忽略常见停用词
    tokens = re.findall(r"[a-zA-Z0-9]+(?:[-_][a-zA-Z0-9]+)*|[一-鿿]{2,}", keyword.lower())
    keywords = [t for t in tokens if t not in _STOP_WORDS]
    if not keywords:
        # 没有可过滤关键词时原样返回
        return papers

    filtered = []
    for paper in papers:
        title = (paper.get("title") or "").lower()
        abstract = (paper.get("abstract") or "").lower()
        text = title + " " + abstract
        match_count = sum(1 for kw in keywords if kw in text)
        if match_count >= min_match_count:
            filtered.append(paper)

    return filtered


def filter_top_venues(papers: list[dict[str, Any]], direction: str) -> list[dict[str, Any]]:
    """按方向白名单过滤顶刊顶会论文。

    Args:
        papers: OpenAlex 搜索结果
        direction: 研究方向标识

    Returns:
        过滤后的论文列表，每个论文增加 journal_tier 字段
    """
    top_venues = TOP_VENUES.get(direction, [])
    if not top_venues:
        logger.warning("方向 %s 没有配置顶刊顶会白名单", direction)
        return []

    filtered: list[dict[str, Any]] = []
    for paper in papers:
        venue = paper.get("venue", "")
        if _match_venue(venue, top_venues):
            # 标记期刊等级
            paper["journal_tier"] = "顶刊/顶会"
            filtered.append(paper)

    return filtered


def _get_fallback_papers(
    all_papers: list[dict[str, Any]],
    filtered: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    """当白名单过滤结果不足时，按 OpenAlex 原始搜索相关性补充。

    优先保证结果与查询主题相关，而不是单纯按引用数排序。
    """
    if len(filtered) >= limit:
        # 确保所有已过滤的论文都有 journal_tier
        for paper in filtered:
            if "journal_tier" not in paper:
                paper["journal_tier"] = "顶刊/顶会"
        return filtered[:limit]

    # 取已过滤的 paper_id 集合
    filtered_ids = {p.get("paper_id") for p in filtered}

    # 从原始结果中排除已过滤的，按引用数降序补充
    remaining = [p for p in all_papers if p.get("paper_id") not in filtered_ids]
    remaining.sort(key=lambda p: p.get("cited_by_count", 0), reverse=True)

    # 补充到 limit
    needed = limit - len(filtered)
    for paper in remaining[:needed]:
        paper["journal_tier"] = "高引用"
        filtered.append(paper)

    return filtered


async def search_top_papers(
    keyword: str,
    direction: str,
    limit: int = 10,
    *,
    prefer_recent: bool = False,
    from_publication_year: int | None = None,
) -> dict[str, Any]:
    """顶刊顶会搜索入口。

    1. 优先读取 Redis 缓存
    2. 以 OpenAlex 多策略搜索为主源
    3. OpenAlex 无结果时 fallback 到 Semantic Scholar / arXiv
    4. 按研究方向白名单优先推荐顶刊顶会，补充高引用论文并保证多样性

    Args:
        keyword: 搜索关键词
        direction: 研究方向（如 object_detection）
        limit: 返回最大数量
        prefer_recent: 是否优先获取最新发表的论文
        from_publication_year: 年份下限（仅返回该年份及之后的论文）

    Returns:
        包含 papers、total、filtered_count 的搜索结果
    """
    top_venues = TOP_VENUES.get(direction, [])
    cache = get_search_cache()
    cache_key = _top_search_cache_key(
        direction, keyword, limit, prefer_recent=prefer_recent, from_year=from_publication_year
    )

    cached = await cache.get_json(cache_key)
    if cached:
        cached["cached"] = True
        return cached

    all_papers: list[dict[str, Any]] = []
    warnings: list[str] = []

    # 具体主题优先使用可识别的英文学术短语；方向不替代用户的主题词。
    academic_query = (await build_academic_queries(keyword))[0]

    # 1. OpenAlex 是唯一的结构化论文 API 来源。
    try:
        oa_papers, oa_errors = await _search_openalex_multi_strategy_raw(
            academic_query,
            limit=max(limit * 3, 30),
            prefer_recent=prefer_recent,
            from_publication_year=from_publication_year,
        )
        all_papers.extend(oa_papers)
        warnings.extend(oa_errors)
    except Exception as exc:
        warnings.append(f"OpenAlex 搜索失败: {exc}")

    # 去重
    seen_ids: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for paper in all_papers:
        pid = paper.get("paper_id", "")
        if pid and pid in seen_ids:
            continue
        if pid:
            seen_ids.add(pid)
        deduped.append(paper)
    all_papers = deduped

    # 2. fallback：仍无结果时尝试通用 OpenAlex 搜索。
    if not all_papers:
        try:
            general = await search_papers(keyword, limit=max(limit, 15))
            all_papers.extend(general.get("papers", []))
        except Exception as exc:
            warnings.append(f"通用搜索失败: {exc}")

    if not all_papers:
        return {
            "papers": [],
            "total": 0,
            "filtered_count": 0,
            "direction": direction,
            "error": "；".join(warnings) if warnings else "未找到相关论文",
        }

    # 关键词相关性过滤
    query_groups = _query_terms(await build_academic_queries(keyword))
    filtered_papers = []
    for paper in all_papers:
        paper["relevance_score"] = score_paper_relevance(paper, query_groups)
        if paper["relevance_score"] > 0:
            add_paper_insight(paper)
            filtered_papers.append(paper)
    # 如果过滤后为空，回退到原始结果
    if not filtered_papers and all_papers:
        logger.debug("顶刊顶会搜索关键词过滤后为空，回退到原始搜索结果")
        return {
            "papers": [],
            "total": 0,
            "filtered_count": 0,
            "direction": direction,
            "error": "未找到同时匹配具体主题与当前研究方向的论文，请尝试更具体的中英文关键词。",
            "warnings": warnings,
        }

    # 使用统一分层排序，传入方向白名单
    result_papers = rank_papers_diverse(
        filtered_papers, keyword, limit=limit, top_venues=top_venues
    )

    filtered_count = sum(1 for p in result_papers if p.get("journal_tier") == "顶刊/顶会")

    result: dict[str, Any] = {
        "papers": result_papers,
        "total": len(result_papers),
        "filtered_count": filtered_count,
        "direction": direction,
        "query_used": academic_query,
    }
    if warnings:
        result["warnings"] = warnings

    if result_papers:
        await cache.set_json(cache_key, result)

    return result


def _top_search_cache_key(
    direction: str,
    keyword: str,
    limit: int,
    *,
    prefer_recent: bool = False,
    from_year: int | None = None,
) -> str:
    """生成顶刊顶会搜索缓存 key。"""
    normalized = keyword.lower().strip()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]
    recent_flag = ":recent" if prefer_recent else ""
    year_flag = f":from{from_year}" if from_year else ""
    return f"search:top:v2:{direction}:{limit}{recent_flag}{year_flag}:{digest}"

BING_API_URL = "https://api.bing.microsoft.com/v7.0/search"

# SearXNG 应答等待上限：HTTP 超时与外层 wait_for 共用同一个值，避免两处各写一个
# 数字后慢慢对不上。它必须大于 searxng-settings.yml 的 outgoing.max_request_timeout
# （聚合器最慢的应答时间），否则会出现「已搜到、送达前被应用放弃」。
SEARXNG_TIMEOUT_SECONDS = 8.0


async def search_searxng(
    query: str, limit: int = 5, time_range: str | None = None
) -> list[dict[str, Any]]:
    """查询自建 SearXNG；连接、超时与响应格式异常原样抛出，由调用方决定如何降级。

    此前异常在这里被吞成空列表，上层会把「搜索引擎故障」记成「搜过了、0 条」。
    """
    # 普通网页检索只使用 general。science 会触发 PubMed 等学术引擎，
    # 既与本函数的用途不符，也会让普通问答受这些引擎的限流影响。
    params = {"q": query, "format": "json", "categories": "general"}
    if time_range:
        # SearXNG 时间过滤：day / month / year
        params["time_range"] = time_range
    client = get_async_client()
    resp = await client.get(
        "http://searxng:8080/search", params=params, timeout=SEARXNG_TIMEOUT_SECONDS
    )
    resp.raise_for_status()
    data = resp.json()
    results = []
    for item in data.get("results", [])[:limit]:
        results.append({
            "source": "searxng",
            "paper_id": hashlib.sha256((item.get("url") or "").encode()).hexdigest()[:32],
            "title": item.get("title", ""),
            "authors": "",
            # 通用网页结果在 RAG 中读取 snippet；此前写入 abstract 会导致
            # AI 虽拿到链接，却拿不到可用的网页摘要。
            "snippet": (item.get("content") or item.get("snippet", ""))[:500],
            "url": item.get("url", ""),
            "published_at": item.get("publishedDate") or item.get("pubdate", ""),
        })
    return results


async def search_web_general(
    query: str,
    limit: int = 5,
    time_range: str | None = None,
    *,
    source_statuses: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """通用网页检索（自建 SearXNG 聚合必应 / 搜狗 / 360 等），返回标题 + 摘要 + 链接。

    source_statuses：可选出参，带出各来源状态（searched / failed / cached），供页面
    区分「搜索引擎故障」与「确实没有结果」；约定同 retrieve_context 的 retrieval_status。
    """
    # 时间过滤会影响结果集，缓存 key 必须区分
    cache_key = build_search_cache_key("web", f"{time_range or 'all'}:{query}")
    cache = get_search_cache()
    cached = await cache.get_json(cache_key)
    if cached and isinstance(cached.get("results"), list):
        logger.info("web_search_cache_hit query=%r", query[:80])
        results = cached["results"][:limit]
        if source_statuses is not None:
            source_statuses.append(
                {
                    "id": "cache",
                    "label": "cache",
                    "status": "cached",
                    "result_count": len(results),
                    "elapsed_ms": 0,
                }
            )
        return results

    # SearXNG 是本地聚合器，不是需要限流保护的外部 API：一次超时往往只与这个词命中的
    # 慢引擎有关，按来源冷却（默认 120s）会让之后本可成功的检索直接变成空结果。
    searx_results, searx_status = await _run_source(
        "searxng",
        search_searxng(query, limit=limit, time_range=time_range),
        timeout=SEARXNG_TIMEOUT_SECONDS,
        cooldown=False,
    )
    if source_statuses is not None:
        source_statuses.append(searx_status)
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in searx_results:
        key = (item.get("url") or item.get("title") or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        results.append(item)
        if len(results) >= limit:
            break
    # 空结果不写缓存，避免一次失败污染缓存。
    if results:
        await cache.set_json(
            cache_key,
            {"results": results, "source_statuses": [searx_status]},
            ttl=settings.search_cache_ttl_seconds,
        )
    logger.info("web_search_complete results=%d statuses=%s", len(results), [searx_status])
    return results


def build_external_academic_links(query: str) -> list[dict[str, Any]]:
    """返回可供用户继续检索的公开学术门户链接。"""
    encoded_query = quote_plus(query.strip())
    links: list[dict[str, str]] = []
    for source_id, source in NAVIGATION_ACADEMIC_SOURCES.items():
        # 受限站点只提供正常的站内检索入口，不伪造结果或绕过登录验证。
        query_supported = "{query}" in source["search_url"]
        links.append(
            {
                "id": source_id,
                "label": source["label"],
                "url": source["search_url"].replace("{query}", encoded_query),
                "mode": source["mode"],
                "group": source["group"],
                "query_supported": query_supported,
            }
        )
    return links


def get_navigation_source_registry() -> list[dict[str, str]]:
    """Return the user-visible registry derived from the configured navigation sources."""
    return [
        {"id": source_id, **source}
        for source_id, source in NAVIGATION_ACADEMIC_SOURCES.items()
    ]


def _source_state(
    source_id: str,
    *,
    status: str,
    count: int = 0,
    label: str | None = None,
    elapsed_ms: int | None = None,
) -> dict[str, Any]:
    # 浏览器补充来源（baidu_xueshu 等）不在导航注册表里，用显式 label 兜底。
    source = NAVIGATION_ACADEMIC_SOURCES.get(source_id, {})
    return {
        "id": source_id,
        "label": label or source.get("label", source_id),
        "mode": source.get("mode", "browser"),
        "supports_abstract": source.get("abstract") == "yes",
        "status": status,
        "result_count": count,
        # None = 未参与本次检索（如 continue_in_source），前端显示"—"而不是 0ms。
        "elapsed_ms": elapsed_ms,
    }


async def _timed(operation: Any, sink: dict[str, int], key: str) -> Any:
    """给一个并行子任务计时，结果写进 sink[key]；异常照常上抛。"""
    started = time.perf_counter()
    try:
        return await operation
    finally:
        sink[key] = max(0, int((time.perf_counter() - started) * 1000))


def _match_reasons(paper: dict[str, Any], query_groups: list[list[str]]) -> list[str]:
    text = f"{paper.get('title', '')} {paper.get('abstract', '')}".lower()
    reasons = [term for group in query_groups for term in group if term.lower() in text]
    return list(dict.fromkeys(reasons))[:5]


async def _search_public_academic_source(
    source_id: str,
    query: str,
    limit: int,
) -> list[dict[str, Any]]:
    """从公开索引中检索指定学术站点，失败时静默降级。"""
    source = NAVIGATION_ACADEMIC_SOURCES[source_id]
    if source["mode"] not in {"public_index", "verification"}:
        return []
    try:
        results = await search_web_general(f"site:{source['domain']} {query}", limit=limit)
    except Exception:
        logger.exception("公开学术来源 %s 检索失败", source_id)
        return []

    papers: list[dict[str, Any]] = []
    for result in results:
        title = (result.get("title") or "").strip()
        url = result.get("url") or ""
        if not title or source["domain"] not in url:
            continue
        papers.append(
            {
                **result,
                "source": source_id,
                "source_label": source["label"],
                "paper_id": hashlib.sha256(f"{source_id}:{url}".encode()).hexdigest()[:32],
                "external_source": True,
                # 网页快照来源：只有标题和 snippet，缺少年份/期刊/引用量等元数据，
                # 可信度低于结构化 API，排序时在同等相关性下让位。
                "weak_source": True,
            }
        )
    return papers


def _paper_identity(paper: dict[str, Any]) -> str:
    """为跨来源结果生成稳定去重键，优先 DOI/论文 ID，再回退到题名作者年份。"""
    paper_id = (paper.get("paper_id") or "").strip().lower()
    if paper_id and ("10." in paper_id or paper_id.startswith("w")):
        return paper_id
    return _paper_title_identity(paper)


def _paper_title_identity(paper: dict[str, Any]) -> str:
    """使用题名、首作者和年份构造 DOI 缺失时的去重键。"""
    title = re.sub(r"\W+", "", (paper.get("title") or "").lower())
    authors_value = paper.get("authors") or ""
    if isinstance(authors_value, list):
        authors_value = ", ".join(str(a) for a in authors_value)
    elif not isinstance(authors_value, str):
        authors_value = str(authors_value)
    author = re.sub(r"\W+", "", authors_value.split(",")[0].lower())
    year_match = re.search(r"\d{4}", str(paper.get("published_date") or ""))
    return f"{title}:{author}:{year_match.group(0) if year_match else ''}"


def _merge_academic_papers(papers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 DOI/题名作者年份去重，并保留所有命中的来源。"""
    merged: dict[str, dict[str, Any]] = {}
    title_keys: dict[str, str] = {}
    for paper in papers:
        key = _paper_identity(paper)
        title_key = _paper_title_identity(paper)
        key = title_keys.get(title_key, key)
        if not key:
            continue
        if key not in merged:
            item = dict(paper)
            item["url"] = canonical_publication_url(item)
            item["sources"] = [paper.get("source", "unknown")]
            item["weak_source"] = bool(paper.get("weak_source"))
            merged[key] = item
            title_keys[title_key] = key
            continue
        current = merged[key]
        source = paper.get("source", "unknown")
        if source not in current["sources"]:
            current["sources"].append(source)
        # 任一命中来源是结构化 API 记录时，合并结果不再视为弱来源。
        current["weak_source"] = bool(current.get("weak_source")) and bool(
            paper.get("weak_source")
        )
        # 任一命中记录来自本人登录态检索（authed）即保留标记，供前端展示"你的账号"。
        if paper.get("authed"):
            current["authed"] = True
        # 优先保留有摘要、期刊、引用量的结构化记录。
        for field in ("abstract", "authors", "venue", "published_date", "doi", "impact_factor"):
            if not current.get(field) and paper.get(field):
                current[field] = paper[field]
        current_url = canonical_publication_url(current)
        candidate_url = canonical_publication_url(paper)
        if _publication_url_priority(candidate_url) > _publication_url_priority(current_url):
            current_url = candidate_url
        current["url"] = current_url
        current["cited_by_count"] = max(
            current.get("cited_by_count", 0) or 0,
            paper.get("cited_by_count", 0) or 0,
        )
    return list(merged.values())


def _filter_and_score_academic_papers(
    papers: list[dict[str, Any]],
    query_groups: list[tuple[str, ...]],
    from_year: int | None,
    chinese_query: str = "",
) -> list[dict[str, Any]]:
    """Merge, time-filter, and strictly score candidates for the final result list."""
    relevant: list[dict[str, Any]] = []
    merged_papers = _filter_papers_by_from_year(_merge_academic_papers(papers), from_year)
    for paper in merged_papers:
        relevance = score_paper_relevance(paper, query_groups)
        # 中文原词检索：英文术语组打不到中文标题，用中文重合度补一档，
        # 否则 X-MOL 里的中文论文会被全量过滤掉。中文分只加分不改门槛——
        # 翻译失败（没有英文术语组）时仍保持"不过滤"的旧降级行为。
        if relevance <= 0 and chinese_query:
            relevance = cjk_relevance_score(paper, chinese_query)
        if query_groups and relevance <= 0:
            continue
        paper["relevance_score"] = relevance or paper.get("relevance_score", 1)
        paper["match_reasons"] = _match_reasons(paper, query_groups)
        if paper.get("abstract"):
            add_paper_insight(paper)
        relevant.append(paper)

    # 严格匹配 0 命中但候选池非空时，自动启用模糊兜底（拼写近似/词干/部分词命中）
    if not relevant and merged_papers and query_groups:
        for paper in merged_papers:
            fuzzy_score = _fuzzy_relevance_score(paper, query_groups, chinese_query)
            if fuzzy_score <= 0:
                continue
            paper["relevance_score"] = fuzzy_score
            paper["match_reasons"] = ["模糊匹配"]
            if paper.get("abstract"):
                add_paper_insight(paper)
            relevant.append(paper)
    return relevant


async def _notify_progress(
    progress: Callable[[str], Awaitable[None]] | None, text: str
) -> None:
    """上报一条检索阶段（聊天工具卡实时显示）；无回调或回调异常都不影响检索。"""
    if progress is None:
        return
    try:
        await progress(text)
    except Exception:  # noqa: BLE001 —— 进度只是展示
        logger.debug("search progress callback failed", exc_info=True)


async def search_academic(
    query: str,
    limit: int = 10,
    *,
    direction: str | None = None,
    only_top_venues: bool = True,
    sources: list[str] | None = None,
    search_mode: str = "structured",
    time_range: str = "2y",
    browser_source: str | None = "x_mol",
    fresh: bool = False,
    storage_state: dict[str, Any] | None = None,
    user_id: UUID | None = None,
    progress: Callable[[str], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """统一学术搜索：返回结构化结果，或仅生成外部检索跳转入口。

    browser_source：免登录浏览器补充来源（默认 X-MOL），与结构化来源并行检索；
    结果不好时可切换（baidu_xueshu / google_scholar_mirror）后重搜。
    storage_state：用户本人 X-MOL 登录态（6a-3），注入浏览器上下文并隔离缓存；
    若带登录态仍被判定需要登录，按"登录态失效"标记并返回 auth_expired 状态。
    progress：执行进度回调（聊天工具卡实时展示）；只在有真实阶段时上报。
    """
    await _notify_progress(progress, "正在理解检索意图…")
    if search_mode not in SEARCH_MODES:
        search_mode = "structured"
    time_range = normalize_academic_time_range(time_range)
    from_year = academic_from_year(time_range)
    if search_mode == "redirect":
        academic_query = (await build_academic_queries(query))[0]
        external_links = build_external_academic_links(academic_query)
        return {
            "papers": [],
            "total": 0,
            "query_used": academic_query,
            "external_links": external_links,
            "source_statuses": [],
            "only_top_venues": False,
            "search_mode": search_mode,
            "time_range": time_range,
        }

    # 检索短语与缓存抽取词仅并发调用一次（修复此前先串行调一遍再并发调第二遍的耗时浪费）
    queries, cache_terms = await asyncio.gather(
        build_academic_queries(query),
        extract_search_keywords(query),
    )
    academic_query = queries[0]
    external_links = build_external_academic_links(academic_query)
    # 中文请求：中文库用原话直查（翻译后的英文检索式在 X-MOL 上几乎召不回
    # 中文期刊），同时把中文原话喂给相关性打分，避免中文结果被英文术语过滤掉。
    chinese_query = chinese_search_text(query)
    browser_query = chinese_query or academic_query
    await _notify_progress(progress, "检索式已生成，开始并行检索各来源…")

    selected_sources = set(NAVIGATION_ACADEMIC_SOURCES if sources is None else sources)
    selected_sources.intersection_update(NAVIGATION_ACADEMIC_SOURCES)
    selected_sources.discard("arxiv")
    # PubMed 默认关闭（领域无关后无医学方向判断；需要时按来源显式开启）
    selected_sources.discard("pubmed")
    # OpenAlex is the stable metadata baseline. Source filters only control
    # navigation-derived downstream sources, never the baseline itself.
    # 顶刊筛选需要比普通列表更大的候选池。否则顶刊记录即使已被来源返回，
    # 也可能在通用排序截断前被丢弃，最终表现为“顶刊搜索无结果”。
    candidate_limit = max(limit * 5, 50) if only_top_venues else max(limit * 2, 20)
    # 每个并行子任务单独计时：source_statuses 带上 elapsed_ms，才能分清
    # "某个源退避白等 6 秒"与"整体就是慢"（见 阶段 1.3）。
    search_timings: dict[str, int] = {}
    api_task = _timed(
        search_papers(
            academic_query,
            limit=candidate_limit,
            prefer_recent=from_year is not None,
            from_publication_year=from_year,
            fresh=fresh,
            cache_terms=cache_terms,
        ),
        search_timings,
        "openalex",
    )
    # 浏览器检索是高成本、易受页面变动影响的补充能力。X-MOL 默认活跃并与其他
    # 来源并行；换源重搜由 browser_source 参数显式控制。顶刊模式下浏览器记录
    # 缺 venue、不增加可信候选，跳过（状态标 not_needed）。
    browser_active = bool(browser_source) and not only_top_venues and browser_source_ready(browser_source)
    browser_cache_scope = (
        f"u:{user_id}" if storage_state and user_id else ("bound" if storage_state else "anon")
    )
    # 网页快照旁路已按 阶段 2.3 移除：自动抓 title+snippet 快照贡献极小、
    # 字段还弱（标 weak_source），却占用页预算；结构化来源 + 浏览器适配器已覆盖。
    # _search_public_academic_source 保留（有独立单测），供后续手动入口复用。
    # PubMed 走官方 E-utilities 结构化 API，仅医学方向启用。
    structured_source_tasks: list[tuple[str, Any]] = []
    if "pubmed" in selected_sources:
        structured_source_tasks.append(
            (
                "pubmed",
                _run_source(
                    "pubmed",
                    search_pubmed(academic_query, limit=max(limit, 10), from_year=from_year),
                    fresh=fresh,
                ),
            )
        )
    browser_task = (
        asyncio.ensure_future(
            _timed(
                asyncio.wait_for(
                    search_browser_source(
                        browser_source or "",
                        browser_query,
                        limit=min(limit, 8),
                        fresh=fresh,
                        storage_state=storage_state,
                        cache_scope=browser_cache_scope,
                    ),
                    timeout=settings.academic_browser_timeout_seconds + 2,
                ),
                search_timings,
                browser_source or "",
            )
        )
        if browser_active
        else None
    )
    gather_args: list[Any] = [
        api_task,
        *(task for _, task in structured_source_tasks),
    ]
    if browser_task is not None:
        gather_args.append(browser_task)
    outcomes = await asyncio.gather(*gather_args, return_exceptions=True)

    await _notify_progress(progress, "各来源已返回，正在合并去重…")

    api_result = outcomes[0]
    all_papers: list[dict[str, Any]] = []
    source_statuses: list[dict[str, Any]] = []
    if isinstance(api_result, Exception):
        logger.exception("统一学术搜索的结构化来源失败", exc_info=api_result)
        source_statuses.append(
            _source_state(
                "openalex", status="failed", elapsed_ms=search_timings.get("openalex")
            )
        )
    else:
        all_papers.extend(api_result.get("papers", []))
        api_statuses = api_result.get("source_statuses", [])
        if api_statuses:
            source_statuses.extend(api_statuses)
        else:
            source_statuses.append(
                _source_state("openalex", status="searched", count=len(api_result.get("papers", [])))
            )
    structured_outcomes = outcomes[1 : 1 + len(structured_source_tasks)]
    for (source_id, _), outcome in zip(structured_source_tasks, structured_outcomes, strict=True):
        if isinstance(outcome, Exception):
            logger.exception("结构化来源 %s 检索失败", source_id, exc_info=outcome)
            source_statuses.append(_source_state(source_id, status="failed"))
        else:
            papers, source_status = outcome
            all_papers.extend(papers)
            source_statuses.append(
                _source_state(
                    source_id,
                    status=source_status["status"],
                    count=source_status["result_count"],
                    elapsed_ms=source_status.get("elapsed_ms"),
                )
            )

    # 浏览器补充来源与结构化来源同池参与合并、打分与去重。
    if browser_task is not None:
        browser_outcome = outcomes[-1]
        if isinstance(browser_outcome, Exception):
            logger.warning(
                "浏览器来源 %s 失败: %s", browser_source, browser_outcome, exc_info=browser_outcome
            )
            source_statuses.append(
                _source_state(
                    browser_source or "",
                    status="failed",
                    label=browser_source_label(browser_source or ""),
                    elapsed_ms=search_timings.get(browser_source or ""),
                )
            )
        else:
            all_papers.extend(browser_outcome.papers)
            status_entry = _source_state(
                browser_source or "",
                status=browser_outcome.status,
                count=len(browser_outcome.papers),
                label=browser_source_label(browser_source or ""),
                elapsed_ms=search_timings.get(browser_source or ""),
            )
            # 带本人登录态仍被要求登录：视为绑定失效，标记并让上层提示重绑
            if browser_outcome.status == "login_required" and storage_state:
                status_entry["auth_expired"] = True
                if user_id is not None:
                    await mark_expired_standalone(user_id)
            source_statuses.append(status_entry)
    elif browser_source and only_top_venues:
        source_statuses.append(
            _source_state(browser_source, status="not_needed", label=browser_source_label(browser_source))
        )

    # 兜底展开：当主查询在所有来源返回 0 篇且词形是无连字符缩写（如 amdetr -> am-detr）时，
    # 补查一次 OpenAlex 连字符变体，解决上游倒排索引查不到连写词的问题。
    if not all_papers:
        expanded_query = _expand_compact_academic_query(academic_query)
        if expanded_query and expanded_query.lower() != academic_query.lower():
            try:
                fallback_papers = await asyncio.wait_for(
                    search_openalex(
                        expanded_query,
                        limit=min(candidate_limit, 25),
                        from_publication_year=from_year,
                    ),
                    timeout=5.0,
                )
                if fallback_papers:
                    all_papers.extend(fallback_papers)
                    queries = [*queries, expanded_query]
                    for st in source_statuses:
                        if st.get("id") == "openalex":
                            st["result_count"] = max(int(st.get("result_count") or 0), len(fallback_papers))
                            break
            except Exception:
                logger.debug("连字符变体兜底检索失败 query=%s", expanded_query, exc_info=True)

    query_groups = _query_terms(queries)
    await _notify_progress(
        progress, f"共 {len(all_papers)} 条候选，正在筛选排序…"
    )
    relevant = _filter_and_score_academic_papers(
        all_papers, query_groups, from_year, chinese_query
    )

    for source_id, source in NAVIGATION_ACADEMIC_SOURCES.items():
        if source_id not in selected_sources or any(item["id"] == source_id for item in source_statuses):
            continue
        source_statuses.append(
            _source_state(source_id, status="continue_in_source" if source["mode"] in {"restricted", "navigation"} else "not_selected")
        )

    top_venues = STRICT_TOP_VENUES.get(direction or "", [])
    if not top_venues:
        top_venues = list({venue for venues in STRICT_TOP_VENUES.values() for venue in venues})
    for paper in relevant:
        paper["journal_tier"] = classify_paper_tier(paper, top_venues)
    # 顶刊顶会过滤是偏好而非硬性要求：过滤后为 0 但存在相关候选时，回退展示其余
    # 相关论文，避免“一个都没有”的空结果体验（常见于 openalex 偶发超时、其余
    # 来源的论文多不在顶刊白名单时）。
    top_venue_fallback = False
    if only_top_venues:
        filtered = [paper for paper in relevant if paper.get("journal_tier") == "顶刊/顶会"]
        if not filtered and relevant:
            top_venue_fallback = True
        else:
            relevant = filtered

    relevant.sort(key=_recommendation_sort_key, reverse=True)
    final_papers = relevant[:limit]
    # 来源贡献率：每个来源各有几篇进入最终结果。跨来源合并的论文按其 sources
    # 计入各来源，回答"多源融合里谁在真正干活"的观测问题。
    source_contribution: dict[str, int] = {}
    for paper in final_papers:
        for src in paper.get("sources") or [paper.get("source", "unknown")]:
            source_contribution[src] = source_contribution.get(src, 0) + 1
    logger.info(
        "search_academic_contribution query=%r total=%d contribution=%s",
        query[:40],
        len(final_papers),
        source_contribution,
    )
    return {
        "papers": final_papers,
        "total": min(len(relevant), limit),
        "query_used": academic_query,
        "external_links": external_links,
        "source_statuses": source_statuses,
        "only_top_venues": only_top_venues,
        "top_venue_fallback": top_venue_fallback,
        "search_mode": search_mode,
        "time_range": time_range,
        "browser_source": browser_source if browser_active else None,
        "browser_query": browser_query,
        "source_contribution": source_contribution,
    }


async def _empty_search_results() -> list[dict[str, Any]]:
    return []


async def _empty_browser_search_outcomes() -> list[Any]:
    """Keep browser enrichment optional without changing the search fan-out shape."""
    return []
