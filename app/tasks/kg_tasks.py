"""知识图谱抽取任务（F3）：文档解析完成后异步入队。"""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from pgvector.asyncpg import register_vector
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.services import document_service, kg_service, llm_profile_service
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)
settings = get_settings()


def _create_task_engine():
    """每个任务独立引擎（NullPool），避免连接跨事件循环复用。"""
    engine = create_async_engine(
        settings.database_url,
        echo=settings.debug,
        future=True,
        poolclass=NullPool,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _register_vector(dbapi_conn, connection_record) -> None:
        dbapi_conn.run_async(register_vector)

    return engine


@celery_app.task(bind=True, max_retries=1, default_retry_delay=15)
def extract_kg(self, document_id: str) -> dict:
    """抽取一篇文献的知识图谱；失败重试一次，仍失败只记录不抛。"""
    engine = _create_task_engine()
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _run() -> dict:
        # worker 进程内先同步生效档案再调 LLM（模型档案方案 A）
        try:
            await llm_profile_service.apply_to_settings()
        except Exception:
            logger.warning("同步模型档案失败，沿用当前配置", exc_info=True)

        try:
            async with session_factory() as db:
                document = await document_service.get_document_by_id(db, UUID(document_id))
                if document is None:
                    return {"ok": False, "error": "document not found"}
                if document.is_temporary:
                    return {"ok": False, "skipped": "temporary document"}
                result = await kg_service.extract_document(db, document)
                logger.info("kg extract document=%s result=%s", document_id, result)
                return result
        finally:
            # 必须在同一个事件循环里 dispose；另起 asyncio.run 会再次踩跨 loop
            await engine.dispose()

    try:
        return asyncio.run(_run())
    except Exception as exc:  # noqa: BLE001 —— 抽取失败不能影响文档主流程
        logger.exception("kg extract task failed document=%s", document_id)
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
