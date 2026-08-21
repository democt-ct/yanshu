"""文献路由。"""

import logging
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.constants import RESEARCH_DIRECTIONS
from app.database import get_db
from app.dependencies import get_current_user
from app.models.document_chunk import DocumentChunk
from app.models.user import User
from app.services import document_service
from app.services.document_parser import DocumentParseError, extract_paper_metadata
from app.services.upload_service import UploadValidationError, get_file_extension, save_upload_file
from app.tasks.document_tasks import process_document
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["documents"])
settings = get_settings()

ALLOWED_EXTENSIONS = {"pdf", "docx", "txt", "png", "jpg", "jpeg"}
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
    direction: str | None = None,
) -> HTMLResponse:
    """文献列表页，支持按研究方向筛选。

    学生只显示自己的文献，教师/管理员可查看全部或按方向筛选。
    学生未指定 direction 时，自动使用其自身的研究方向作为默认过滤条件。
    """
    # 学生未指定方向时，默认展示自身研究方向的文献
    if current_user.role == "student" and direction is None:
        direction = current_user.research_direction

    # 同方向内文献共享：方向共享池（已过审）+ 本人全部文档（含个人库）
    documents = await document_service.list_documents(
        db, research_direction=direction, viewer_user_id=current_user.id
    )
    return templates.TemplateResponse(
        request,
        "documents/list.html",
        {
            "documents": documents,
            "user": current_user,
            "current_direction": direction,
            "directions": RESEARCH_DIRECTIONS,
        },
    )


@router.get("/upload", response_class=HTMLResponse)
async def upload_page(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """上传页。学生默认选中自己的研究方向，教师可自由选择。"""
    return templates.TemplateResponse(
        request,
        "documents/upload.html",
        {
            "user": current_user,
            "default_direction": current_user.research_direction,
            "directions": RESEARCH_DIRECTIONS,
        },
    )


@router.post("/upload")
async def upload_document(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    description: str | None = Form(default=None),
    research_direction: str | None = Form(default=None),
    visibility: str = Form(default="shared"),
    file: UploadFile = File(...),
) -> RedirectResponse:
    """处理文献上传。

    共享文献库仅接受 PDF 论文；docx/txt 等只能进个人库（服务端强制）。
    """
    # 修复中文编码问题
    description = _fix_encoding(description) if description else None
    filename = _fix_encoding(file.filename)

    file_type = get_file_extension(filename)
    if file_type not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"不支持的文件类型，仅允许: {', '.join(ALLOWED_EXTENSIONS)}",
        )

    if visibility not in ("shared", "personal"):
        visibility = "shared"
    if visibility == "shared" and file_type != "pdf":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="共享文献库仅支持 PDF 论文，其他类型请以「个人库」上传",
        )
    # 非 PDF 一律强制个人库，防止绕过表单
    if file_type in PERSONAL_ONLY_EXTENSIONS:
        visibility = "personal"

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
                detail="The uploaded file could not be parsed.",
            ) from exc
    extracted_title = _fix_encoding(extracted.get("title") or "")
    extracted_journal = _fix_encoding(extracted.get("journal") or "")

    # 构建展示用文件名：只保留标题，不再拼接期刊名
    display_file_name = _build_display_file_name(
        extracted_title, file_type, filename or stored_filename
    )

    document = await document_service.create_document_record(
        db,
        user_id=current_user.id,
        title=extracted_title or None,
        journal=extracted_journal or None,
        description=description,
        file_path=file_path,
        file_name=display_file_name,
        file_size=stored_upload.size,
        file_type=file_type,
        research_direction=research_direction
        or current_user.research_direction
        or "object_detection",
        visibility=visibility,
    )

    # 投递异步处理任务
    process_document.delay(str(document.id))

    return RedirectResponse(url="/documents", status_code=status.HTTP_302_FOUND)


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
        research_direction=research_direction
        or current_user.research_direction
        or "object_detection",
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


@router.post("/{document_id}/confirm-direction")
async def confirm_document_direction(
    request: Request,
    document_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RedirectResponse:
    """本人强制确认共享：自动审核判定方向存疑的文档，由上传者确认后进入共享池。

    仅文档所有者可操作；确认后 review_status='confirmed' 并留痕时间，
    之后参与方向共享检索。wiki 不补生成（已知限制）。
    """
    try:
        doc_id = uuid.UUID(document_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的文献 ID",
        ) from exc

    document = await document_service.get_document_by_id(db, doc_id)
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="文献不存在",
        )
    if document.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="只有上传者本人可以确认共享",
        )
    if document.visibility != "shared" or document.review_status not in (
        "pending",
        "rejected",
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该文献无需确认",
        )

    from datetime import UTC, datetime

    document.review_status = "confirmed"
    document.reviewed_at = datetime.now(UTC)
    document.review_reason = (document.review_reason or "") + "（上传者已确认共享）"
    await db.commit()

    return RedirectResponse(url="/documents", status_code=status.HTTP_302_FOUND)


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
    if document.user_id != current_user.id and current_user.role not in {"teacher", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权删除该文献",
        )

    await document_service.delete_document(db, document)

    # HTMX 请求返回空片段以移除卡片；普通请求重定向到列表页
    if request.headers.get("hx-request"):
        return HTMLResponse("")
    return RedirectResponse(url="/documents", status_code=status.HTTP_302_FOUND)
