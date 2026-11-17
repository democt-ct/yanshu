"""知识库分组路由：按领域建库、查看库内文献数、删除库。"""

from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.services import library_service
from app.templating import templates

router = APIRouter(prefix="/libraries", tags=["libraries"])


def _parse_uuid(value: str, field: str) -> UUID:
    try:
        return UUID(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"无效的{field}"
        ) from exc


@router.get("", response_class=HTMLResponse)
async def libraries_page(
    request: Request,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """库管理页：建库、看各库文献数、删库（文献回未分类）。"""
    libraries = await library_service.list_libraries(db, current_user.id)
    counts = await library_service.count_documents_by_library(db, current_user.id)
    return templates.TemplateResponse(
        request,
        "libraries/index.html",
        {
            "libraries": libraries,
            "counts": counts,
            "unclassified": counts.get(None, 0),
            "error": error,
            "user": current_user,
        },
    )


@router.post("")
async def create_library(
    request: Request,
    name: str = Form(...),
    description: str = Form(default=""),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RedirectResponse:
    """新建库。"""
    try:
        await library_service.create_library(db, current_user.id, name, description)
    except library_service.LibraryError as exc:
        return RedirectResponse(
            url=f"/libraries?error={str(exc)}", status_code=status.HTTP_303_SEE_OTHER
        )
    return RedirectResponse(url="/libraries", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/delete")
async def delete_library(
    request: Request,
    library_id: str = Form(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RedirectResponse:
    """删除库（库内文献回到未分类，不删文献）。"""
    await library_service.delete_library(
        db, _parse_uuid(library_id, "库 ID"), current_user.id
    )
    return RedirectResponse(url="/libraries", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/assign")
async def assign_documents(
    request: Request,
    library_id: str = Form(default=""),
    document_ids: list[str] = Form(default=[]),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RedirectResponse:
    """把勾选的本人文献移动到指定库（library_id 为空 = 移回未分类）。"""
    target = _parse_uuid(library_id, "库 ID") if library_id else None
    ids = [_parse_uuid(value, "文献 ID") for value in document_ids]
    await library_service.assign_documents(db, current_user.id, ids, target)
    return RedirectResponse(url="/documents", status_code=status.HTTP_303_SEE_OTHER)
