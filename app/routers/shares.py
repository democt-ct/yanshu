"""文献库共享路由：管理「我的库共享给谁」与查看「谁共享给我」。"""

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


@router.get("", response_class=HTMLResponse)
async def shares_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """共享管理页：我共享出去的库 + 别人共享给我的库。"""
    granted = await share_service.list_granted_shares(db, current_user.id)
    received = await share_service.list_received_shares(db, current_user.id)
    candidates = await share_service.list_share_candidates(db, current_user.id)
    granted_ids = {share.grantee_user_id for share in granted}
    return templates.TemplateResponse(
        request,
        "shares/index.html",
        {
            "granted": granted,
            "received": received,
            "candidates": candidates,
            "granted_ids": granted_ids,
            "user": current_user,
        },
    )


@router.post("")
async def update_share(
    request: Request,
    grantee_id: str = Form(...),
    action: str = Form(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RedirectResponse:
    """授权或撤销「把我的库共享给某人」。"""
    try:
        grantee_uuid = UUID(grantee_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="无效的用户 ID"
        ) from exc

    if action == "grant":
        await share_service.grant_share(db, current_user.id, grantee_uuid)
    elif action == "revoke":
        await share_service.revoke_share(db, current_user.id, grantee_uuid)

    return RedirectResponse(url="/shares", status_code=status.HTTP_303_SEE_OTHER)
