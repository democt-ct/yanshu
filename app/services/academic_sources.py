"""学术上游来源客户端：arXiv / Semantic Scholar / Crossref / DBLP / PubMed。

自 search_service 抽离的来源级客户端与重试机制；search_service 顶部 re-export
保持历史导入路径兼容。各客户端只负责抓取与解析，编排/融合/排序仍在 search_service。
"""

import asyncio
import html
import logging
import re
from datetime import UTC, datetime
from typing import Any

import httpx

from app.config import get_settings
from app.services.http_client import get_async_client
from app.services.source_throttle import get_source_throttle

logger = logging.getLogger(__name__)
settings = get_settings()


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

def effective_semantic_scholar_key() -> str | None:
    """返回可用的 Semantic Scholar API Key；占位符/过短值视为未配置。

    官方 key 为 32 位随机串。把明显是占位符的短值带出去请求，会被服务端
    拒绝，反而把整路来源打进冷却——不如按匿名请求处理。
    """
    key = (settings.semantic_scholar_api_key or "").strip()
    if key and key.isascii() and len(key) >= 16:
        return key
    return None

async def _fetch_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    source: str,
) -> httpx.Response:
    """来源级节流 + 429/网络错误重试的通用请求封装。

    节流作用于整个重试周期（含退避等待）：上游正在限流时，后续请求在
    信号量上排队，而不是继续叠加上游压力。
    """
    async with get_source_throttle(source):
        return await _fetch_with_retries(
            client, url, params=params, headers=headers, source=source
        )

async def _fetch_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    source: str,
) -> httpx.Response:
    """带 429/网络错误重试的请求执行（节流由 _fetch_with_retry 负责）。"""
    last_exc: Exception | None = None
    # 仅当真正命中过 429 时才视为限流；纯网络/超时错误不应被当成限流而长冷却。
    last_retry_after: float | None = None
    for attempt in range(settings.search_max_retries + 1):
        try:
            response = await client.get(url, params=params, headers=headers)
            if response.status_code == 429:
                # 固定短退避（PLAN 阶段 2.1）：服务端给了 Retry-After 就尊重它，
                # 否则固定 base_wait，不再指数翻倍——一次 429 白等 6 秒不可接受。
                # 但上游偶尔返回几小时的 Retry-After（实测 OpenAlex 34681s），
                # 超过上限时直接放弃该来源，绝不能睡到请求超时。
                default_wait = settings.search_retry_base_wait
                wait = _extract_retry_after(response, default_wait)
                last_retry_after = wait
                if wait > settings.search_retry_max_wait:
                    logger.warning(
                        "%s 要求等待 %.0fs，超过上限 %.0fs，本次放弃该来源",
                        source,
                        wait,
                        settings.search_retry_max_wait,
                    )
                    raise SearchApiError(
                        source,
                        "来源限流等待时间过长，已跳过本次检索",
                        is_rate_limit=True,
                        retry_after=wait,
                    )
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
            wait = settings.search_retry_base_wait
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

ARXIV_API_URL = "https://export.arxiv.org/api/query"

SEMANTIC_SCHOLAR_API_URL = "https://api.semanticscholar.org/graph/v1/paper/search"

CROSSREF_API_URL = "https://api.crossref.org/works"

DBLP_API_URL = "https://dblp.org/search/publ/api"

PUBMED_ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"

PUBMED_EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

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
        async with get_source_throttle("arxiv"):
            response = await client.get(ARXIV_API_URL, params=params)
        response.raise_for_status()
        xml_text = response.text
    except Exception as exc:
        logger.warning("arXiv API 请求失败: %s", exc)
        return []

    return _parse_arxiv_xml(xml_text)

def _parse_arxiv_xml(xml_text: str) -> list[dict[str, Any]]:
    """解析 arXiv ATOM XML 响应。

    defusedxml 默认拒绝 DTD 与实体定义（arXiv 正常响应不含它们），
    防止实体扩展攻击；叠加输入大小上限作为纵深防御。
    """
    from xml.etree import ElementTree

    from defusedxml.ElementTree import fromstring as safe_fromstring

    papers: list[dict[str, Any]] = []
    if len(xml_text) > 10 * 1024 * 1024:  # arXiv 单次响应远小于 10MB
        logger.warning("arXiv XML 超过大小上限，已拒绝解析（长度 %d）", len(xml_text))
        return papers
    try:
        root = safe_fromstring(xml_text)
    except (ElementTree.ParseError, ValueError) as exc:
        # defusedxml 的 DTD/实体拒绝（DTDForbidden 等）派生自 ValueError
        logger.warning("arXiv XML 解析失败或被安全策略拒绝: %s", exc)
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
    api_key = effective_semantic_scholar_key()
    if api_key:
        headers["x-api-key"] = api_key
    elif settings.semantic_scholar_api_key:
        logger.warning("Semantic Scholar API Key 疑似占位符，按匿名限流池处理")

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

_CROSSREF_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _clean_crossref_text(value: Any) -> str:
    """Crossref 字段常混入 JATS/HTML 标签与实体（如 <scp>RAG</scp>、&amp;）。

    统一反转义、去标签并压缩空白，避免标题在前端显示成断行标签串。
    """
    text = html.unescape(str(value or ""))
    text = _CROSSREF_HTML_TAG_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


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
        title = _clean_crossref_text((item.get("title") or [""])[0])
        authors = ", ".join(
            " ".join(filter(None, (author.get("given"), author.get("family"))))
            for author in item.get("author", [])
        )
        date_parts = (item.get("published", {}).get("date-parts", [[]]) or [[]])[0]
        year = str(date_parts[0]) if date_parts else ""
        papers.append({
            "source": "crossref", "paper_id": doi, "title": title, "authors": authors,
            "abstract": _clean_crossref_text(item.get("abstract")),
            "doi": _normalize_doi(doi),
            "url": _doi_resolver_url(doi) or item.get("URL", ""), "published_date": year,
            "venue": _clean_crossref_text((item.get("container-title") or [""])[0]),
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
