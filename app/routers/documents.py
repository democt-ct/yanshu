"""文献路由。"""

import logging
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.models.document_chunk import DocumentChunk
from app.models.user import User
from app.services import (
    document_auto_classify_service,
    document_service,
    knowledge_package_service,
    library_service,
)
from app.services.document_parser import DocumentParseError, extract_paper_metadata
from app.services.upload_service import UploadValidationError, get_file_extension, save_upload_file
from app.tasks.document_tasks import process_document
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["documents"])
settings = get_settings()

ALLOWED_EXTENSIONS = {"pdf", "docx", "txt", "csv", "xlsx", "png", "jpg", "jpeg"}
# 非论文类内容只允许进个人知识库；共享文献库仅 PDF
PERSONAL_ONLY_EXTENSIONS = {"docx", "txt", "png", "jpg", "jpeg", "html"}

# 文件名中不允许出现的字符（Windows / Unix 通用）
_FILE_NAME_INVALID_CHARS = re.compile(r'[\\/:*?"<>|]')
_MAX_DISPLAY_NAME_LENGTH = 150


def _build_display_file_name(title: str | None, file_type: str, fallback_name: str) -> str:
    """根据提取到的标题构建展示用文件名，只保留标题名，不含期刊名。"""
    if title:
        # 清洗非法字符并压缩空白
        clean_title = _FILE_NAME_INVALID_CHARS.sub(" ", title)
        clean_title = re.sub(r"\s+", " ", clean_title).strip()
        # 截断到安全长度，为扩展名预留空间
        if len(clean_title) > _MAX_DISPLAY_NAME_LENGTH:
            clean_title = clean_title[:_MAX_DISPLAY_NAME_LENGTH].strip()
        if clean_title:
            return f"{clean_title}.{file_type}"
    # 无标题时回退到原始文件名；若原始文件名为空则使用 UUID 存储名
    return fallback_name or f"{uuid.uuid4()}.{file_type}"


def _resolve_upload_title(
    extracted_title: str | None,
    filename: str | None,
    explicit_category: str | None,
) -> str:
    """上传标题裁决（2026-12-10）：文档名必须能区分文档，不许拿章节名当标题。

    - 提取到的标题是章节名/字段行（「第三章…」「采购单位：…」）→ 用用户文件名；
    - 显式选了非论文类别（业务文档）→ 用户文件名优先（提取器按论文长相猜，
      对业务文档天然不可靠）；
    - 其余保留提取标题（论文链路行为不变）。
    """
    from app.services.document_parser import looks_like_structural_heading

    title = (extracted_title or "").strip()
    stem = Path(filename or "").stem.strip()
    if not title:
        return stem or title
    if looks_like_structural_heading(title):
        return stem or title
    if explicit_category and explicit_category != "学术论文" and stem:
        return stem
    return title


def _extract_file_type(filename: str) -> str:
    """从文件名提取小写扩展名。"""
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def _fix_encoding(text: str | None) -> str:
    """修复中文编码问题。

    FastAPI/Starlette 在处理 multipart 表单时，如果客户端发送的
    非 ASCII 字符被错误解码为 latin-1，这里尝试修复。
    常见场景：curl/浏览器发送中文时，服务器端以 latin-1 解码，
    需要重新编码为 bytes 再用正确的编码（通常是 gbk 或 utf-8）解码。
    """
    if not text:
        return ""

    # 检查是否包含 latin-1 扩展字符区的字符（0x80-0xFF）
    # 这些是编码错误的标志
    has_garbled = any("\u0080" <= c <= "\u00ff" for c in text)
    if not has_garbled:
        return text

    # 优先尝试 latin-1 -> gbk（Windows 中文环境常见）
    try:
        fixed = text.encode("latin-1").decode("gbk")
        # 验证结果是否还有乱码
        if not any("\u0080" <= c <= "\u00ff" for c in fixed):
            return fixed
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass

    # 尝试 latin-1 -> utf-8
    try:
        fixed = text.encode("latin-1").decode("utf-8")
        if not any("\u0080" <= c <= "\u00ff" for c in fixed):
            return fixed
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass

    # 尝试 latin-1 -> gb18030（更宽松的 GB 编码）
    try:
        fixed = text.encode("latin-1").decode("gb18030")
        return fixed
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass

    return text


@router.get("", response_class=HTMLResponse)
async def list_documents_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    direction: str | None = None,  # 兼容旧链接，已忽略
    imported: int = 0,
    skipped: int = 0,
    classified: int | None = None,
    new_libs: int = 0,
    library: str | None = None,
    library_id: str | None = None,  # 兼容 ?library_id= 参数
    category: str | None = None,
    q: str | None = None,
) -> HTMLResponse:
    """文献列表页：支持按文档类别（学术论文/规范与手册/数据表格/资料与图像）与知识库分组双维筛选。"""
    active_lib = (library or library_id or "").strip()
    parsed_library_id = None
    unclassified = False
    if active_lib == "none":
        unclassified = True
    elif active_lib:
        try:
            parsed_library_id = UUID(active_lib)
        except ValueError:
            parsed_library_id = None
            active_lib = ""

    all_docs = await document_service.list_documents(
        db,
        viewer_user_id=current_user.id,
        library_id=parsed_library_id,
        unclassified=unclassified,
    )

    valid_buckets = {key for key, _ in document_service.DOC_CATEGORY_BUCKETS}
    active_category = category if category in valid_buckets else ""

    category_counts: dict[str, int] = dict.fromkeys(valid_buckets, 0)
    doc_categories: dict[str, str] = {}
    doc_buckets: dict[str, str] = {}
    for doc in all_docs:
        key_str = str(doc.id)
        eff_cat = document_service.effective_doc_category(doc)
        bucket = document_service.doc_category_bucket(doc)
        doc_categories[key_str] = eff_cat
        doc_buckets[key_str] = bucket
        category_counts[bucket] = category_counts.get(bucket, 0) + 1

    documents = (
        [doc for doc in all_docs if doc_buckets.get(str(doc.id)) == active_category]
        if active_category
        else all_docs
    )

    search_q = (q or "").strip()
    if search_q:
        q_low = search_q.lower()
        documents = [
            doc
            for doc in documents
            if q_low in (doc.title or "").lower()
            or q_low in (doc.file_name or "").lower()
            or q_low in (doc.description or "").lower()
        ]

    libraries = await library_service.list_visible_libraries(db, current_user.id)
    lib_counts_raw = await library_service.count_visible_documents_by_library(
        db, current_user.id
    )
    unclassified_count = lib_counts_raw.get(None, 0)
    lib_counts = {
        str(k): v for k, v in lib_counts_raw.items() if k is not None
    }
    total_all_docs = sum(lib_counts_raw.values())
    return templates.TemplateResponse(
        request,
        "documents/list.html",
        {
            "documents": documents,
            "total_in_scope": len(all_docs),
            "total_all_docs": total_all_docs,
            "category_buckets": document_service.DOC_CATEGORY_BUCKETS,
            "category_counts": category_counts,
            "active_category": active_category,
            "doc_categories": doc_categories,
            "doc_buckets": doc_buckets,
            "libraries": libraries,
            "lib_counts": lib_counts,
            "active_library": active_lib,
            "unclassified_count": unclassified_count,
            "search_q": search_q,
            "user": current_user,
            "imported": imported,
            "skipped": skipped,
            "classified": classified,
            "new_libs": new_libs,
        },
    )


@router.get("/upload", response_class=HTMLResponse)
async def upload_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """上传页：文献存入个人知识库（可选择归属的库）。"""
    libraries = await library_service.list_libraries(db, current_user.id)
    return templates.TemplateResponse(
        request,
        "documents/upload.html",
        {"user": current_user, "libraries": libraries},
    )


@router.post("/upload")
async def upload_document(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    description: str | None = Form(default=None),
    doc_version: str | None = Form(default=None),
    doc_category: str | None = Form(default=None),
    library_id: str = Form(default=""),
    file: UploadFile = File(...),
) -> RedirectResponse:
    """处理文档上传。

    纯个人知识库：所有上传只进本人知识库，不再有共享池。
    """
    # 修复中文编码问题
    description = _fix_encoding(description) if description else None
    clean_ver = (_fix_encoding(doc_version) or "").strip()[:40] if doc_version else ""
    clean_cat = (_fix_encoding(doc_category) or "").strip()[:40] if doc_category else ""
    filename = _fix_encoding(file.filename)

    file_type = get_file_extension(filename)
    if file_type not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"不支持的文件类型，仅允许: {', '.join(ALLOWED_EXTENSIONS)}",
        )

    # 纯个人知识库：共享池停用，一律个人可见
    visibility = "personal"
    # 按领域分库：选择归属库（为空 = 未分类）；无效/他人的库按未分类处理
    target_library = None
    if library_id:
        try:
            target_library = await library_service.get_library(
                db, UUID(library_id), current_user.id
            )
        except ValueError:
            target_library = None

    # 读取内容并校验大小
    # 保存文件
    upload_dir = Path(settings.upload_dir)
    stored_filename = f"{uuid.uuid4()}.{file_type}"
    file_path = upload_dir / stored_filename
    # 图片收紧到视觉模型可处理的大小；其他类型沿用全局上限
    max_size = (
        settings.vision_max_image_mb * 1024 * 1024
        if file_type in ("png", "jpg", "jpeg")
        else settings.max_upload_size_bytes
    )
    try:
        stored_upload = await save_upload_file(
            file,
            file_path,
            file_type=file_type,
            allowed_extensions=ALLOWED_EXTENSIONS,
            max_size_bytes=max_size,
        )
    except UploadValidationError as exc:
        status_code = (
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
            if "size limit" in str(exc)
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc

    # 内容重判（2026-12-10）：签名核验发现「.pdf 实为 Word/Excel」时按真实格式入库，
    # 换存储扩展名，后续解析走正确后端。
    if stored_upload.file_type and stored_upload.file_type != file_type:
        reclassified = stored_upload.file_type
        new_stored = f"{uuid.uuid4()}.{reclassified}"
        new_path = upload_dir / new_stored
        file_path.rename(new_path)
        file_path = new_path
        stored_filename = new_stored
        file_type = reclassified

    # 图片不在这里提取元数据（视觉解析由 Celery 任务完成），回退到文件名
    if file_type in ("png", "jpg", "jpeg"):
        extracted = {"title": None, "journal": None}
    else:
        # 自动提取标题和期刊元数据
        try:
            extracted = extract_paper_metadata(file_path, file_type)
        except DocumentParseError as exc:
            file_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="文件内容无法解析，请确认文件未损坏。",
            ) from exc
    extracted_title = _fix_encoding(extracted.get("title") or "")
    extracted_journal = _fix_encoding(extracted.get("journal") or "")

    # 标题裁决（2026-12-10）：章节名/字段行不是文档名，业务文档以用户文件名为准
    resolved_title = _resolve_upload_title(extracted_title, filename, clean_cat)

    # 构建展示用文件名：只保留标题，不再拼接期刊名
    display_file_name = _build_display_file_name(
        resolved_title, file_type, filename or stored_filename
    )

    resolved_category = document_service.infer_doc_category(
        file_type=file_type,
        title=resolved_title,
        file_name=filename,
        journal=extracted_journal or None,
        explicit_category=clean_cat or None,
    )

    document = await document_service.create_document_record(
        db,
        user_id=current_user.id,
        title=resolved_title,
        journal=extracted_journal or None,
        description=description,
        doc_version=clean_ver or None,
        doc_category=resolved_category,
        file_path=file_path,
        file_name=display_file_name,
        file_size=stored_upload.size,
        file_type=file_type,
        visibility=visibility,
        library_id=target_library.id if target_library else None,
    )

    # 投递异步处理任务
    process_document.delay(str(document.id))

    return RedirectResponse(url="/documents", status_code=status.HTTP_302_FOUND)


@router.post("/auto-classify")
async def auto_classify_unclassified_route(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RedirectResponse:
    """一键对本人存量「未分组」文档执行语义自动归类（优先归入已有分组，新领域自动建组）。"""
    stats = await document_auto_classify_service.auto_classify_unclassified_documents(
        db, current_user.id
    )
    assigned = stats.get("assigned", 0)
    new_libs = stats.get("created_libs", 0)
    return RedirectResponse(
        url=f"/documents?classified={assigned}&new_libs={new_libs}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/export")
async def export_knowledge_package(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """把本人全部文献打包成可导入的知识包（zip）。"""
    try:
        data = await knowledge_package_service.export_package(db, current_user.id)
    except knowledge_package_service.KnowledgePackageError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    filename = f"knowledge-package-{datetime.now(UTC).date().isoformat()}.zip"
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export/{document_id}")
async def export_single_document(
    document_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """把单篇本人文献打包成知识包。"""
    try:
        data = await knowledge_package_service.export_package(
            db, current_user.id, document_ids=[document_id]
        )
    except knowledge_package_service.KnowledgePackageError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    filename = f"knowledge-package-{document_id}.zip"
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/import", response_class=HTMLResponse)
async def import_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """知识包导入页。"""
    return templates.TemplateResponse(
        request,
        "documents/import.html",
        {"user": current_user},
    )


@router.post("/import")
async def import_knowledge_package(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    file: UploadFile = File(...),
) -> Response:
    """导入别人分享的知识包；文献重新解析，只进本人库。"""
    data = await file.read(settings.max_upload_size_bytes + 1)
    if len(data) > settings.max_upload_size_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="知识包超过大小限制",
        )
    try:
        result = await knowledge_package_service.import_package(
            db, current_user.id, data
        )
    except knowledge_package_service.KnowledgePackageError as exc:
        return templates.TemplateResponse(
            request,
            "documents/import.html",
            {"user": current_user, "error": str(exc)},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return RedirectResponse(
        url=f"/documents?imported={result['documents']}&skipped={result['skipped']}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/{document_id}", response_class=HTMLResponse)
async def document_detail_page(
    request: Request,
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """文献详情页。"""
    from uuid import UUID

    try:
        doc_id = UUID(document_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的文献 ID",
        ) from exc

    document = await document_service.get_document_by_id(
        db,
        doc_id,
        user_id=current_user.id,
        role=current_user.role,
        viewer_research_direction=current_user.research_direction,
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="文献不存在或无权访问",
        )

    return templates.TemplateResponse(
        request,
        "documents/detail.html",
        {"document": document, "user": current_user},
    )


@router.get("/{document_id}/status", response_class=HTMLResponse)
async def document_status_fragment(
    request: Request,
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """返回文献处理状态 HTML 片段（供 HTMX 轮询）。"""
    from uuid import UUID

    try:
        doc_id = UUID(document_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的文献 ID",
        ) from exc

    document = await document_service.get_document_by_id(
        db,
        doc_id,
        user_id=current_user.id,
        role=current_user.role,
        viewer_research_direction=current_user.research_direction,
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="文献不存在或无权访问",
        )

    return templates.TemplateResponse(
        request,
        "documents/status.html",
        {"document": document, "user": current_user},
    )


@router.get("/{document_id}/chunks", response_class=HTMLResponse)
async def document_chunks_fragment(
    request: Request,
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """返回文献分块列表 HTML 片段（HTMX）。"""
    from uuid import UUID

    try:
        doc_id = UUID(document_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的文献 ID",
        ) from exc

    document = await document_service.get_document_by_id(
        db,
        doc_id,
        user_id=current_user.id,
        role=current_user.role,
        viewer_research_direction=current_user.research_direction,
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="文献不存在或无权访问",
        )

    result = await db.execute(
        select(DocumentChunk)
        .where(DocumentChunk.document_id == doc_id)
        .order_by(DocumentChunk.chunk_index)
    )
    chunks = result.scalars().all()

    return templates.TemplateResponse(
        request,
        "documents/chunks.html",
        {"chunks": chunks, "document": document},
    )


@router.post("/import-url")
async def import_web_url(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    url: str = Form(...),
    description: str | None = Form(default=None),
    research_direction: str | None = Form(default=None),
) -> RedirectResponse:
    """导入网页到个人知识库：抓取 HTML → Celery 提取正文 → 切分向量化。

    网页内容一律进个人库（不参与方向共享与审核）。
    """
    from app.services import web_import_service

    description = _fix_encoding(description) if description else None
    try:
        file_path, size = await web_import_service.fetch_and_store_url(
            url, Path(settings.upload_dir)
        )
    except web_import_service.WebImportError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    document = await document_service.create_document_record(
        db,
        user_id=current_user.id,
        title=None,  # 标题由 Celery 解析阶段从 HTML 提取
        journal=None,
        description=description or url.strip()[:500],
        file_path=file_path,
        file_name=url.strip()[:150],
        file_size=size,
        file_type="html",
        visibility="personal",
    )
    process_document.delay(str(document.id))
    return RedirectResponse(url="/documents", status_code=status.HTTP_302_FOUND)


@router.get("/{document_id}/file")
async def serve_document_file(
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> FileResponse:
    """按权限返回文献原始文件（图片预览、原文件下载）。"""
    try:
        doc_id = uuid.UUID(document_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的文献 ID",
        ) from exc

    document = await document_service.get_document_by_id(
        db,
        doc_id,
        user_id=current_user.id,
        role=current_user.role,
        viewer_research_direction=current_user.research_direction,
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="文献不存在或无权访问",
        )
    file_path = Path(document.file_path)
    if not file_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="文件已不存在",
        )
    media_types = {
        "pdf": "application/pdf",
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "html": "text/html",
        "txt": "text/plain",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
    return FileResponse(
        file_path,
        media_type=media_types.get(document.file_type, "application/octet-stream"),
        filename=document.file_name,
    )


@router.delete("/{document_id}", response_class=HTMLResponse)
async def delete_document(
    request: Request,
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """删除文献（仅所有者或教师/管理员可删除）。"""
    try:
        doc_id = uuid.UUID(document_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的文献 ID",
        ) from exc

    document = await document_service.get_document_by_id(
        db, doc_id, user_id=current_user.id, role=current_user.role
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="文献不存在或无权访问",
        )

    # 权限校验：仅所有者、教师或管理员可删除
    if document.user_id != current_user.id and current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权删除该文献",
        )

    await document_service.delete_document(db, document)

    # HTMX 请求返回空片段以移除卡片；普通请求重定向到列表页
    if request.headers.get("hx-request"):
        return HTMLResponse("")
    return RedirectResponse(url="/documents", status_code=status.HTTP_302_FOUND)
