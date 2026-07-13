"""期刊档案服务。

用于维护顶刊顶会的结构化元数据，支持期刊推荐、venue 等级判断和论文质量分析。
"""

import logging
from typing import Any

import sqlalchemy as sa
from sqlalchemy import cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import TOP_VENUES, VENUE_ALIASES
from app.models.journal import JournalProfile

logger = logging.getLogger(__name__)

# 内置的期刊元数据（第一版从 constants.py 初始化，后续可扩展）
# CCF 等级映射：从 venue 名称推断
_CCF_TIERS: dict[str, str] = {
    "CVPR": "CCF-A",
    "ICCV": "CCF-A",
    "ECCV": "CCF-A",
    "NeurIPS": "CCF-A",
    "ICML": "CCF-A",
    "ICLR": "CCF-A",
    "AAAI": "CCF-A",
    "IJCAI": "CCF-A",
    "KDD": "CCF-A",
    "ICDM": "CCF-B",
    "SDM": "CCF-B",
    "CIKM": "CCF-B",
    "MICCAI": "CCF-B",
    "IPMI": "CCF-B",
    "ISBI": "CCF-C",
    "MIDL": "CCF-C",
    "IEEE Transactions on Pattern Analysis and Machine Intelligence": "CCF-A",
    "International Journal of Computer Vision": "CCF-A",
    "IEEE Transactions on Image Processing": "CCF-A",
    "IEEE Transactions on Neural Networks and Learning Systems": "CCF-B",
    "Pattern Recognition": "CCF-B",
    "IEEE Transactions on Knowledge and Data Engineering": "CCF-A",
    "ACM Transactions on Knowledge Discovery from Data": "CCF-B",
    "Data Mining and Knowledge Discovery": "CCF-B",
    "Journal of Machine Learning Research": "CCF-A",
    "Machine Learning": "CCF-B",
    "IEEE Transactions on Cybernetics": "CCF-B",
    "Neural Networks": "CCF-B",
    "IEEE Transactions on Medical Imaging": "CCF-B",
    "Medical Image Analysis": "CCF-B",
    "Nature Methods": "CCF-A",
    "Nature Medicine": "CCF-A",
    "Nature": "CCF-A",
    "Science": "CCF-A",
    "Nature Communications": "CCF-A",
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

    # 3. 子串匹配
    result = await db.execute(select(JournalProfile))
    for j in result.scalars().all():
        name_lower = j.name.lower()
        if name_lower in venue_lower or venue_lower in name_lower:
            return j
        for alias in j.aliases or []:
            alias_lower = alias.lower()
            if alias_lower in venue_lower or venue_lower in alias_lower:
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
