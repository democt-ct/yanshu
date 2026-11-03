"""引用格式导出（PLAN-功能演进 F1）：学术论文的 BibTeX 与 GB/T 7714 纯格式化。

输入是搜索/收藏链路的论文 dict（title/authors 逗号串/year 或 published_date/
venue/doi/url）。所有字段都可能缺失：格式化永远有兜底输出，绝不抛异常——
毕设引用是刚需，缺字段时宁可输出简式也不让按钮报错。
"""

from __future__ import annotations

import re
from typing import Any

_BIBTEX_KEY_SAFE = re.compile(r"[^A-Za-z0-9]")
_YEAR_RE = re.compile(r"\d{4}")


def _paper_year(paper: dict[str, Any]) -> str:
    for key in ("year", "published_date"):
        value = paper.get(key)
        if not value:
            continue
        match = _YEAR_RE.search(str(value))
        if match:
            return match.group(0)
    return ""


def _paper_authors(paper: dict[str, Any]) -> list[str]:
    """authors 是 ", " 连接的字符串（OpenAlex/S2 归一后的产物），拆回列表。"""
    raw = str(paper.get("authors") or "").strip()
    if not raw:
        return []
    return [a.strip() for a in raw.split(",") if a.strip()]


def _bibtex_key(paper: dict[str, Any], year: str) -> str:
    """BibTeX cite key：第一作者姓 + 年 + 标题首词；无作者退化为标题+年。"""
    authors = _paper_authors(paper)
    title_words = _BIBTEX_KEY_SAFE.sub(" ", str(paper.get("title") or "")).split()
    title_head = title_words[0] if title_words else "notitle"
    if authors:
        # 检索数据多为西文姓名序（姓在前），取第一个词；纯安全字符
        first = _BIBTEX_KEY_SAFE.sub("", authors[0].split()[0])
        if first:
            return f"{first}{year}{title_head}".lower()
    return f"{title_head}{year}".lower()


def paper_to_bibtex(paper: dict[str, Any]) -> str:
    """单篇论文 → BibTeX 条目（venue 有值 @article，否则 @misc）。"""
    title = str(paper.get("title") or "").strip() or "Untitled"
    year = _paper_year(paper)
    venue = str(paper.get("venue") or "").strip()
    authors = _paper_authors(paper)
    doi = str(paper.get("doi") or "").strip()
    url = str(paper.get("url") or "").strip()

    entry_type = "article" if venue else "misc"
    key = _bibtex_key(paper, year)
    lines = [f"@{entry_type}{{{key},"]
    lines.append(f"  title = {{{title}}},")
    if authors:
        author_expr = " and ".join(authors)
        lines.append(f"  author = {{{author_expr}}},")
    if year:
        lines.append(f"  year = {{{year}}},")
    if venue:
        lines.append(f"  journal = {{{venue}}},")
    if doi:
        lines.append(f"  doi = {{{doi}}},")
    if url:
        lines.append(f"  url = {{{url}}},")
    lines.append("}")
    return "\n".join(lines)


def paper_to_gbt7714(paper: dict[str, Any]) -> str:
    """单篇论文 → GB/T 7714 参考文献条目（不含序号）。

    作者超过 3 人取前 3 加"等"；有刊名用 [J]，否则按电子资源 [EB/OL]。
    西文姓名不做姓前倒装（元数据只有展示名，解析姓名风险大于收益）。
    """
    title = str(paper.get("title") or "").strip() or "Untitled"
    year = _paper_year(paper)
    venue = str(paper.get("venue") or "").strip()
    authors = _paper_authors(paper)
    doi = str(paper.get("doi") or "").strip()
    url = str(paper.get("url") or "").strip()

    parts: list[str] = []
    if authors:
        shown = authors[:3]
        author_text = ", ".join(shown)
        if len(authors) > 3:
            author_text += ", 等"
        parts.append(f"{author_text}.")
    type_mark = "[J]" if venue else "[EB/OL]"
    parts.append(f"{title}{type_mark}.")
    if venue:
        # 期刊：刊名, 年. URL（URL 可选，年份只出现一次）
        parts.append(f"{venue}, {year}." if year else f"{venue}.")
        if url:
            parts.append(url.rstrip(".") + ".")
    elif url:
        # 电子资源：URL, 年份（GB/T 7714 访问日期口径从简）
        parts.append(f"{url.rstrip('.')}, {year}." if year else url.rstrip(".") + ".")
    elif year:
        parts.append(f"{year}.")
    if doi:
        parts.append(f"DOI: {doi}.")
    return " ".join(parts)


def annotate_citations(papers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给论文 dict 就地补 citation_bibtex / citation_gbt7714 两个字段。"""
    for paper in papers:
        if isinstance(paper, dict):
            paper["citation_bibtex"] = paper_to_bibtex(paper)
            paper["citation_gbt7714"] = paper_to_gbt7714(paper)
    return papers
