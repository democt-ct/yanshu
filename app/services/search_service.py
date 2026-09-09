"""学术搜索服务：对接 OpenAlex、arXiv 与导航驱动的公开学术来源。"""

import asyncio
import hashlib
import logging
import math
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.config import get_settings
from app.constants import STRICT_TOP_VENUES, TOP_VENUES, VENUE_ALIASES
from app.services.browser_academic_search_service import (
    browser_search_enabled_for,
    search_browser_academic_sources,
)
from app.services.cache_service import build_search_cache_key, get_search_cache
from app.services.http_client import get_async_client
from app.services.stop_words import get_common_stop_words

logger = logging.getLogger(__name__)
settings = get_settings()

# 通用停用词
_STOP_WORDS = get_common_stop_words()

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
    "x_mol": {"label": "X-MOL", "domain": "www.x-mol.com", "search_url": "https://www.x-mol.com/paper/search?q={query}", "mode": "verification", "abstract": "yes", "group": "china"},
    "google_scholar": {"label": "Google Scholar", "domain": "scholar.google.com", "search_url": "https://scholar.google.com/scholar?q={query}", "mode": "restricted", "abstract": "unknown", "group": "global"},
    "cnki": {"label": "中国知网", "domain": "kns.cnki.net", "search_url": "https://kns.cnki.net/kns8s/defaultresult/index?kw={query}", "mode": "restricted", "abstract": "unknown", "group": "china"},
    "wanfang": {"label": "万方数据", "domain": "www.wanfangdata.com.cn", "search_url": "https://www.wanfangdata.com.cn/search/searchList.do?searchType=all&searchWord={query}", "mode": "restricted", "abstract": "unknown", "group": "china"},
    "web_of_science": {"label": "Web of Science", "domain": "www.webofscience.com", "search_url": "https://www.webofscience.com/wos/woscc/basic-search?query={query}", "mode": "restricted", "abstract": "unknown", "group": "global"},
    "sciencedirect": {"label": "ScienceDirect", "domain": "www.sciencedirect.com", "search_url": "https://www.sciencedirect.com/search?qs={query}", "mode": "restricted", "abstract": "unknown", "group": "global"},
    "dblp": {"label": "DBLP", "domain": "dblp.org", "search_url": "https://dblp.org/search?q={query}", "mode": "automatic", "abstract": "yes", "group": "computer_science"},
    "crossref": {"label": "Crossref", "domain": "search.crossref.org", "search_url": "https://search.crossref.org/?q={query}", "mode": "automatic", "abstract": "yes", "group": "global"},
}

SEARCH_MODES = {"structured", "redirect"}
ACADEMIC_TIME_RANGES = {"2y", "5y", "all"}
ACADEMIC_SEARCH_CACHE_VERSION = "v4"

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


class SearchApiError(Exception):
    """外部学术 API 调用失败的显式异常。"""

    def __init__(
        self,
        source: str,
        message: str,
        *,
        is_rate_limit: bool = False,
        retry_after: float | None = None,
    ) -> None:
        self.source = source
        self.is_rate_limit = is_rate_limit
        # 429 时服务端建议的等待秒数（若有），供 _run_source 决定冷却 TTL。
        self.retry_after = retry_after
        super().__init__(f"{source}: {message}")


def _extract_retry_after(response: httpx.Response, default: float) -> float:
    """从响应头或 JSON body 提取建议等待时间。"""
    for header in ("Retry-After", "retry-after"):
        value = response.headers.get(header)
        if value:
            try:
                return max(float(value), 1.0)
            except ValueError:
                continue
    try:
        body = response.json()
    except Exception:
        body = {}
    for key in ("retryAfter", "retry_after"):
        value = body.get(key)
        if isinstance(value, int | float):
            return max(float(value), 1.0)
    return max(default, 1.0)


async def _fetch_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    source: str,
) -> httpx.Response:
    """带 429/网络错误重试的通用请求封装。"""
    last_exc: Exception | None = None
    # 仅当真正命中过 429 时才视为限流；纯网络/超时错误不应被当成限流而长冷却。
    last_retry_after: float | None = None
    for attempt in range(settings.search_max_retries + 1):
        try:
            response = await client.get(url, params=params, headers=headers)
            if response.status_code == 429:
                default_wait = min(
                    settings.search_retry_base_wait * (2**attempt),
                    settings.search_retry_max_wait,
                )
                wait = _extract_retry_after(response, default_wait)
                last_retry_after = wait
                logger.warning(
                    "%s 返回 429，等待 %.1fs 后重试（attempt %d/%d）",
                    source,
                    wait,
                    attempt + 1,
                    settings.search_max_retries,
                )
                await asyncio.sleep(wait)
                last_exc = httpx.HTTPStatusError(
                    f"{source} 429", request=response.request, response=response
                )
                continue
            response.raise_for_status()
            return response
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
            wait = min(
                settings.search_retry_base_wait * (2**attempt),
                settings.search_retry_max_wait,
            )
            logger.warning("%s 网络错误，等待 %.1fs 后重试: %s", source, wait, exc)
            await asyncio.sleep(wait)
            last_exc = exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 429:
                raise SearchApiError(source, f"HTTP {exc.response.status_code}") from exc
            last_exc = exc
    # is_rate_limit 仅在真正命中过 429 时为 True；纯超时/网络错误为 False，
    # 让 _run_source 走软冷却而非 5 分钟长冷却。
    raise SearchApiError(
        source,
        "请求过于频繁或服务暂时不可用，请稍后再试",
        is_rate_limit=last_retry_after is not None,
        retry_after=last_retry_after,
    ) from last_exc


# 高引用阈值：作为 SCI 一二区 / 高影响力论文的代理指标
HIGH_CITATION_THRESHOLD = 100

ARXIV_API_URL = "https://export.arxiv.org/api/query"
SEMANTIC_SCHOLAR_API_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
OPENALEX_API_URL = "https://api.openalex.org/works"
CROSSREF_API_URL = "https://api.crossref.org/works"
DBLP_API_URL = "https://dblp.org/search/publ/api"
PUBMED_ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
PUBMED_EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"


async def _run_source(
    source: str,
    operation: Any,
    *,
    timeout: float | None = None,
    fresh: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run one source within the shared search budget and return safe status."""
    cache = get_search_cache()
    cooldown_key = f"search:cooldown:{source}"
    def status(value: str, count: int = 0) -> dict[str, Any]:
        meta = NAVIGATION_ACADEMIC_SOURCES.get(source, {})
        return {
            "id": source,
            "label": meta.get("label", source.replace("_", " ").title()),
            "status": value,
            "result_count": count,
        }

    # fresh=True（用户主动“重新检索”）时跳过冷却读，强制全部来源重来。
    # 这是用户显式、低频的操作，不会像自动重试那样形成风暴；失败后仍会照常
    # 写冷却标记，保护后续自动请求。
    if not fresh and await cache.get_json(cooldown_key):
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
            min(settings.search_timeout_seconds, settings.search_result_budget_seconds) - 2,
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
        await cache.set_json(cooldown_key, {"reason": reason}, ttl=int(ttl))
        logger.warning("search_source_failed source=%s error=%s: %s", source, type(exc).__name__, exc)
        return [], status("failed")
    except (TimeoutError, httpx.HTTPError) as exc:
        # 超时/网络错误多为瞬态：软冷却给上游喘息，但不再 5 分钟长封禁，
        # 一次 dblp 超时不再让所有用户 5 分钟拿不到结果。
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


async def search_arxiv(keyword: str, max_results: int = 10) -> list[dict[str, Any]]:
    """搜索 arXiv 论文。

    Args:
        keyword: 搜索关键词
        max_results: 最大返回数量

    Returns:
        论文列表
    """
    params = {
        "search_query": f"all:{keyword}",
        "start": 0,
        "max_results": max_results,
        "sortBy": "relevance",
        "sortOrder": "descending",
    }

    try:
        client = get_async_client()
        response = await client.get(ARXIV_API_URL, params=params)
        response.raise_for_status()
        xml_text = response.text
    except Exception as exc:
        logger.warning("arXiv API 请求失败: %s", exc)
        return []

    return _parse_arxiv_xml(xml_text)


def _parse_arxiv_xml(xml_text: str) -> list[dict[str, Any]]:
    """解析 arXiv ATOM XML 响应。"""
    from xml.etree import ElementTree

    papers: list[dict[str, Any]] = []
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        logger.warning("arXiv XML 解析失败: %s", exc)
        return papers

    # arXiv ATOM namespace
    ns = {"atom": "http://www.w3.org/2005/Atom"}

    for entry in root.findall("atom:entry", ns):
        paper_id = ""
        id_elem = entry.find("atom:id", ns)
        if id_elem is not None and id_elem.text:
            # 提取 arXiv ID，如 http://arxiv.org/abs/2401.12345
            paper_id = id_elem.text.split("/abs/")[-1]

        title = ""
        title_elem = entry.find("atom:title", ns)
        if title_elem is not None and title_elem.text:
            title = title_elem.text.strip().replace("\n", " ")

        summary = ""
        summary_elem = entry.find("atom:summary", ns)
        if summary_elem is not None and summary_elem.text:
            summary = summary_elem.text.strip()

        authors = []
        for author in entry.findall("atom:author", ns):
            name_elem = author.find("atom:name", ns)
            if name_elem is not None and name_elem.text:
                authors.append(name_elem.text)

        published = ""
        published_elem = entry.find("atom:published", ns)
        if published_elem is not None and published_elem.text:
            published = published_elem.text[:10]  # YYYY-MM-DD

        link = f"https://arxiv.org/abs/{paper_id}"

        papers.append(
            {
                "source": "arxiv",
                "paper_id": paper_id,
                "title": title,
                "authors": ", ".join(authors) if authors else "",
                "abstract": summary,
                "url": link,
                "published_date": published,
            }
        )

    return papers


async def search_semantic_scholar(keyword: str, limit: int = 10) -> list[dict[str, Any]]:
    """搜索 Semantic Scholar 论文。

    Args:
        keyword: 搜索关键词
        limit: 最大返回数量

    Returns:
        论文列表
    """
    params = {
        # httpx 会对 params 正确编码；预编码会导致 % 再次编码，降低检索准确度。
        "query": keyword.strip(),
        "limit": limit,
        "fields": "title,authors,abstract,year,venue,citationCount,externalIds,url",
    }
    headers: dict[str, str] = {}
    if settings.semantic_scholar_api_key:
        # HTTP headers are ASCII-only. A placeholder or accidentally pasted
        # non-ASCII value must not disable anonymous Semantic Scholar search.
        if settings.semantic_scholar_api_key.isascii():
            headers["x-api-key"] = settings.semantic_scholar_api_key
        else:
            logger.warning("Semantic Scholar API Key 格式无效，改用匿名请求")

    try:
        client = get_async_client()
        response = await _fetch_with_retry(
            client,
            SEMANTIC_SCHOLAR_API_URL,
            params=params,
            headers=headers,
            source="Semantic Scholar",
        )
        data = response.json()
    except SearchApiError:
        raise
    except Exception as exc:
        raise SearchApiError("Semantic Scholar", str(exc)) from exc

    papers: list[dict[str, Any]] = []
    for item in data.get("data", []):
        authors = []
        for author in item.get("authors", []):
            name = author.get("name")
            if name:
                authors.append(name)

        paper_id = ""
        external_ids = item.get("externalIds", {})
        if not isinstance(external_ids, dict):
            external_ids = {}
        if external_ids:
            paper_id = external_ids.get("ArXiv", external_ids.get("DOI", ""))
        if not paper_id:
            paper_id = item.get("paperId", "")

        papers.append(
            {
                "source": "semantic_scholar",
                "paper_id": paper_id or item.get("paperId", ""),
                "title": item.get("title", ""),
                "authors": ", ".join(authors) if authors else "",
                "abstract": item.get("abstract", ""),
                "doi": _normalize_doi(external_ids.get("DOI")),
                # Semantic Scholar 的 url 通常是其聚合页。优先交给 DOI/arXiv
                # 落地页，方便用户直接阅读原文或进入出版商页面。
                "url": _preferred_semantic_scholar_url(item, external_ids),
                "published_date": str(item.get("year", "")) if item.get("year") else "",
                "venue": item.get("venue", ""),
                "cited_by_count": item.get("citationCount", 0) or 0,
            }
        )

    return papers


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
    per_source_budget = max(1.0, min(settings.search_timeout_seconds, settings.search_result_budget_seconds) - 2)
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


async def search_crossref(keyword: str, limit: int = 10) -> list[dict[str, Any]]:
    """Search Crossref's public metadata API for verified publication records."""
    client = get_async_client()
    response = await _fetch_with_retry(
        client,
        CROSSREF_API_URL,
        # filter=type:journal-article：排除 Crossref 里的数据集、预印本、
        # 书章等非期刊记录，避免非论文 DOI 混入候选池。
        params={"query": keyword, "rows": limit, "filter": "type:journal-article", "select": "DOI,title,author,abstract,published,container-title,is-referenced-by-count,URL"},
        source="Crossref",
    )
    papers: list[dict[str, Any]] = []
    for item in (response.json().get("message", {}).get("items", []) or []):
        doi = item.get("DOI") or ""
        title = (item.get("title") or [""])[0]
        authors = ", ".join(
            " ".join(filter(None, (author.get("given"), author.get("family"))))
            for author in item.get("author", [])
        )
        date_parts = (item.get("published", {}).get("date-parts", [[]]) or [[]])[0]
        year = str(date_parts[0]) if date_parts else ""
        papers.append({
            "source": "crossref", "paper_id": doi, "title": title, "authors": authors,
            "abstract": re.sub(r"<[^>]+>", "", item.get("abstract") or ""),
            "doi": _normalize_doi(doi),
            "url": _doi_resolver_url(doi) or item.get("URL", ""), "published_date": year,
            "venue": (item.get("container-title") or [""])[0],
            "cited_by_count": item.get("is-referenced-by-count", 0) or 0,
        })
    return papers


def _normalize_dblp_authors(authors_field: Any) -> str:
    """DBLP 作者字段标准化：单作者为 dict、多作者为 list，统一为逗号分隔字符串。"""
    if not isinstance(authors_field, dict):
        return ""
    entries = authors_field.get("author", [])
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return str(entries) if entries else ""
    names = [
        (entry.get("text") if isinstance(entry, dict) else str(entry)) or ""
        for entry in entries
    ]
    return ", ".join(name for name in names if name)


async def search_dblp(keyword: str, limit: int = 10) -> list[dict[str, Any]]:
    """Search DBLP's public API for computer-science publication metadata."""
    client = get_async_client()
    response = await _fetch_with_retry(
        client, DBLP_API_URL, params={"q": keyword, "h": limit, "format": "json"}, source="DBLP"
    )
    hits = response.json().get("result", {}).get("hits", {}).get("hit", []) or []
    if isinstance(hits, dict):
        hits = [hits]
    papers: list[dict[str, Any]] = []
    for hit in hits:
        info = hit.get("info", {})
        title = info.get("title", "")
        key = info.get("key", "")
        article_url, doi = _dblp_article_url(info)
        papers.append({
            "source": "dblp", "paper_id": key, "title": title,
            "authors": _normalize_dblp_authors(info.get("authors")),
            "abstract": "", "doi": doi,
            "url": article_url or info.get("url") or (f"https://dblp.org/rec/{key}" if key else ""),
            "published_date": str(info.get("year") or ""), "venue": info.get("venue") or info.get("booktitle") or "",
            "cited_by_count": 0,
        })
    return papers


async def search_pubmed(
    keyword: str, limit: int = 10, from_year: int | None = None
) -> list[dict[str, Any]]:
    """通过 NCBI E-utilities（esearch + efetch）检索 PubMed，返回结构化元数据。

    取代原先 site: 网页检索的 snippet 结果：PubMed 有官方免费 API，
    摘要、期刊、年份、DOI 均为结构化字段，不再需要抓取网页快照。
    """
    client = get_async_client()
    esearch_params: dict[str, Any] = {
        "db": "pubmed",
        "term": keyword.strip(),
        "retmax": limit,
        "retmode": "json",
        "sort": "relevance",
        "tool": "lab-kms",
    }
    if from_year:
        current_year = datetime.now(UTC).year
        esearch_params["datetype"] = "pdat"
        esearch_params["mindate"] = f"{from_year}/01/01"
        esearch_params["maxdate"] = f"{current_year}/12/31"

    esearch_response = await _fetch_with_retry(
        client, PUBMED_ESEARCH_URL, params=esearch_params, source="PubMed"
    )
    id_list = esearch_response.json().get("esearchresult", {}).get("idlist") or []
    id_list = [str(pmid) for pmid in id_list][:limit]
    if not id_list:
        return []

    efetch_response = await _fetch_with_retry(
        client,
        PUBMED_EFETCH_URL,
        params={
            "db": "pubmed",
            "id": ",".join(id_list),
            "retmode": "xml",
            "tool": "lab-kms",
        },
        source="PubMed",
    )
    return _parse_pubmed_xml(efetch_response.text)


def _parse_pubmed_xml(xml_text: str) -> list[dict[str, Any]]:
    """解析 PubMed efetch XML，输出与其他学术来源一致的论文记录。"""
    from xml.etree import ElementTree

    papers: list[dict[str, Any]] = []
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        logger.warning("PubMed XML 解析失败: %s", exc)
        return papers

    for record in root.findall(".//PubmedArticle"):
        medline = record.find("MedlineCitation")
        article = medline.find("Article") if medline is not None else None
        if medline is None or article is None:
            continue
        pmid = (medline.findtext("PMID") or "").strip()
        title_el = article.find("ArticleTitle")
        title = "".join(title_el.itertext()).strip() if title_el is not None else ""
        if not pmid or not title:
            continue

        abstract_parts: list[str] = []
        abstract_el = article.find("Abstract")
        if abstract_el is not None:
            for abstract_text in abstract_el.findall("AbstractText"):
                text = "".join(abstract_text.itertext()).strip()
                if not text:
                    continue
                label = abstract_text.get("Label")
                abstract_parts.append(f"{label}: {text}" if label else text)

        journal = article.find("Journal")
        venue = (journal.findtext("Title") or "").strip() if journal is not None else ""
        year = ""
        pubdate = journal.find("JournalIssue/PubDate") if journal is not None else None
        if pubdate is not None:
            year = (pubdate.findtext("Year") or "").strip()
            if not year:
                # MedlineDate 形如 "2025 Jan-Feb"，取第一个四位年份。
                match = re.search(r"(?:19|20)\d{2}", pubdate.findtext("MedlineDate") or "")
                year = match.group(0) if match else ""

        authors: list[str] = []
        for author in article.findall("AuthorList/Author"):
            collective = author.findtext("CollectiveName")
            if collective:
                authors.append(collective.strip())
                continue
            last = author.findtext("LastName") or ""
            fore = author.findtext("ForeName") or author.findtext("Initials") or ""
            if last:
                authors.append(f"{last} {fore}".strip())

        doi = ""
        for id_el in record.findall("PubmedData/ArticleIdList/ArticleId"):
            if id_el.get("IdType") == "doi" and id_el.text:
                doi = _normalize_doi(id_el.text)
                break

        papers.append(
            {
                "source": "pubmed",
                "paper_id": pmid,
                "title": title,
                "authors": ", ".join(authors),
                "abstract": " ".join(abstract_parts),
                "doi": doi,
                "url": _doi_resolver_url(doi) or f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                "published_date": year,
                "venue": venue,
                "cited_by_count": 0,
            }
        )

    return papers


async def search_papers(
    keyword: str,
    limit: int = 10,
    *,
    prefer_recent: bool = False,
    from_publication_year: int | None = None,
    fresh: bool = False,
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

    Returns:
        包含 papers、total、arxiv_count、semantic_count、openalex_count 的搜索结果
    """
    # 候选池大小会影响后续顶刊过滤，不能让小请求的缓存截断大请求。
    cache_key = build_search_cache_key(
        (
            f"academic:{ACADEMIC_SEARCH_CACHE_VERSION}:limit{limit}:"
            f"recent{int(prefer_recent)}:{from_publication_year or 'all'}"
        ),
        keyword,
    )
    # fresh=True 时跳过缓存读，强制重新抓取最新结果；抓取后仍会写入缓存，
    # 让后续普通检索受益。空结果不写缓存，避免一次失败污染缓存。
    if not fresh:
        cached = await get_search_cache().get_json(cache_key)
        if cached and isinstance(cached.get("papers"), list):
            cached["source_statuses"] = [
                {"id": "cache", "label": "cache", "status": "cached", "result_count": len(cached["papers"])}
            ]
            return cached

    # Concurrent, budgeted official metadata sources. A slow source must not
    # cancel results already obtained from the others.
    per_source_budget = max(1.0, min(settings.search_timeout_seconds, settings.search_result_budget_seconds) - 2)
    openalex_task = asyncio.ensure_future(_run_source("openalex", search_openalex_multi_strategy(
        keyword,
        limit=max(limit * 2, 20),          # 从 limit*3 降到 limit*2，由 SS 补充剩余
        prefer_recent=prefer_recent,
        from_publication_year=from_publication_year,
    ), fresh=fresh))
    ss_task = asyncio.ensure_future(
        _run_source(
            "semantic_scholar",
            search_semantic_scholar(keyword, limit=min(limit + 5, 15)),
            fresh=fresh,
            # S2 为补充来源，且无 API Key 时恒被 429；给它比主力来源更短的超时，
            # 让它快速失败，避免其重试睡眠（2s+4s+8s）占满预算拖慢整页。
            timeout=max(3.0, per_source_budget * 0.6),
        )
    )
    crossref_task = asyncio.ensure_future(_run_source("crossref", search_crossref(keyword, limit=limit), fresh=fresh))
    dblp_task = asyncio.ensure_future(_run_source("dblp", search_dblp(keyword, limit=limit), fresh=fresh))

    # 页面级硬截止：即使某来源的 wait_for 因故未及时返回，整页也不会超过预算。
    # 超时后取消未完成任务，取已完成来源的结果——慢源不再拖垮整页响应。
    page_budget = max(1.0, settings.search_result_budget_seconds)
    done, pending = await asyncio.wait(
        [openalex_task, ss_task, crossref_task, dblp_task],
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
    dblp_results, dblp_status = _outcome(dblp_task, "dblp")

    # 过滤掉 arxiv 链接
    openalex_results = [p for p in openalex_results if "arxiv.org" not in (p.get("url") or "")]

    # 合并两路结果，Semantic Scholar 去掉 arXiv 预印本
    ss_results = [p for p in ss_results if "arxiv.org" not in (p.get("url") or "")]
    all_raw = openalex_results + ss_results + crossref_results + dblp_results

    # 在排序和截断前跨来源合并。否则同一论文会反复占用候选池，顶刊筛选
    # 可能因候选被重复记录挤占而误报为空。
    merged_papers = _merge_academic_papers(all_raw)
    query_groups = _query_terms(build_academic_queries(keyword))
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

    source_statuses = [openalex_status, ss_status, crossref_status, dblp_status]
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
        "dblp_count": len(dblp_results),
        "source_statuses": source_statuses,
        "degraded": degraded,
    }
    if ranked:
        ttl = (
            settings.search_cache_degraded_ttl_seconds
            if degraded
            else settings.search_cache_ttl_seconds
        )
        await get_search_cache().set_json(cache_key, result, ttl=ttl)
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


def _location_landing_url(location: Any) -> str:
    """Return a safe article landing URL from an OpenAlex location record."""
    if not isinstance(location, dict):
        return ""
    url = location.get("landing_page_url")
    return url.strip() if isinstance(url, str) and url.startswith(("https://", "http://")) else ""


def _doi_resolver_url(doi: Any) -> str:
    """Normalize a DOI value into its stable article landing URL."""
    if not isinstance(doi, str):
        return ""
    normalized = _normalize_doi(doi)
    return f"https://doi.org/{normalized}" if normalized else ""


def _normalize_doi(doi: Any) -> str:
    """Return a bare DOI from either a DOI value or a doi.org resolver URL."""
    if not isinstance(doi, str):
        return ""
    normalized = re.sub(
        r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)",
        "",
        doi.strip(),
        flags=re.I,
    )
    return normalized if re.match(r"^10\.\d{4,9}/\S+$", normalized, flags=re.I) else ""


def _dblp_article_url(info: dict[str, Any]) -> tuple[str, str]:
    """Prefer DBLP's electronic-edition link over its metadata record page."""
    electronic_editions = info.get("ee") or []
    if isinstance(electronic_editions, str):
        electronic_editions = [electronic_editions]
    if not isinstance(electronic_editions, list):
        return "", ""
    safe_urls = [
        value.strip()
        for value in electronic_editions
        if isinstance(value, str) and value.strip().startswith(("https://", "http://"))
    ]
    for url in safe_urls:
        doi = _normalize_doi(url)
        if doi:
            return _doi_resolver_url(doi), doi
    return (safe_urls[0], "") if safe_urls else ("", "")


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


def _preferred_semantic_scholar_url(item: dict[str, Any], external_ids: dict[str, Any]) -> str:
    """Prefer a publisher or preprint landing page over Semantic Scholar's record."""
    doi_url = _doi_resolver_url(external_ids.get("DOI"))
    if doi_url:
        return doi_url
    arxiv_id = external_ids.get("ArXiv")
    if isinstance(arxiv_id, str) and arxiv_id.strip():
        return f"https://arxiv.org/abs/{arxiv_id.strip()}"
    url = item.get("url")
    return url.strip() if isinstance(url, str) else ""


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

    仅回填前 limit 篇缺失摘要的论文，避免大量额外 API 调用。
    """
    if not settings.semantic_scholar_api_key:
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

    headers: dict[str, str] = {"x-api-key": settings.semantic_scholar_api_key}
    client = get_async_client()

    async def _fetch_one(idx: int, paper: dict[str, Any]) -> None:
        title = paper.get("title", "").strip()
        if not title:
            return
        try:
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


def build_academic_queries(keyword: str) -> list[str]:
    """将常见中文研究主题扩展为适合学术 API 的英文短语。

    不进行模型改写：无法识别的主题保留原查询，避免产生看似合理但偏题的词。
    """
    normalized = keyword.strip().lower()
    queries: list[str] = []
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


def score_paper_relevance(
    paper: dict[str, Any], query_groups: list[tuple[str, ...]]
) -> int:
    """按具体主题给论文打分；标题命中比摘要命中权重更高。

    检索源经常只在标题中给出方法名、在摘要中补全任务名。要求所有
    术语必须落在同一个字段会把这类正常记录过滤掉，因此仍要求完整
    术语组命中，但允许标题和摘要共同满足该组。
    """
    if not query_groups:
        return 0
    title = (paper.get("title") or "").lower()
    # 网页快照来源没有 abstract，用 snippet 参与相关性判定，否则永远被严格过滤掉。
    abstract = (paper.get("abstract") or paper.get("snippet") or "").lower()
    best_score = 0
    for group in query_groups:
        title_hits = sum(token in title for token in group)
        abstract_hits = sum(token in abstract for token in group)
        all_hits = sum(token in f"{title} {abstract}" for token in group)
        # 必须完整命中一个具体术语组，才能进入严格结果；这能挡住泛化的目标检测论文。
        if title_hits == len(group):
            best_score = max(best_score, 20 + len(group))
        elif abstract_hits == len(group):
            best_score = max(best_score, 10 + len(group))
        elif all_hits == len(group):
            # 标题和摘要合计完整命中：保留，但排序低于单字段完整命中。
            best_score = max(best_score, 10 + title_hits)
    return best_score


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
    academic_query = build_academic_queries(keyword)[0]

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
    query_groups = _query_terms(build_academic_queries(keyword))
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


async def search_searxng(query: str, limit: int = 5) -> list[dict[str, Any]]:
    # 普通网页检索只使用 general。science 会触发 PubMed 等学术引擎，
    # 既与本函数的用途不符，也会让普通问答受这些引擎的限流影响。
    params = {"q": query, "format": "json", "categories": "general"}
    try:
        client = get_async_client()
        resp = await client.get(
            "http://searxng:8080/search", params=params, timeout=10.0
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("SearXNG search failed: %s", exc)
        return []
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


async def search_duckduckgo(query: str, limit: int = 5) -> list[dict[str, Any]]:
    try:
        from duckduckgo_search import DDGS
        loop = asyncio.get_event_loop()
        raw_results = await loop.run_in_executor(
            None, lambda: list(DDGS().text(query, max_results=limit))
        )
    except Exception as exc:
        logger.warning("DuckDuckGo search failed: %s", exc)
        return []
    results = []
    for item in raw_results[:limit]:
        results.append({
            "source": "duckduckgo",
            "paper_id": hashlib.sha256((item.get("href") or "").encode()).hexdigest()[:32],
            "title": item.get("title", ""),
            "authors": "",
            "snippet": (item.get("body") or "")[:500],
            "url": item.get("href", ""),
            "published_at": "",
        })
    return results


async def search_web_general(query: str, limit: int = 5) -> list[dict[str, Any]]:
    cache_key = build_search_cache_key("web", query)
    cache = get_search_cache()
    cached = await cache.get_json(cache_key)
    if cached and isinstance(cached.get("results"), list):
        logger.info("web_search_cache_hit query=%r", query[:80])
        return cached["results"][:limit]

    searx_task = _run_source("searxng", search_searxng(query, limit=limit), timeout=8.0)
    ddg_task = _run_source("duckduckgo", search_duckduckgo(query, limit=limit), timeout=8.0)
    (searx_results, searx_status), (ddg_results, ddg_status) = await asyncio.gather(
        searx_task, ddg_task
    )
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in [*searx_results, *ddg_results]:
        key = (item.get("url") or item.get("title") or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        results.append(item)
        if len(results) >= limit:
            break
    if results:
        # 降级结果（任一来源 failed/cooldown）只缓存短 TTL，避免来源恢复后继续吐旧结果。
        degraded = any(s["status"] != "searched" for s in [searx_status, ddg_status])
        ttl = (
            settings.search_cache_degraded_ttl_seconds
            if degraded
            else settings.search_cache_ttl_seconds
        )
        await cache.set_json(
            cache_key,
            {"results": results, "source_statuses": [searx_status, ddg_status]},
            ttl=ttl,
        )
    logger.info("web_search_complete results=%d statuses=%s", len(results), [searx_status, ddg_status])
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


def _source_state(source_id: str, *, status: str, count: int = 0) -> dict[str, Any]:
    source = NAVIGATION_ACADEMIC_SOURCES[source_id]
    return {
        "id": source_id,
        "label": source["label"],
        "mode": source["mode"],
        "supports_abstract": source["abstract"] == "yes",
        "status": status,
        "result_count": count,
    }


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
        # 优先保留有摘要、期刊、引用量的结构化记录。
        for field in ("abstract", "authors", "venue", "published_date", "doi"):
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
) -> list[dict[str, Any]]:
    """Merge, time-filter, and strictly score candidates for the final result list."""
    relevant: list[dict[str, Any]] = []
    merged_papers = _filter_papers_by_from_year(_merge_academic_papers(papers), from_year)
    for paper in merged_papers:
        relevance = score_paper_relevance(paper, query_groups)
        if query_groups and relevance <= 0:
            continue
        paper["relevance_score"] = relevance or paper.get("relevance_score", 1)
        paper["match_reasons"] = _match_reasons(paper, query_groups)
        if paper.get("abstract"):
            add_paper_insight(paper)
        relevant.append(paper)
    return relevant


async def search_academic(
    query: str,
    limit: int = 10,
    *,
    direction: str | None = None,
    only_top_venues: bool = True,
    sources: list[str] | None = None,
    search_mode: str = "structured",
    time_range: str = "2y",
    fresh: bool = False,
) -> dict[str, Any]:
    """统一学术搜索：返回结构化结果，或仅生成外部检索跳转入口。"""
    academic_query = build_academic_queries(query)[0]
    if search_mode not in SEARCH_MODES:
        search_mode = "structured"
    time_range = normalize_academic_time_range(time_range)
    from_year = academic_from_year(time_range)
    external_links = build_external_academic_links(academic_query)
    if search_mode == "redirect":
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

    selected_sources = set(NAVIGATION_ACADEMIC_SOURCES if sources is None else sources)
    selected_sources.intersection_update(NAVIGATION_ACADEMIC_SOURCES)
    selected_sources.discard("arxiv")
    if direction != "medical_segmentation":
        selected_sources.discard("pubmed")
    # OpenAlex is the stable metadata baseline. Source filters only control
    # navigation-derived downstream sources, never the baseline itself.
    # 顶刊筛选需要比普通列表更大的候选池。否则顶刊记录即使已被来源返回，
    # 也可能在通用排序截断前被丢弃，最终表现为“顶刊搜索无结果”。
    candidate_limit = max(limit * 5, 50) if only_top_venues else max(limit * 2, 20)
    api_task = search_papers(
        academic_query,
        limit=candidate_limit,
        prefer_recent=from_year is not None,
        from_publication_year=from_year,
        fresh=fresh,
    )
    # 浏览器检索是高成本、易受页面变动影响的补充能力。先使用稳定的结构化
    # 元数据来源；只有普通检索的有效候选不足时才启动 Chromium。
    use_x_mol_browser = "x_mol" in selected_sources and browser_search_enabled_for("x_mol")
    web_tasks = [
        _search_public_academic_source(source_id, academic_query, limit=2)
        for source_id, source in NAVIGATION_ACADEMIC_SOURCES.items()
        if source["mode"] in {"public_index", "verification"}
        if source_id in selected_sources
        if not (source_id == "x_mol" and use_x_mol_browser)
    ]
    web_source_ids = [
        source_id
        for source_id, source in NAVIGATION_ACADEMIC_SOURCES.items()
        if source["mode"] in {"public_index", "verification"}
        and source_id in selected_sources
        and not (source_id == "x_mol" and use_x_mol_browser)
    ]
    # PubMed 走官方 E-utilities 结构化 API（不参与网页快照检索），仅医学方向启用。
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
    outcomes = await asyncio.gather(
        api_task,
        *web_tasks,
        *(task for _, task in structured_source_tasks),
        return_exceptions=True,
    )

    api_result = outcomes[0]
    all_papers: list[dict[str, Any]] = []
    source_statuses: list[dict[str, Any]] = []
    if isinstance(api_result, Exception):
        logger.exception("统一学术搜索的结构化来源失败", exc_info=api_result)
        source_statuses.append(_source_state("openalex", status="failed"))
    else:
        all_papers.extend(api_result.get("papers", []))
        api_statuses = api_result.get("source_statuses", [])
        if api_statuses:
            source_statuses.extend(api_statuses)
        else:
            source_statuses.append(
                _source_state("openalex", status="searched", count=len(api_result.get("papers", [])))
            )
    web_outcomes = outcomes[1 : 1 + len(web_source_ids)]
    for source_id, outcome in zip(web_source_ids, web_outcomes, strict=True):
        if isinstance(outcome, Exception):
            logger.exception("统一学术搜索来源 %s 失败", source_id, exc_info=outcome)
            source_statuses.append(_source_state(source_id, status="failed"))
        else:
            all_papers.extend(outcome)
            source_statuses.append(_source_state(source_id, status="searched", count=len(outcome)))
    structured_outcomes = outcomes[1 + len(web_source_ids) :]
    for (source_id, _), outcome in zip(structured_source_tasks, structured_outcomes, strict=True):
        if isinstance(outcome, Exception):
            logger.exception("结构化来源 %s 检索失败", source_id, exc_info=outcome)
            source_statuses.append(_source_state(source_id, status="failed"))
        else:
            papers, source_status = outcome
            all_papers.extend(papers)
            source_statuses.append(
                _source_state(source_id, status=source_status["status"], count=source_status["result_count"])
            )

    query_groups = _query_terms(build_academic_queries(query))
    relevant = _filter_and_score_academic_papers(all_papers, query_groups, from_year)

    # X-MOL 记录通常没有可用于顶刊判定的 venue，因此顶刊模式下不会增加
    # 可信候选；普通模式只有在结构化结果不足时才触发浏览器补位。
    if use_x_mol_browser and not only_top_venues and len(relevant) < limit:
        try:
            browser_outcomes = await search_browser_academic_sources(
                academic_query,
                source_ids=selected_sources,
                limit=min(limit - len(relevant), 8),
            )
        except Exception as exc:
            logger.warning("浏览器学术来源检索失败: %s", exc)
            source_statuses.append(_source_state("x_mol", status="failed"))
        else:
            browser_papers: list[dict[str, Any]] = []
            for outcome in browser_outcomes:
                browser_papers.extend(outcome.papers)
                source_statuses.append(
                    _source_state(outcome.source_id, status=outcome.status, count=len(outcome.papers))
                )
            if browser_papers:
                relevant = _filter_and_score_academic_papers(
                    [*all_papers, *browser_papers], query_groups, from_year
                )
    elif use_x_mol_browser:
        source_statuses.append(_source_state("x_mol", status="not_needed"))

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
    return {
        "papers": relevant[:limit],
        "total": min(len(relevant), limit),
        "query_used": academic_query,
        "external_links": external_links,
        "source_statuses": source_statuses,
        "only_top_venues": only_top_venues,
        "top_venue_fallback": top_venue_fallback,
        "search_mode": search_mode,
        "time_range": time_range,
    }


async def _empty_search_results() -> list[dict[str, Any]]:
    return []


async def _empty_browser_search_outcomes() -> list[Any]:
    """Keep browser enrichment optional without changing the search fan-out shape."""
    return []
