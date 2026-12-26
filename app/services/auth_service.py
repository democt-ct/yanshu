"""用户认证服务。"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from jose import jwt
from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.user import User
from app.schemas.auth import UserRegister

settings = get_settings()
pwd_context = CryptContext(schemes=["argon2", "bcrypt"], deprecated="auto")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """校验明文密码与哈希密码。"""
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    """生成密码哈希。"""
    return pwd_context.hash(password)


def create_access_token(
    user_id: str,
    email: str,
    role: str,
    *,
    expires_minutes: int | None = None,
    extra_claims: dict | None = None,
) -> str:
    """创建 JWT access token。

    Args:
        user_id: 用户 ID
        email: 用户邮箱
        role: 用户角色
        expires_minutes: 自定义有效期（分钟）；默认跟随 JWT_EXPIRE_MINUTES。
            内部工具桥用短 TTL（10 分钟），泄露窗口远小于登录 Cookie。

    Returns:
        JWT token 字符串
    """
    expire = datetime.now(UTC) + timedelta(
        minutes=expires_minutes or settings.jwt_expire_minutes
    )
    to_encode = {
        "sub": str(user_id),
        "email": email,
        "role": role,
        "exp": expire,
    }
    if extra_claims:
        to_encode.update(
            {k: v for k, v in extra_claims.items() if k not in to_encode}
        )
    return jwt.encode(to_encode, settings.jwt_secret, algorithm=settings.jwt_algorithm)


async def get_user_by_email(db: AsyncSession, email: str) -> User | None:
    """通过邮箱查询用户。"""
    result = await db.execute(select(User).where(User.email == email))
    return result.scalar_one_or_none()


async def get_user_by_username(db: AsyncSession, username: str) -> User | None:
    """通过用户名查询用户。"""
    result = await db.execute(select(User).where(User.username == username))
    return result.scalar_one_or_none()


async def get_user_by_id(db: AsyncSession, user_id: UUID) -> User | None:
    """通过 ID 查询用户。"""
    result = await db.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def list_users(db: AsyncSession) -> list[User]:
    """按创建时间倒序列出全部用户（管理员账号管理页使用）。"""
    result = await db.execute(select(User).order_by(User.created_at.desc()))
    return list(result.scalars().all())


async def create_user(db: AsyncSession, data: UserRegister) -> User:
    """创建新用户。

    Args:
        db: 数据库会话
        data: 注册信息

    Returns:
        新创建的用户
    """
    hashed_password = get_password_hash(data.password)
    user = User(
        email=data.email,
        username=data.username,
        hashed_password=hashed_password,
        role=data.role,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def update_user_password(db: AsyncSession, user: User, new_password: str) -> User:
    """更新用户密码哈希。"""
    user.hashed_password = get_password_hash(new_password)
    await db.commit()
    await db.refresh(user)
    return user


async def set_user_active(db: AsyncSession, user: User, active: bool) -> User:
    """启用或停用指定用户。"""
    user.is_active = active
    await db.commit()
    await db.refresh(user)
    return user


async def authenticate_user(
    db: AsyncSession, email: str, password: str
) -> tuple[User | None, str | None]:
    """验证用户邮箱和密码。

    Args:
        db: 数据库会话
        email: 邮箱
        password: 明文密码

    Returns:
        (user, error_message) — 成功时 user 不为 None，error 为 None；
        失败时 user 为 None，error 说明原因
    """
    user = await get_user_by_email(db, email)
    if not user:
        return None, "该邮箱尚未注册"
    if not user.is_active:
        return None, "该账号已被停用，请联系管理员"
    if not verify_password(password, user.hashed_password):
        return None, "密码错误"
    return user, None
