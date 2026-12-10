"""文献数据库操作服务。"""

import logging
import re
from pathlib import Path
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from app.config import get_settings
from app.models.document import Document
from app.models.document_chunk import DocumentChunk
from app.models.document_share import DocumentShare
from app.services.document_parser import (
    DocumentParseError,
    parse_document,
    sanitize_control_chars,
)
from app.services.embedding_service import embed_texts

logger = logging.getLogger(__name__)
settings = get_settings()

# 知识库列表页顶部的四大标准类别筛选桶
DOC_CATEGORY_BUCKETS: tuple[tuple[str, str], ...] = (
    ("paper", "学术论文"),
    ("spec", "规范与手册"),
    ("sheet", "数据表格"),
    ("other", "资料与图像"),
)

_SPEC_KEYWORDS_RE = re.compile(
    r"(规范|标准|规程|手册|制度|条例|指南|办法|守则|细则|章程|SOP|Specification|Manual|Standard|Guideline|Policy)",
    re.IGNORECASE,
)


def infer_doc_category(
    *,
    file_type: str | None,
    title: str | None = None,
    file_name: str | None = None,
    journal: str | None = None,
    doi: str | None = None,
    explicit_category: str | None = None,
) -> str:
    """按显式标注、文件扩展名与标题特征推断文档类别（存量旧记录与新上传共用）。"""
    clean_explicit = (explicit_category or "").strip()[:40]
    if clean_explicit:
        return clean_explicit

    ext = (file_type or "").strip().lower().lstrip(".")
    if ext in ("csv", "xlsx"):
        return "数据表格"
    if ext in ("png", "jpg", "jpeg"):
        return "图像资料"
    if ext == "html":
        return "网页资料"

    probe = f"{title or ''} {file_name or ''}".strip()
    if probe and _SPEC_KEYWORDS_RE.search(probe):
        return "技术规范"
    if (journal and journal.strip()) or (doi and doi.strip()) or ext == "pdf":
        return "学术论文"
    return "通用文档"


def effective_doc_category(doc: object) -> str:
    """获取文档用于展示的有效类别名（兼容 doc_category 为空的存量文档）。"""
    return infer_doc_category(
        file_type=getattr(doc, "file_type", None),
        title=getattr(doc, "title", None),
        file_name=getattr(doc, "file_name", None),
        journal=getattr(doc, "journal", None),
        doi=getattr(doc, "doi", None),
        explicit_category=getattr(doc, "doc_category", None),
    )


def doc_category_bucket(doc: object) -> str:
    """将文档归入知识库页顶部的四大筛选桶：paper / spec / sheet / other。"""
    cat = effective_doc_category(doc)
    ext = (getattr(doc, "file_type", None) or "").strip().lower().lstrip(".")
    if cat == "数据表格" or ext in ("csv", "xlsx"):
        return "sheet"
    if cat in ("技术规范", "设备手册", "合规制度") or _SPEC_KEYWORDS_RE.search(cat):
        return "spec"
    if cat == "学术论文":
        return "paper"
    return "other"


async def create_document_record(
    db: AsyncSession,
    *,
    user_id: UUID,
    title: str | None,
    journal: str | None,
    description: str | None,
    doc_version: str | None = None,
    doc_category: str | None = None,
    file_path: Path,
    file_name: str,
    file_size: int,
    file_type: str,
    research_direction: str | None = None,
    is_temporary: bool = False,
    conversation_id: UUID | None = None,
    visibility: str = "personal",
    library_id: UUID | None = None,
) -> Document:
    """创建文献数据库记录。

    is_temporary=True 时为 AI 问答区上传的临时文档，绑定到 conversation_id，
    不进入文献库列表、不参与全局检索，随对话删除而清理。
    visibility 仅保留字段兼容：共享池已停用，默认 'personal'（仅本人可见）。
    """
    document = Document(
        user_id=user_id,
        title=title,
        journal=journal,
        description=description,
        doc_version=(doc_version or "").strip()[:40] or None,
        doc_category=(doc_category or "").strip()[:40] or None,
        file_path=str(file_path),
        file_name=file_name,
        file_size=file_size,
        file_type=file_type,
        status="pending",
        chunk_count=0,
        library_id=library_id,
        research_direction=research_direction,
        is_temporary=is_temporary,
        conversation_id=conversation_id,
        visibility=visibility,
    )
    db.add(document)
    await db.commit()
    await db.refresh(document)
    return document


async def get_document_by_id(
    db: AsyncSession,
    document_id: UUID,
    user_id: UUID | None = None,
    role: str | None = None,
    viewer_research_direction: str | None = None,
) -> Document | None:
    """通过 ID 查询文献。

    当提供 user_id 和 role 时，仅允许文档所有者或管理员访问；
    另外，若提供 viewer_research_direction 且与文档方向一致，则允许同方向共享读取
    （仅限已过方向审核的共享文档；写操作仍由调用方另行校验所有权）。
    """
    result = await db.execute(select(Document).where(Document.id == document_id))
    document = result.scalar_one_or_none()
    if document is None:
        return None
    if (
        user_id is not None
        and role is not None
        and document.user_id != user_id
        and role != "admin"
    ):
        # 同方向共享读取（历史口径）：非临时、已过审的共享文档才放开
        if (
            viewer_research_direction
            and not document.is_temporary
            and document.research_direction == viewer_research_direction
            and document.visibility == "shared"
            and document.review_status in ("auto_approved", "confirmed")
        ):
            return document
        # 按篇共享：owner 把这篇文章共享给我时可读（只读）
        shared = await db.scalar(
            select(DocumentShare.id).where(
                DocumentShare.document_id == document.id,
                DocumentShare.grantee_user_id == user_id,
            )
        )
        if shared is not None and not document.is_temporary:
            return document
        return None
    return document


def shared_pool_clause(research_direction: str) -> ColumnElement[bool]:
    """方向共享池可见条件：已过方向审核的共享文档。"""
    return and_(
        Document.research_direction == research_direction,
        Document.visibility == "shared",
        Document.review_status.in_(["auto_approved", "confirmed"]),
    )


def visibility_gate_clause(
    research_direction: str | None,
    viewer_user_id: UUID,
) -> ColumnElement[bool]:
    """检索/列表可见性闸门：本人文献 + 被按篇共享给我的文献（只读）。

    共享是「按篇、实时、单向」的：owner 勾选具体文献授权后，grantee 立即
    看到这些文献；按篇授权避免整库共享把不同领域的文献一起带过去。
    共享池（方向共享）已停用，参数保留仅为兼容旧调用点。
    """
    shared_doc_ids = select(DocumentShare.document_id).where(
        DocumentShare.grantee_user_id == viewer_user_id
    )
    return or_(
        Document.user_id == viewer_user_id,
        and_(
            Document.id.in_(shared_doc_ids),
            Document.is_temporary.is_(False),
        ),
    )


async def list_documents(
    db: AsyncSession,
    limit: int = 100,
    offset: int = 0,
    research_direction: str | None = None,
    user_id: UUID | None = None,
    viewer_user_id: UUID | None = None,
    include_temp: bool = False,
    library_id: UUID | None = None,
    unclassified: bool = False,
    document_ids: list[UUID] | None = None,
) -> list[Document]:
    """查询文献列表，按创建时间倒序。

    默认排除临时文档（问答区上传、仅绑定单次对话），使其不出现在文献库列表中。
    提供 viewer_user_id 时应用可见性闸门：仅本人文档（共享池已停用），
    并预加载上传者信息用于溯源展示。
    document_ids：只取这些 ID（配合 include_temp 即可精确取到本轮附件）。
    """
    stmt = select(Document).order_by(Document.created_at.desc())
    if not include_temp:
        stmt = stmt.where(Document.is_temporary.is_(False))
    if document_ids:
        stmt = stmt.where(Document.id.in_(document_ids))
    if unclassified:
        stmt = stmt.where(Document.library_id.is_(None))
    elif library_id is not None:
        stmt = stmt.where(Document.library_id == library_id)
    if viewer_user_id is not None:
        stmt = stmt.where(visibility_gate_clause(research_direction, viewer_user_id))
        stmt = stmt.options(
            selectinload(Document.user), selectinload(Document.library)
        )
    else:
        if research_direction:
            stmt = stmt.where(Document.research_direction == research_direction)
        if user_id:
            stmt = stmt.where(Document.user_id == user_id)
    stmt = stmt.limit(limit).offset(offset)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def update_document_status(
    db: AsyncSession,
    document: Document,
    status: str,
    error_message: str | None = None,
) -> None:
    """更新文献处理状态。"""
    document.status = status
    document.error_message = error_message
    await db.commit()


async def _update_progress(
    db: AsyncSession,
    document: Document,
    step: str,
    progress: int,
) -> None:
    """更新处理步骤与进度并立即提交，使其他 session 可见。"""
    document.processing_step = step
    document.processing_progress = max(0, min(100, progress))
    await db.commit()


async def delete_document_chunks(db: AsyncSession, document_id: UUID) -> None:
    """删除某文献的所有分块。"""
    await db.execute(
        DocumentChunk.__table__.delete().where(DocumentChunk.document_id == document_id)
    )
    await db.commit()


async def delete_document(
    db: AsyncSession,
    document: Document,
) -> None:
    """删除文献记录、关联分块及本地文件；同步清理知识图谱节点归属并重建画像。"""
    # 图谱清理先行：把该文档从节点的 doc_ids 里摘除（边会随 FK 级联删除）
    try:
        from app.models.knowledge_graph import KgNode
        from app.services.kg_service import rebuild_profile

        nodes = list(
            (
                await db.execute(
                    select(KgNode).where(
                        KgNode.user_id == document.user_id,
                        KgNode.doc_ids.contains([str(document.id)]),
                    )
                )
            )
            .scalars()
            .all()
        )
        for node in nodes:
            node.doc_ids = [key for key in (node.doc_ids or []) if key != str(document.id)]
            node.doc_count = len(node.doc_ids)
        await db.commit()
        await rebuild_profile(db, document.user_id)
    except Exception:
        logger.warning("删除文献的图谱清理失败 %s", document.id, exc_info=True)

    await delete_document_chunks(db, document.id)
    await db.delete(document)
    await db.commit()

    # 删除本地文件（如存在且未被其他记录引用）
    file_path = Path(document.file_path)
    try:
        if file_path.exists():
            file_path.unlink()
    except OSError as exc:
        logger.warning("删除文献文件失败 %s: %s", file_path, exc)


async def delete_temp_docs_for_conversation(
    db: AsyncSession,
    conversation_id: UUID,
) -> int:
    """删除某会话绑定的所有临时文档（含分块与本地文件）。

    会话删除时主动清理，避免遗留临时文件。数据库层的 ON DELETE CASCADE
    也会清除记录，但本函数额外负责删除磁盘文件。返回删除的文档数。
    """
    result = await db.execute(
        select(Document).where(
            Document.conversation_id == conversation_id,
            Document.is_temporary.is_(True),
        )
    )
    temp_docs = list(result.scalars().all())
    for doc in temp_docs:
        await delete_document(db, doc)
    return len(temp_docs)


async def process_and_store_document(
    db: AsyncSession,
    document: Document,
) -> Document:
    """解析、分块、嵌入并存储文献分块。

    该函数在 Celery worker 中调用。
    """
    from app.services.document_chunker import split_text_semantic

    file_path = Path(document.file_path)
    if not file_path.exists():
        raise DocumentParseError(f"文件不存在: {file_path}")

    await _update_progress(db, document, "parsing", 10)

    # 解析文档（获取结构化结果）；主流水线对图块做 VLM 描述（best-effort）
    parsed = parse_document(file_path, document.file_type, describe_figures=True)
    if not parsed.text.strip():
        raise DocumentParseError("文档内容为空")

    # 控制字符清洗：某些 PDF（字体嵌入异常）文本层带 \x00，PostgreSQL 拒绝存储，
    # 会让整篇文献在分块入库时失败（实测两篇）；统一剥掉再入库。
    parsed.text = sanitize_control_chars(parsed.text)
    parsed.header_footer_text = sanitize_control_chars(parsed.header_footer_text)
    parsed.sections = [
        {
            key: sanitize_control_chars(value) if isinstance(value, str) else value
            for key, value in section.items()
        }
        if isinstance(section, dict)
        else section
        for section in parsed.sections
    ]

    # 更新文献元数据（从 PDF 提取的标题/作者/期刊）
    if parsed.metadata.get("title") and not document.title:
        document.title = parsed.metadata["title"]
    if parsed.metadata.get("author") and not document.description:
        document.description = parsed.metadata["author"]
    if parsed.metadata.get("journal") and not document.journal:
        document.journal = parsed.metadata["journal"]

    # DOI → Crossref 元数据回填（仅补缺失字段；失败软降级，不阻断流水线）
    if settings.metadata_enrichment_enabled and document.file_type not in {"csv", "xlsx"}:
        from app.services.metadata_enrichment_service import enrich_metadata, extract_doi

        # DOI 本身即使回填失败也应保存（溯源/去重用）
        extracted_doi = extract_doi(parsed)
        if extracted_doi and not document.doi:
            document.doi = extracted_doi
        enriched = await enrich_metadata(parsed)
        if enriched.get("title") and not document.title:
            document.title = enriched["title"]
        if enriched.get("journal") and not document.journal:
            document.journal = enriched["journal"]
        if enriched.get("author") and not document.description:
            document.description = enriched["author"]
        if enriched.get("year") and not document.year:
            document.year = enriched["year"]

    # 内容安全检测：图片读视觉模型 safe 字段，文本走敏感词自动机；非 safe 记录标记
    from app.services.content_safety_service import assess_content

    safety = assess_content(document.file_type, parsed)
    if safety.verdict != "safe":
        document.content_safety = safety.verdict
        if not document.review_reason:
            document.review_reason = safety.reason
    else:
        document.content_safety = "safe"

    await _update_progress(db, document, "chunking", 30)

    # 语义分块（传入标题层级和文档标题以注入上下文前缀）
    resolved_doc_title = parsed.metadata.get("title") or document.title or ""
    chunks = split_text_semantic(
        parsed.text,
        sections=parsed.sections,
        doc_title=resolved_doc_title,
    )
    if not chunks:
        raise DocumentParseError("未能生成有效文本块")

    chunks = chunks[: settings.max_chunks_per_doc]

    # 结构化事实块（第 2 层，2026-12-10）：入库时把写死的确定性信息（数量/金额/
    # 期限/★ 分布）整理成一张带页码的直查清单。模型问数直接命中，不再全文翻找。
    # 论文不生成：科研检索不需要，且避免污染既有评测口径。
    if (document.doc_category or "") != "学术论文":
        from app.services.document_chunker import Chunk
        from app.services.document_facts_service import FACTS_HEADER, extract_document_facts

        fact_lines = extract_document_facts(parsed, resolved_doc_title)
        if fact_lines:
            facts_text = FACTS_HEADER + "\n" + "\n".join(fact_lines)
            chunks.append(
                Chunk(
                    content=facts_text,
                    embed_content=facts_text,
                    kind="facts",
                    metadata={"kind": "facts", "page": 1, "heading": "结构化事实"},
                )
            )

    # 删除旧分块（重试时）
    await delete_document_chunks(db, document.id)

    # 批量 embedding（Contextual Embedding：精简短标题<=60字 + 章节名 + 正文，
    # 多文档库下保图表/分块文档归属，同时截断长标题防短块语义稀释）
    def _contextual_embed_text(chunk) -> str:
        parts: list[str] = []
        clean_title = resolved_doc_title.strip()
        if clean_title:
            parts.append(f"[{clean_title[:60]}]")
        heading = str((chunk.metadata or {}).get("heading") or "").strip()
        if heading:
            parts.append(f"[{heading[:40]}]")
        body = chunk.embed_content or chunk.content
        return f"{' '.join(parts)} {body}" if parts else body

    chunk_texts = [_contextual_embed_text(c) for c in chunks]
    batch_size = settings.embedding_batch_size
    total_batches = max(1, (len(chunk_texts) + batch_size - 1) // batch_size)
    embeddings: list[list[float]] = []
    for batch_index in range(total_batches):
        start = batch_index * batch_size
        end = start + batch_size
        batch_texts = chunk_texts[start:end]
        batch_embeddings = await embed_texts(batch_texts)
        embeddings.extend(batch_embeddings)
        progress = 30 + int(60 * batch_index / total_batches)
        await _update_progress(db, document, "embedding", progress)

    await _update_progress(db, document, "storing", 90)

    # 写入分块（携带元数据）
    for index, (chunk, embedding) in enumerate(zip(chunks, embeddings, strict=True)):
        # 合并分块元数据和解析元数据
        chunk_meta = dict(chunk.metadata)
        chunk_meta["source_type"] = document.file_type
        if document.doc_version:
            chunk_meta["version"] = document.doc_version
        if document.doc_category:
            chunk_meta["doc_category"] = document.doc_category
        doc_title = (
            parsed.metadata.get("title")
            or document.title
            or Path(document.file_name).stem
        )
        if doc_title:
            chunk_meta["doc_title"] = doc_title
        if parsed.metadata.get("author"):
            chunk_meta["doc_author"] = parsed.metadata["author"]
        # page 字段已由 split_text_semantic 通过 page_map 正确写入 chunk.metadata，
        # 不再重复回填（旧逻辑用 paragraph_index 直接索引 sections 数组导致索引错位）。

        db_chunk = DocumentChunk(
            document_id=document.id,
            chunk_index=index,
            content=chunk.content,
            embedding=embedding,
            chunk_metadata=chunk_meta,
        )
        db.add(db_chunk)

    document.status = "completed"
    document.chunk_count = len(chunks)
    document.error_message = None
    await _update_progress(db, document, "completed", 100)
    await db.refresh(document)

    return document
