"""核心期刊最新论文 Feed：按方向定时拉取顶刊最新论文，入推荐候选池。

数据源：Crossref 官方期刊接口（api.crossref.org/journals/{issn}/works，按发表
日期倒序）——不用 OpenAlex（该 IP 突发后惩罚窗口长）、不抓网页、不含预印本。
期刊清单来自 journal_profiles 表（按 directions 关联方向）；首次拉取前用
Crossref /journals?query 按名称解析 ISSN 并落库（JournalProfile.issn）。

缓存：Redis `journal_feed:{direction}`，TTL 24h；由 Celery beat 每日刷新。
"""

import logging
from datetime import UTC, datetime
from typing import Any

from app.config import get_settings
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)
settings = get_settings()

FEED_CACHE_TTL_SECONDS = 86400
FEED_PER_JOURNAL = 8
_MAX_JOURNALS_PER_DIRECTION = 5
_CROSSREF_BASE = "https://api.crossref.org"


def feed_cache_key(direction: str) -> str:
    return f"journal_feed:{direction}"


async def _resolve_missing_issns(db: Any) -> int:
    """为缺 ISSN 的期刊档案按名称解析 ISSN（Crossref /journals?query）。

    逐条节流 + 即时落库；解析失败的档案跳过（下次任务重试）。
    """
    from sqlalchemy import select

    from app.models.journal import JournalProfile

    result = await db.execute(
        select(JournalProfile).where(JournalProfile.issn.is_(None))
    )
    profiles = list(result.scalars().all())
    if not profiles:
        return 0

    client = get_async_client()
    resolved = 0
    for profile in profiles:
        try:
            resp = await client.get(
                f"{_CROSSREF_BASE}/journals",
                params={"query": profile.name, "rows": 3},
                timeout=15.0,
            )
            resp.raise_for_status()
            # 注意：Crossref /journals 的 title 字段可能残缺（实测返回单字符），
            # 但相关度排序可靠——按名称查询直接取 top-1 的 ISSN。
            items = resp.json().get("message", {}).get("items", [])
            if items:
                issns = items[0].get("ISSN") or []
                if issns:
                    profile.issn = issns[0]
                    resolved += 1
            await db.commit()
        except Exception as exc:
            logger.warning("期刊 ISSN 解析失败 %s: %s", profile.name, exc)
        # Crossref 礼貌节流：Async Client 提供mailto更稳，这里固定间隔
        import asyncio

        await asyncio.sleep(1.0)
    return resolved


def _normalize_crossref_item(item: dict[str, Any], journal_name: str) -> dict[str, Any] | None:
    """把 Crossref journal works 条目归一化为统一论文记录。"""
    title = (item.get("title") or [""])[0].strip()
    if not title:
        return None
    doi = (item.get("DOI") or "").strip()
    issued = (item.get("issued") or {}).get("date-parts", [[]])
    year = issued[0][0] if issued and issued[0] else None
    return {
        "source": "crossref_feed",
        "paper_id": doi or title,
        "title": title,
        "authors": "",
        "abstract": "",
        "doi": doi,
        "url": f"https://doi.org/{doi}" if doi else "",
        "published_date": str(year) if year else "",
        "venue": journal_name,
        "cited_by_count": item.get("is-referenced-by-count", 0) or 0,
        "journal_feed": journal_name,
    }


async def refresh_direction_feed(direction: str, *, db: Any | None = None) -> int:
    """刷新单个方向的核心期刊 Feed（Crossref 按期刊 ISSN + 日期倒序）。

    返回缓存的文章数。任一期刊失败只记日志，不影响其余期刊。
    """
    from sqlalchemy import select

    from app.models.journal import JournalProfile
    from app.services.cache_service import get_search_cache

    own_db = db is None
    if own_db:
        from app.database import AsyncSessionLocal

        db = AsyncSessionLocal()

    try:
        resolved = await _resolve_missing_issns(db)

        result = await db.execute(
            select(JournalProfile).where(
                JournalProfile.directions.contains([direction]),
                JournalProfile.issn.isnot(None),
            )
        )
        profiles = list(result.scalars().all())[:_MAX_JOURNALS_PER_DIRECTION]
        if not profiles:
            logger.warning("方向 %s 无可用期刊档案（缺 ISSN）", direction)
            return 0
        if resolved:
            logger.info("期刊 ISSN 回填 %d 个", resolved)

        client = get_async_client()
        papers: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for profile in profiles:
            try:
                resp = await client.get(
                    f"{_CROSSREF_BASE}/journals/{profile.issn}/works",
                    params={
                        "sort": "published",
                        "order": "desc",
                        "rows": FEED_PER_JOURNAL,
                        "select": "title,DOI,issued,is-referenced-by-count",
                        "mailto": settings.openalex_mailto,
                    },
                    timeout=20.0,
                )
                resp.raise_for_status()
                items = resp.json().get("message", {}).get("items", [])
            except Exception as exc:
                logger.warning("期刊 Feed 拉取失败 %s: %s", profile.name, exc)
                continue
            import asyncio

            await asyncio.sleep(1.0)
            for item in items:
                paper = _normalize_crossref_item(item, profile.name)
                if paper is None:
                    continue
                pid = paper["paper_id"]
                if pid in seen_ids:
                    continue
                seen_ids.add(pid)
                papers.append(paper)

        cache = get_search_cache()
        await cache.set_json(
            feed_cache_key(direction),
            {"refreshed_at": datetime.now(UTC).isoformat(), "papers": papers},
            ttl=FEED_CACHE_TTL_SECONDS,
        )
        logger.info("方向 %s 期刊 Feed 刷新完成：%d 篇", direction, len(papers))
        return len(papers)
    finally:
        if own_db:
            await db.close()


async def get_direction_feed(direction: str, limit: int = 8) -> list[dict[str, Any]]:
    """读取方向期刊 Feed 缓存（可能为空/过期——刷新由 beat 负责）。"""
    from app.services.cache_service import get_search_cache

    cached = await get_search_cache().get_json(feed_cache_key(direction))
    if not cached or not isinstance(cached.get("papers"), list):
        return []
    return cached["papers"][:limit]
