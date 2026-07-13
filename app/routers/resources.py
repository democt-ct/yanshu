"""学生资源路由。"""

import logging
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.models.resource import Resource
from app.models.user import User
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/resources", tags=["resources"])
settings = get_settings()


@router.get("", response_class=HTMLResponse)
async def list_resources(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """学生资源列表页（仅显示有权限的资料）。"""
    # 空 target_students = 全部可见，或包含当前用户 ID
    stmt = (
        select(Resource)
        .where(
            (Resource.target_students == [])  # 空数组 = 全部可见
            | (Resource.target_students.any(current_user.id))  # 指定用户
        )
        .order_by(Resource.created_at.desc())
    )

    result = await db.execute(stmt)
    resources = list(result.scalars().all())

    return templates.TemplateResponse(
        request,
        "resources/list.html",
        {"resources": resources, "user": current_user},
    )


@router.get("/{resource_id}", response_class=HTMLResponse)
async def resource_detail(
    request: Request,
    resource_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """资料详情页。"""
    try:
        rid = UUID(resource_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的资料 ID",
        ) from exc

    stmt = select(Resource).where(Resource.id == rid)
    result = await db.execute(stmt)
    resource = result.scalar_one_or_none()
    if resource is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="资料不存在",
        )

    # 权限检查
    if (
        resource.target_students
        and current_user.id not in resource.target_students
        and current_user.role not in ("teacher", "admin")
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权访问此资料",
        )

    return templates.TemplateResponse(
        request,
        "resources/detail.html",
        {"resource": resource, "user": current_user},
    )


@router.get("/{resource_id}/download")
async def download_resource(
    resource_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> FileResponse:
    """下载资料。"""
    try:
        rid = UUID(resource_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的资料 ID",
        ) from exc

    stmt = select(Resource).where(Resource.id == rid)
    result = await db.execute(stmt)
    resource = result.scalar_one_or_none()
    if resource is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="资料不存在",
        )

    # 权限检查
    if (
        resource.target_students
        and current_user.id not in resource.target_students
        and current_user.role not in ("teacher", "admin")
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权下载此资料",
        )

    file_path = Path(resource.file_path)
    if not file_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="文件不存在",
        )

    return FileResponse(
        path=file_path,
        filename=file_path.name,
        media_type="application/octet-stream",
    )
