"""教师路由。"""

import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.dependencies import require_role
from app.models.resource import Resource
from app.models.user import User
from app.services.upload_service import UploadValidationError, get_file_extension, save_upload_file
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/teacher", tags=["teacher"])
settings = get_settings()


@router.get("/resources", response_class=HTMLResponse)
async def teacher_resources(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("teacher", "admin")),
) -> HTMLResponse:
    """教师资料列表页。"""
    stmt = (
        select(Resource)
        .where(Resource.teacher_id == current_user.id)
        .order_by(Resource.created_at.desc())
    )
    result = await db.execute(stmt)
    resources = list(result.scalars().all())

    # 获取学生列表用于分享
    students_stmt = (
        select(User).where(User.role == "student", User.is_active.is_(True)).order_by(User.username)
    )
    students_result = await db.execute(students_stmt)
    students = list(students_result.scalars().all())

    return templates.TemplateResponse(
        request,
        "teacher/resources.html",
        {
            "resources": resources,
            "students": students,
            "user": current_user,
        },
    )


@router.get("/resources/upload", response_class=HTMLResponse)
async def upload_resource_page(
    request: Request,
    current_user: User = Depends(require_role("teacher", "admin")),
) -> HTMLResponse:
    """上传资料页面。"""
    return templates.TemplateResponse(
        request,
        "teacher/upload.html",
        {"user": current_user},
    )


@router.post("/resources/upload")
async def upload_resource(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("teacher", "admin")),
    title: str = Form(...),
    description: str | None = Form(default=None),
    file: UploadFile = File(...),
) -> RedirectResponse:
    """上传资料。"""
    file_type = get_file_extension(file.filename)

    allowed_types = {"pdf", "docx", "txt", "zip", "pptx", "xlsx"}
    if file_type not in allowed_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"不支持的文件类型: {file_type or 'unknown'}，仅允许上传 {', '.join(sorted(allowed_types))}",
        )

    upload_dir = Path(settings.upload_dir) / "resources"
    stored_filename = f"{uuid.uuid4()}.{file_type}" if file_type else str(uuid.uuid4())
    file_path = upload_dir / stored_filename
    try:
        await save_upload_file(
            file,
            file_path,
            file_type=file_type,
            allowed_extensions=allowed_types,
            max_size_bytes=settings.max_upload_size_bytes,
        )
    except UploadValidationError as exc:
        status_code = (
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
            if "size limit" in str(exc)
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    resource = Resource(
        teacher_id=current_user.id,
        title=title,
        description=description,
        file_path=str(file_path),
        file_type=file_type,
        target_students=[],  # 空数组 = 全部可见
    )
    db.add(resource)
    await db.commit()
    await db.refresh(resource)

    return RedirectResponse(url="/teacher/resources", status_code=status.HTTP_302_FOUND)


@router.delete("/resources/{resource_id}")
async def delete_resource(
    resource_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("teacher", "admin")),
) -> dict:
    """删除资料。"""
    from uuid import UUID

    try:
        rid = UUID(resource_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的资料 ID",
        ) from exc

    stmt = select(Resource).where(
        Resource.id == rid,
        Resource.teacher_id == current_user.id,
    )
    result = await db.execute(stmt)
    resource = result.scalar_one_or_none()
    if resource is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="资料不存在",
        )

    # 删除文件
    try:
        Path(resource.file_path).unlink(missing_ok=True)
    except Exception:
        logger.exception("删除文件失败: %s", resource.file_path)

    await db.delete(resource)
    await db.commit()
    return {"status": "ok"}


@router.post("/resources/{resource_id}/share")
async def share_resource(
    resource_id: str,
    request: Request,
    student_ids: list[str] = Form(default=[]),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("teacher", "admin")),
) -> dict:
    """分享资料给指定学生（空数组 = 全部可见）。"""
    from uuid import UUID

    try:
        rid = UUID(resource_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的资料 ID",
        ) from exc

    stmt = select(Resource).where(
        Resource.id == rid,
        Resource.teacher_id == current_user.id,
    )
    result = await db.execute(stmt)
    resource = result.scalar_one_or_none()
    if resource is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="资料不存在",
        )

    # 解析 student_ids
    target = []
    for sid in student_ids:
        try:
            target.append(UUID(sid))
        except ValueError:
            continue

    resource.target_students = target
    await db.commit()
    await db.refresh(resource)
    return {"status": "ok", "target_students": [str(s) for s in target]}


@router.get("/students", response_class=HTMLResponse)
async def teacher_students(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("teacher", "admin")),
) -> HTMLResponse:
    """学生列表页。"""
    stmt = (
        select(User).where(User.role == "student", User.is_active.is_(True)).order_by(User.username)
    )
    result = await db.execute(stmt)
    students = list(result.scalars().all())

    return templates.TemplateResponse(
        request,
        "teacher/students.html",
        {"students": students, "user": current_user},
    )
