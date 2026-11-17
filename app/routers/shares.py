"""文献共享路由：按篇授权「我的文献共享给谁」，并查看「谁共享给我」。"""

from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.services import share_service
from app.templating import templates

router = APIRouter(prefix="/shares", tags=["shares"])


def _parse_uuid(value: str, field: str) -> UUID:
    try:
        return UUID(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"无效的{field}"
        ) from exc


@router.get("", response_class=HTMLResponse)
async def shares_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """共享管理页：按篇授权、已授权列表、别人共享给我的文献。"""
    documents = await share_service.list_my_documents(db, current_user.id)
    granted = await share_service.list_granted_shares(db, current_user.id)
    received = await share_service.list_received_shares(db, current_user.id)
    candidates = await share_service.list_share_candidates(db, current_user.id)

    # 按被授权人分组，模板里每人一块
    granted_by_grantee: dict[UUID, list] = {}
    for share in granted:
        granted_by_grantee.setdefault(share.grantee_user_id, []).append(share)

    return templates.TemplateResponse(
        request,
        "shares/index.html",
        {
            "documents": documents,
            "granted_by_grantee": granted_by_grantee,
            "received": received,
            "candidates": candidates,
            "user": current_user,
        },
    )


@router.post("")
async def update_share(
    request: Request,
    grantee_id: str = Form(...),
    action: str = Form(...),
    document_ids: list[str] = Form(default=[]),
    document_id: str = Form(default=""),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RedirectResponse:
    """按篇授权 / 撤销共享。"""
    grantee_uuid = _parse_uuid(grantee_id, "用户 ID")

    if action == "grant":
        ids = [_parse_uuid(value, "文献 ID") for value in document_ids]
        await share_service.grant_documents(db, current_user.id, grantee_uuid, ids)
    elif action == "revoke":
        ids = [_parse_uuid(document_id, "文献 ID")] if document_id else []
        await share_service.revoke_documents(db, current_user.id, grantee_uuid, ids)

    return RedirectResponse(url="/shares", status_code=status.HTTP_303_SEE_OTHER)
