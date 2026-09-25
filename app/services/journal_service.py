"""期刊档案服务。

用于维护顶刊顶会的结构化元数据，支持期刊推荐、venue 等级判断和论文质量分析。
"""

import logging
import re
from typing import Any

import sqlalchemy as sa
from sqlalchemy import cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.constants import TOP_VENUES, VENUE_ALIASES
from app.models.journal import JournalProfile
from app.services.cache_service import build_search_cache_key, get_search_cache
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)

_OPENALEX_SOURCES_URL = "https://api.openalex.org/sources"
_LIVE_SEARCH_CACHE_TTL = 24 * 3600  # 实时检索结果缓存 24 小时

# OpenAlex source type → 中文期刊类型标签
_SOURCE_TYPE_LABELS: dict[str, str] = {
    "journal": "期刊",
    "conference": "会议",
    "book series": "丛书",
    "repository": "知识库",
    "ebook platform": "电子书平台",
}

# 常见期刊简写 → 全称。OpenAlex 只索引部分官方缩写（tpami、cvpr 等），
#  initials 型简写（eswa、tip 这类）查不到，本地兜底扩展后重查。
# 仅在 OpenAlex 直查无结果时启用，避免劫持 tip、ins 等普通单词查询。
_JOURNAL_ABBREVIATIONS: dict[str, str] = {
    "eswa": "Expert Systems with Applications",
    "kbs": "Knowledge-Based Systems",
    "ins": "Information Sciences",
    "tip": "IEEE Transactions on Image Processing",
    "pami": "IEEE Transactions on Pattern Analysis and Machine Intelligence",
    "tpami": "IEEE Transactions on Pattern Analysis and Machine Intelligence",
    "tcsvt": "IEEE Transactions on Circuits and Systems for Video Technology",
    "tmm": "IEEE Transactions on Multimedia",
    "tnnls": "IEEE Transactions on Neural Networks and Learning Systems",
    "tmi": "IEEE Transactions on Medical Imaging",
    "media": "Medical Image Analysis",
    "jbhi": "IEEE Journal of Biomedical and Health Informatics",
    "pr": "Pattern Recognition",
    "nca": "Neural Computing and Applications",
    "cviu": "Computer Vision and Image Understanding",
    "ivc": "Image and Vision Computing",
    "jvcir": "Journal of Visual Communication and Image Representation",
    "mva": "Machine Vision and Applications",
}

_ISSN_PATTERN = re.compile(r"^\d{4}-\d{3}[\dXx]$")


def _normalize_openalex_source(item: dict[str, Any]) -> dict[str, Any]:
    """把 OpenAlex source 记录标准化为实时检索结果条目。"""
    stats = item.get("summary_stats") or {}
    citedness = stats.get("2yr_mean_citedness")
    source_type = item.get("type") or ""
    return {
        "name": item.get("display_name") or "",
        "type": source_type,
        "type_label": _SOURCE_TYPE_LABELS.get(source_type, source_type or "未知"),
        "issn": item.get("issn") or [],
        "works_count": item.get("works_count") or 0,
        "mean_citedness": round(citedness, 2) if isinstance(citedness, int | float) else None,
        "homepage_url": item.get("homepage_url") or "",
        "is_in_doaj": bool(item.get("is_in_doaj")),
    }


async def search_journals_live(query: str, limit: int = 10) -> dict[str, Any]:
    """通过 OpenAlex Sources API 实时检索期刊/会议元数据。

    支持三种输入：期刊/会议名称、ISSN（如 1057-7149）、常见简写（如 eswa，
    直查无结果时按本地简写表扩展后重查）。结果按查询缓存 24 小时；
    外部 API 失败时抛出异常，由调用方降级处理。

    Returns:
        {"results": [...], "expanded_query": 简写扩展后的查询或 None}
    """
    query = query.strip()
    if not query:
        return {"results": [], "expanded_query": None}

    cache_key = build_search_cache_key("journal_live:v2", query.lower())
    cached = await get_search_cache().get_json(cache_key)
    if cached and isinstance(cached.get("results"), list):
        return {"results": cached["results"], "expanded_query": cached.get("expanded_query")}

    results = await _query_openalex_sources(query, limit)
    expanded_query: str | None = None
    if not results:
        expansion = _JOURNAL_ABBREVIATIONS.get(query.lower())
        if expansion:
            results = await _query_openalex_sources(expansion, limit)
            if results:
                expanded_query = expansion

    await get_search_cache().set_json(
        cache_key,
        {"results": results, "expanded_query": expanded_query},
        ttl=_LIVE_SEARCH_CACHE_TTL,
    )
    return {"results": results, "expanded_query": expanded_query}


async def _query_openalex_sources(query: str, limit: int) -> list[dict[str, Any]]:
    """查询 OpenAlex Sources API 并标准化结果。"""
    params: dict[str, Any] = {
        "per-page": max(1, min(limit, 25)),
        "mailto": "admin@example.com",
    }
    if _ISSN_PATTERN.match(query):
        params["filter"] = f"issn:{query.upper()}"
    else:
        params["search"] = query
    settings = get_settings()
    if settings.openalex_api_key:
        params["api_key"] = settings.openalex_api_key

    client = get_async_client()
    response = await client.get(_OPENALEX_SOURCES_URL, params=params)
    response.raise_for_status()
    return [
        _normalize_openalex_source(item)
        for item in response.json().get("results", [])
    ]

# 内置的期刊元数据（第一版从 constants.py 初始化，后续可扩展）
# CCF 等级映射：从 venue 名称推断
_CCF_TIERS: dict[str, str] = {
    # CCF-A 计算机视觉
    "CVPR": "CCF-A",
    "ICCV": "CCF-A",
    "ECCV": "CCF-A",
    "NeurIPS": "CCF-A",
    "ICML": "CCF-A",
    "ICLR": "CCF-A",
    "AAAI": "CCF-A",
    "IJCAI": "CCF-A",
    "KDD": "CCF-A",
    # CCF-B
    "ICDM": "CCF-B",
    "SDM": "CCF-B",
    "CIKM": "CCF-B",
    "MICCAI": "CCF-B",
    "IPMI": "CCF-B",
    # CCF-C
    "ISBI": "CCF-C",
    "MIDL": "CCF-C",
    # CCF-A 期刊（仅限 CCF 官方认可的 CS 领域期刊）
    "IEEE Transactions on Pattern Analysis and Machine Intelligence": "CCF-A",
    "International Journal of Computer Vision": "CCF-A",
    "IEEE Transactions on Image Processing": "CCF-A",
    "IEEE Transactions on Knowledge and Data Engineering": "CCF-A",
    "Journal of Machine Learning Research": "CCF-A",
    # CCF-B 期刊
    "IEEE Transactions on Neural Networks and Learning Systems": "CCF-B",
    "Pattern Recognition": "CCF-B",
    "ACM Transactions on Knowledge Discovery from Data": "CCF-B",
    "Data Mining and Knowledge Discovery": "CCF-B",
    "Machine Learning": "CCF-B",
    "IEEE Transactions on Cybernetics": "CCF-B",
    "Neural Networks": "CCF-B",
    "IEEE Transactions on Medical Imaging": "CCF-B",
    "Medical Image Analysis": "CCF-B",
    # 注意：Nature/Science 等综合期刊不在 CCF 体系内，归类为中科院一区（SCI-Q1）
    "Nature Methods": "SCI-Q1",
    "Nature Medicine": "SCI-Q1",
    "Nature Machine Intelligence": "SCI-Q1",
    "Nature Communications": "SCI-Q1",
    "Nature": "SCI-Q1",
    "Science": "SCI-Q1",
    "Science Advances": "SCI-Q1",
    "The Lancet Digital Health": "SCI-Q1",
    # 其他常见 SCI-Q1 / 中科院一区期刊
    "IEEE Transactions on Biomedical Engineering": "SCI-Q1",
    "NeuroImage": "SCI-Q1",
    "Radiology": "SCI-Q1",
}

# 官方 URL 模板
_JOURNAL_URLS: dict[str, str] = {
    "CVPR": "https://ieeexplore.ieee.org/xpl/conhome/1000147/all-proceedings",
    "ICCV": "https://ieeexplore.ieee.org/xpl/conhome/1000149/all-proceedings",
    "ECCV": "https://link.springer.com/conference/eccv",
    "NeurIPS": "https://neurips.cc/",
    "ICML": "https://icml.cc/",
    "ICLR": "https://iclr.cc/",
    "AAAI": "https://www.aaai.org/",
    "IJCAI": "https://www.ijcai.org/",
    "KDD": "https://kdd.org/",
    "IEEE Transactions on Pattern Analysis and Machine Intelligence": "https://ieeexplore.ieee.org/xpl/RecentIssue.jsp?punumber=34",
    "International Journal of Computer Vision": "https://link.springer.com/journal/11263",
    "IEEE Transactions on Image Processing": "https://ieeexplore.ieee.org/xpl/RecentIssue.jsp?punumber=83",
    "IEEE Transactions on Neural Networks and Learning Systems": "https://ieeexplore.ieee.org/xpl/RecentIssue.jsp?punumber=5962385",
    "Pattern Recognition": "https://www.sciencedirect.com/journal/pattern-recognition",
    "IEEE Transactions on Knowledge and Data Engineering": "https://ieeexplore.ieee.org/xpl/RecentIssue.jsp?punumber=69",
    "Medical Image Analysis": "https://www.sciencedirect.com/journal/medical-image-analysis",
    "IEEE Transactions on Medical Imaging": "https://ieeexplore.ieee.org/xpl/RecentIssue.jsp?punumber=42",
    "Nature": "https://www.nature.com/",
    "Science": "https://www.science.org/",
    "Nature Communications": "https://www.nature.com/ncomms/",
}

# 学科分类
_CATEGORIES: dict[str, str] = {
    "object_detection": "计算机视觉",
    "medical_segmentation": "医学图像处理",
    "traditional_clustering": "数据挖掘",
    "deep_clustering": "机器学习",
}


async def seed_journals_from_constants(db: AsyncSession) -> int:
    """从 constants.py 的 TOP_VENUES 初始化期刊档案。

    Returns:
        新增或更新的期刊数量
    """
    # 第一步：按 venue 名称聚合方向和元数据
    venue_data: dict[str, dict[str, Any]] = {}
    for direction, venues in TOP_VENUES.items():
        category = _CATEGORIES.get(direction, "")
        for venue in venues:
            if venue not in venue_data:
                aliases = [alias for alias, standard in VENUE_ALIASES.items() if standard == venue]
                venue_data[venue] = {
                    "aliases": aliases,
                    "directions": [direction],
                    "category": category,
                    "tier": _CCF_TIERS.get(venue),
                    "official_url": _JOURNAL_URLS.get(venue),
                }
            else:
                if direction not in venue_data[venue]["directions"]:
                    venue_data[venue]["directions"].append(direction)

    if not venue_data:
        return 0

    # 第二步：查询已存在的档案
    venue_names = list(venue_data.keys())
    result = await db.execute(select(JournalProfile).where(JournalProfile.name.in_(venue_names)))
    existing_map: dict[str, JournalProfile] = {j.name: j for j in result.scalars().all()}

    count = 0
    for venue, data in venue_data.items():
        existing = existing_map.get(venue)
        if existing is None:
            profile = JournalProfile(
                name=venue,
                aliases=data["aliases"],
                tier=data["tier"],
                directions=data["directions"],
                category=data["category"],
                official_url=data["official_url"],
                is_top_venue=True,
                extra_metadata={"source": "constants"},
            )
            db.add(profile)
            count += 1
        else:
            # 合并方向
            merged_directions = list(existing.directions or [])
            for d in data["directions"]:
                if d not in merged_directions:
                    merged_directions.append(d)
            existing.directions = merged_directions

            # 补充其他字段
            if data["aliases"] and not existing.aliases:
                existing.aliases = data["aliases"]
            if data["tier"] and not existing.tier:
                existing.tier = data["tier"]
            if data["official_url"] and not existing.official_url:
                existing.official_url = data["official_url"]
            if data["category"] and not existing.category:
                existing.category = data["category"]
            count += 1

    await db.commit()
    logger.info("已初始化 %d 个期刊档案", count)
    return count


async def get_journals(
    db: AsyncSession,
    direction: str | None = None,
    tier: str | None = None,
    query: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[JournalProfile], int]:
    """筛选期刊列表并返回总数。"""
    stmt = select(JournalProfile)

    if direction:
        stmt = stmt.where(JournalProfile.directions.contains([direction]))
    if tier:
        stmt = stmt.where(JournalProfile.tier == tier)
    if query:
        pattern = f"%{query}%"
        stmt = stmt.where(
            JournalProfile.name.ilike(pattern)
            | cast(JournalProfile.aliases, sa.Text).ilike(pattern)
        )

    # 总数
    count_result = await db.execute(select(sa.func.count()).select_from(stmt.subquery()))
    total = count_result.scalar() or 0

    # 分页
    stmt = stmt.order_by(JournalProfile.name).limit(limit).offset(offset)
    result = await db.execute(stmt)
    journals = list(result.scalars().all())

    return journals, total


async def match_journal(db: AsyncSession, venue_name: str | None) -> JournalProfile | None:
    """根据 venue 名称匹配期刊档案（支持别名）。"""
    if not venue_name:
        return None

    venue_lower = venue_name.strip().lower()

    # 1. 精确匹配 name
    result = await db.execute(select(JournalProfile).where(JournalProfile.name.ilike(venue_name)))
    journal = result.scalar_one_or_none()
    if journal:
        return journal

    # 2. 别名匹配（使用 JSONB 包含查询不够灵活，这里全表扫描但数据量小）
    result = await db.execute(select(JournalProfile))
    for j in result.scalars().all():
        if venue_lower == j.name.lower():
            return j
        for alias in j.aliases or []:
            if venue_lower == alias.lower():
                return j

    # 3. 子串匹配（要求匹配比例 ≥ 75%，防止 "Nature" 误匹配 "Nature Nanotechnology"，
    #    "Pattern Recognition" 误匹配 "Pattern Recognition Letters" 等情况）
    result = await db.execute(select(JournalProfile))
    for j in result.scalars().all():
        name_lower = j.name.lower()
        if name_lower in venue_lower:
            if len(name_lower) / len(venue_lower) >= 0.75:
                return j
        elif venue_lower in name_lower:
            if len(venue_lower) / len(name_lower) >= 0.75:
                return j
        for alias in j.aliases or []:
            alias_lower = alias.lower()
            if alias_lower in venue_lower:
                if len(alias_lower) / len(venue_lower) >= 0.75:
                    return j
            elif venue_lower in alias_lower:
                if len(venue_lower) / len(alias_lower) >= 0.75:
                    return j

    return None


async def get_journal_tier(db: AsyncSession, venue_name: str | None) -> str | None:
    """返回期刊等级，用于推荐打分和质量分析。"""
    journal = await match_journal(db, venue_name)
    return journal.tier if journal else None


def score_venue_quality(tier: str | None) -> float:
    """根据期刊等级返回质量分数（0-1）。"""
    if not tier:
        return 0.3
    tier_scores: dict[str, float] = {
        "CCF-A": 1.0,
        "CCF-B": 0.8,
        "CCF-C": 0.6,
        "SCI-Q1": 0.95,
        "SCI-Q2": 0.8,
        "SCI-Q3": 0.6,
        "SCI-Q4": 0.4,
    }
    return tier_scores.get(tier.upper() if tier else "", 0.3)


async def list_distinct_tiers(db: AsyncSession) -> list[str]:
    """返回所有可用的期刊等级（用于筛选器）。"""
    result = await db.execute(
        select(JournalProfile.tier).where(JournalProfile.tier.isnot(None)).distinct()
    )
    return sorted([row[0] for row in result.all() if row[0]])
