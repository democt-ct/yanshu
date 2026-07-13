"""推荐规则离线富化 Celery 任务。"""

import asyncio
import logging

from app.config import get_settings
from app.constants import DIRECTION_LABELS, TOP_VENUES
from app.database import AsyncSessionLocal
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

    async with AsyncSessionLocal() as db:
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
