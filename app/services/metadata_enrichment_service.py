"""文献元数据富化：抽取 DOI 并回填 Crossref 元数据（标题/期刊/年份/作者）。

- 抽取：优先 PDF 元数据，其次全文正则（10.xxxx/...）。
- 回填：请求 api.crossref.org/works/{doi}，只回填文档缺失的字段。
- 失败一律软降级（日志 + 返回空），绝不阻断文档处理流水线。
"""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from app.config import get_settings
from app.services.document_parser import ParsedDocument

logger = logging.getLogger(__name__)
settings = get_settings()

_DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s<>\"']+", re.IGNORECASE)
_DOI_TRAILING_RE = re.compile(r"[.,;)\]}]+\s*$")
_CROSSREF_URL = "https://api.crossref.org/works/{doi}"
_REFERER = "LabManagement/1.0 (mailto:lab@example.com)"


def extract_doi(parsed: ParsedDocument) -> str | None:
    """从解析结果提取 DOI；无则返回 None。"""
    text = (parsed.metadata.get("doi") or "").strip()
    if not text:
        match = _DOI_RE.search(parsed.text[:8000])
        if match:
            text = match.group(0)
    text = re.sub(r"^doi:\s*", "", text, flags=re.IGNORECASE).strip()
    doi = _DOI_TRAILING_RE.sub("", text)
    return doi or None


async def fetch_crossref(doi: str) -> dict[str, Any] | None:
    """查询 Crossref，返回 message 字典；失败返回 None。"""
    try:
        async with httpx.AsyncClient(timeout=settings.metadata_enrichment_timeout) as client:
            response = await client.get(
                _CROSSREF_URL.format(doi=doi),
                headers={"User-Agent": _REFERER},
            )
            response.raise_for_status()
            return response.json().get("message") or {}
    except Exception:
        logger.warning("Crossref 回填失败 doi=%s", doi, exc_info=True)
        return None


def _first_text(value: Any) -> str | None:
    if isinstance(value, list) and value:
        return str(value[0]).strip() or None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _extract_year(message: dict[str, Any]) -> int | None:
    for key in ("published-print", "published-online", "issued"):
        date_parts = (message.get(key) or {}).get("date-parts") or []
        if date_parts and date_parts[0]:
            year = date_parts[0][0]
            if isinstance(year, int) and 1000 < year < 3000:
                return year
    return None


def _extract_authors(message: dict[str, Any]) -> str | None:
    authors = message.get("author") or []
    if not authors:
        return None
    first = authors[0]
    name = f"{first.get('given', '')} {first.get('family', '')}".strip()
    return name or None


async def enrich_metadata(parsed: ParsedDocument) -> dict[str, Any]:
    """按需回填元数据；仅返回文档当前缺失的字段（title/journal/year/author）。

    DOI 本身的落库由调用方单独处理（即使 Crossref 失败也应保存抽取到的 DOI）。
    """
    if not settings.metadata_enrichment_enabled:
        return {}

    doi = extract_doi(parsed)
    if not doi:
        return {}

    message = await fetch_crossref(doi)
    if not message:
        return {}

    out: dict[str, Any] = {}
    if not parsed.metadata.get("title"):
        title = _first_text(message.get("title"))
        if title:
            out["title"] = title
    if not parsed.metadata.get("journal"):
        journal = _first_text(message.get("container-title"))
        if journal:
            out["journal"] = journal
    year = _extract_year(message)
    if year and not parsed.metadata.get("year"):
        out["year"] = year
    if not parsed.metadata.get("author"):
        author = _extract_authors(message)
        if author:
            out["author"] = author
    return out
