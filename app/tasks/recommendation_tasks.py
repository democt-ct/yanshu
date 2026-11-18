"""推荐规则离线富化 Celery 任务。"""

import asyncio
import logging

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import get_settings
from app.constants import DIRECTION_LABELS, TOP_VENUES
from app.database import create_fresh_engine
from app.services import llm_profile_service
from app.services.recommendation_enrichment_service import (
    enrich_direction_profile,
    enrich_venue_aliases,
)
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)
settings = get_settings()


async def _enrich_all_async() -> dict[str, int]:
    """异步执行所有离线富化操作。"""
    if not settings.recommendation_offline_enrichment_enabled:
        logger.info("离线 LLM 富化未启用，跳过")
        return {"direction_profiles": 0, "venue_aliases": 0}

    # worker 进程内先同步生效档案再调 LLM（模型档案方案 A）
    try:
        await llm_profile_service.apply_to_settings()
    except Exception:
        logger.warning("同步模型档案失败，沿用当前配置", exc_info=True)

    # 每次任务独立 NullPool engine：避免全局连接池跨事件循环复用
    engine = create_fresh_engine()
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            direction_count = 0
            for direction, label in DIRECTION_LABELS.items():
                profile = await enrich_direction_profile(db, direction, label)
                if profile is not None:
                    direction_count += 1

            # 收集所有方向的顶刊顶会名称，用于生成别名
            all_top_venues: list[str] = []
            seen_venues: set[str] = set()
            for venues in TOP_VENUES.values():
                for venue in venues:
                    if venue not in seen_venues:
                        seen_venues.add(venue)
                        all_top_venues.append(venue)

            alias_count = await enrich_venue_aliases(db, all_top_venues)
    finally:
        await engine.dispose()

    return {
        "direction_profiles": direction_count,
        "venue_aliases": alias_count,
    }


@celery_app.task(bind=True, max_retries=2, default_retry_delay=300)
def enrich_recommendation_rules(self) -> dict[str, int]:
    """定期离线富化推荐规则（方向术语、venue 别名）。

    该任务在后台运行，不影响在线推荐延迟。
    """
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(_enrich_all_async())
        finally:
            loop.close()
    except Exception as exc:
        logger.exception("离线富化推荐规则失败")
        raise self.retry(exc=exc) from exc

async def _refresh_all_feeds_async() -> dict[str, int]:
    """刷新全部研究方向的核心期刊 Feed。"""
    from app.constants import RESEARCH_DIRECTIONS
    from app.services.journal_feed_service import refresh_direction_feed

    counts: dict[str, int] = {}
    # 每个方向一个短会话（NullPool）：避免线程池里的全局连接跨 loop 复用
    engine = create_fresh_engine()
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        for direction in RESEARCH_DIRECTIONS:
            key = direction[0]
            try:
                async with session_factory() as db:
                    counts[key] = await refresh_direction_feed(key, db=db)
            except Exception as exc:
                logger.exception("方向 %s 期刊 Feed 刷新失败: %s", key, exc)
                counts[key] = 0
    finally:
        await engine.dispose()
    return counts


@celery_app.task(bind=True, max_retries=1, default_retry_delay=600)
def refresh_journal_feeds(self) -> dict[str, int]:
    """每日拉取各方向核心期刊最新论文，写入推荐候选池缓存。"""
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(_refresh_all_feeds_async())
        finally:
            loop.close()
    except Exception as exc:
        logger.exception("期刊 Feed 刷新任务失败: %s", exc)
        raise

