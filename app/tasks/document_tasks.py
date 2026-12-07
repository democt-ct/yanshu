"""文档处理异步任务。

Celery worker 中 asyncpg 连接池与 prefork 不兼容的解决方案：
- 使用 NullPool（禁用连接池），每次任务独立连接
- 使用 asyncio.new_event_loop() 确保每个任务有独立的事件循环
- 任务结束后显式关闭引擎和 loop
"""

import asyncio
import logging
from pathlib import Path

from pgvector.asyncpg import register_vector
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.services import document_service, llm_profile_service, wiki_service
from app.services.document_parser import parse_document, sanitize_control_chars
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)
settings = get_settings()


def _create_task_engine():
    """为每个 Celery 任务创建独立引擎（NullPool，无连接复用）。"""
    engine = create_async_engine(
        settings.database_url,
        echo=settings.debug,
        future=True,
        poolclass=NullPool,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _register_vector(dbapi_conn, connection_record) -> None:
        """注册 pgvector 向量类型适配器。"""
        dbapi_conn.run_async(register_vector)

    return engine


async def _mark_document_failed(
    document_id: str,
    error_message: str,
    engine,
    async_session_local,
) -> None:
    """将文献标记为失败，用于任务最终失败或状态更新异常时的兜底。"""
    try:
        async with async_session_local() as db:
            document = await document_service.get_document_by_id(
                db, __import__("uuid").UUID(document_id)
            )
            if document is None:
                return
            if document.status in {"completed", "failed"}:
                return
            document.status = "failed"
            document.processing_step = "failed"
            document.processing_progress = 0
            document.error_message = error_message
            await db.commit()
    except Exception:
        logger.exception("兜底标记文献失败状态失败: %s", document_id)


async def _process_document_async(document_id: str) -> dict:
    """异步执行文档处理（含 Wiki 生成）。

    临时文档（AI 问答区上传）只做基础解析验证，不分块、不 embedding、不生成 Wiki，
    因为它们仅用于单次精读分析，retrieve_full_document 会重解析原文件。

    正式文档（文献库上传）走完整流水线：解析→分块→embedding→Wiki，支持跨文献检索。
    """
    # Celery worker 是独立进程：干活前先同步一次生效档案（模型档案方案 A）
    try:
        await llm_profile_service.apply_to_settings()
    except Exception:
        logger.warning("同步模型档案失败，沿用当前配置", exc_info=True)

    engine = _create_task_engine()
    async_session_local = async_sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
        class_=AsyncSession,
    )
    try:
        async with async_session_local() as db:
            document = await document_service.get_document_by_id(
                db, __import__("uuid").UUID(document_id)
            )
            if document is None:
                raise ValueError(f"文献不存在: {document_id}")

            # 开始处理，重置状态与错误信息
            document.status = "processing"
            document.error_message = None
            await db.commit()

            try:
                # 临时文档（AI 问答区上传）：只做解析验证，跳过分块和 Wiki
                if document.is_temporary:
                    # 验证文件可解析，设置标题/期刊元数据
                    parsed = parse_document(Path(document.file_path), document.file_type)
                    if not document.title and parsed.metadata.get("title"):
                        document.title = parsed.metadata["title"][:255]
                    if not document.journal and parsed.metadata.get("journal"):
                        document.journal = parsed.metadata["journal"][:255]
                    document.status = "completed"
                    document.chunk_count = 0  # 临时文档不分块
                    await db.commit()
                    return {
                        "document_id": document_id,
                        "status": "completed",
                        "chunk_count": 0,
                        "note": "temporary document: parsing only, no chunking",
                    }

                # 正式文档：完整流水线（分块+embedding+审核+Wiki）
                await document_service.process_and_store_document(db, document)

                # 动态语义自动归类：上传时未手动指定分组的正式文档，自动匹配已有分组或受控新建领域分组
                if not document.is_temporary and document.library_id is None:
                    from app.services.document_auto_classify_service import (
                        auto_classify_document,
                    )

                    await auto_classify_document(db, document)

                # 纯个人知识库：共享池停用，跳过方向审核
                if document.visibility == "shared":
                    from app.services.document_audit_service import (
                        audit_document_direction,
                    )

                    await audit_document_direction(db, document)
                # 内容安全不过关的文档不得进入方向共享池（即使方向审核通过）
                if document.visibility == "shared" and document.content_safety in (
                    "unsafe_image",
                    "sensitive_text",
                ):
                    document.review_status = "rejected_safety"
                    document.review_reason = (
                        document.review_reason or "内容安全检测未通过，禁止共享"
                    )
                await db.commit()

                # 知识图谱抽取（F3）：解析完成后异步入队，失败不影响文档主流程
                if not document.is_temporary:
                    try:
                        from app.tasks.kg_tasks import extract_kg

                        extract_kg.delay(document_id)
                    except Exception:
                        logger.warning("知识图谱抽取入队失败: %s", document_id, exc_info=True)

                # 知识卡片模式：不再为每篇文献自动生成 Wiki 页。
                # 只保留用户主动“笔记/对话 → 知识卡片”（analysis 页），
                # 避免每篇文献多跑一次 LLM 和一堆没人看的实体/主题页。

                return {
                    "document_id": document_id,
                    "status": "completed",
                    "chunk_count": document.chunk_count,
                    "review_status": document.review_status,
                }
            except Exception as exc:
                # 处理失败：立即更新状态，便于前端看到失败原因
                error_message = str(exc)
                document.status = "failed"
                document.processing_step = "failed"
                document.error_message = error_message
                await db.commit()
                raise
    except Exception:
        logger.exception("处理文献失败: %s", document_id)
        raise
    finally:
        await engine.dispose()


@celery_app.task(bind=True, max_retries=1, default_retry_delay=10)
def regenerate_wiki(self, document_id: str) -> dict:
    """重新生成某篇文献的 Wiki 页面（不重新分块/embedding）。

    Wiki 生成（尤其长文献的 map-reduce 分析）包含多次 LLM 调用，属于长任务，
    必须在 worker 中执行，不能在 HTTP 请求内完成。
    """

    async def _run() -> dict:
        # worker 进程内先同步生效档案再调 LLM（模型档案方案 A）
        try:
            await llm_profile_service.apply_to_settings()
        except Exception:
            logger.warning("同步模型档案失败，沿用当前配置", exc_info=True)

        engine = _create_task_engine()
        async_session_local = async_sessionmaker(
            bind=engine,
            autocommit=False,
            autoflush=False,
            expire_on_commit=False,
            class_=AsyncSession,
        )
        try:
            async with async_session_local() as db:
                document = await document_service.get_document_by_id(
                    db, __import__("uuid").UUID(document_id)
                )
                if document is None:
                    raise ValueError(f"文献不存在: {document_id}")
                parsed = parse_document(Path(document.file_path), document.file_type)
                pages = await wiki_service.ingest_document(
                    db, document, sanitize_control_chars(parsed.text)
                )
                return {
                    "document_id": document_id,
                    "wiki_pages_count": len(pages),
                }
        finally:
            await engine.dispose()

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(_run())
        finally:
            loop.close()
    except Exception as exc:
        if self.request.retries >= self.max_retries:
            logger.error("Wiki 重建最终失败: %s: %s", document_id, exc)
            raise
        logger.warning("Wiki 重建失败，将重试: %s: %s", document_id, exc)
        raise self.retry(exc=exc) from exc


@celery_app.task(bind=True, max_retries=3, default_retry_delay=10)
def process_document(self, document_id: str) -> dict:
    """处理文献：解析、分块、嵌入、存储。

    Args:
        document_id: 文献 ID

    Returns:
        处理结果
    """
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result = loop.run_until_complete(_process_document_async(document_id))
            return result
        finally:
            loop.close()
    except Exception as exc:
        is_final_retry = self.request.retries >= self.max_retries
        if is_final_retry:
            logger.error("文献处理达到最大重试次数，最终标记为失败: %s", document_id)
            try:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                engine = _create_task_engine()
                async_session_local = async_sessionmaker(
                    bind=engine,
                    autocommit=False,
                    autoflush=False,
                    expire_on_commit=False,
                    class_=AsyncSession,
                )
                try:
                    loop.run_until_complete(
                        _mark_document_failed(document_id, str(exc), engine, async_session_local)
                    )
                finally:
                    loop.run_until_complete(engine.dispose())
                    loop.close()
            except Exception:
                logger.exception("最终失败兜底处理异常: %s", document_id)
        else:
            logger.warning(
                "Celery 任务处理文献失败，将在 %ss 后重试 (第 %s/%s 次): %s",
                self.default_retry_delay,
                self.request.retries + 1,
                self.max_retries,
                document_id,
            )
        raise self.retry(exc=exc) from exc
