"""FastAPI 依赖注入：认证、角色校验等。"""

from collections.abc import Callable
from typing import TypeVar

from fastapi import Depends, HTTPException, Request, WebSocket, status
from fastapi.security import HTTPBearer
from jose import JWTError, jwt
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models.user import User
from app.services.auth_service import get_user_by_id

security = HTTPBearer(auto_error=False)
T = TypeVar("T")

settings = get_settings()


async def get_token_from_request(request: Request) -> str:
    """从 Cookie 或 Authorization Header 获取 JWT token。"""
    token_str = request.cookies.get("access_token")
    if not token_str:
        auth_header = request.headers.get("authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token_str = auth_header[7:]

    if not token_str:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未提供认证凭证",
        )
    return token_str


async def get_tool_claims(request: Request) -> dict:
    """内部工具桥用：返回 JWT claims（含 rid=聊天 request_id），不做 Cookie 兜底。"""
    auth_header = request.headers.get("authorization") or ""
    if not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="未提供认证凭证"
        )
    try:
        return jwt.decode(
            auth_header[7:],
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
        )
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="凭证已过期或无效"
        ) from exc


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> User:
    """从 JWT 解析当前登录用户并查询数据库。

    Returns:
        User 对象
    """
    token_str = await get_token_from_request(request)

    try:
        payload = jwt.decode(
            token_str,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
        )
        user_id: str = payload.get("sub")
        if user_id is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="凭证无效",
            )
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="凭证已过期或无效",
        ) from exc

    user = await get_user_by_id(db, user_id)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户不存在或已被禁用",
        )

    return user


async def get_current_user_ws(
    websocket: "WebSocket",
    db: AsyncSession = Depends(get_db),
) -> User:
    """WebSocket 版鉴权：从握手 Cookie 解析 JWT（WS 无 Request 对象）。"""
    token_str = websocket.cookies.get("access_token") or ""
    if not token_str:
        await websocket.close(code=4401)
        raise HTTPException(status_code=401, detail="未登录")
    try:
        payload = jwt.decode(
            token_str, settings.jwt_secret, algorithms=[settings.jwt_algorithm]
        )
        user_id: str | None = payload.get("sub")
    except JWTError as exc:
        await websocket.close(code=4401)
        raise HTTPException(status_code=401, detail="凭证无效") from exc
    if not user_id:
        await websocket.close(code=4401)
        raise HTTPException(status_code=401, detail="凭证无效")
    user = await get_user_by_id(db, user_id)
    if user is None or not user.is_active:
        await websocket.close(code=4401)
        raise HTTPException(status_code=401, detail="用户不存在或已被禁用")
    return user


def require_role(*roles: str) -> Callable:
    """角色校验依赖工厂，支持一个或多个角色。"""

    async def _require_role(
        current_user: User = Depends(get_current_user),
    ) -> User:
        if current_user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="权限不足",
            )
        return current_user

    return _require_role


# 便捷依赖
require_student = require_role("student")
require_teacher = require_role("teacher", "admin")
require_admin = require_role("admin")
