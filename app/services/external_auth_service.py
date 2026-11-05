"""外部来源登录态服务（批次 6a-2）：加密存取与绑定状态。

- 加密：Fernet，密钥由 `SECRET_KEY` 经 HKDF-SHA256 派生（每次调用按当前配置派生，
  不落盘、不进日志）；密文只存数据库。
- 语义：一个用户对一个来源一条记录；重复绑定即覆盖；解绑即删行。
- 失效标记：`mark_expired` 供 6a-3 检索链路在检测到重定向登录页时调用。
"""

from __future__ import annotations

import base64
import json
import logging
from datetime import UTC, datetime
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.external_auth import UserExternalAuth

logger = logging.getLogger(__name__)

SOURCE_XMOL = "xmol"
STATUS_ACTIVE = "active"
STATUS_EXPIRED = "expired"

_HKDF_SALT = b"lab-kms/user-external-auth/v1"
_HKDF_INFO = b"storage-state-fernet"


def _derive_key(secret_key: str | None = None) -> bytes:
    """从 SECRET_KEY 派生 Fernet 密钥；未配置时拒绝加密。"""
    secret = (secret_key if secret_key is not None else get_settings().secret_key) or ""
    if not secret:
        raise ValueError("SECRET_KEY 未配置，无法派生登录态加密密钥")
    raw = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=_HKDF_INFO,
    ).derive(secret.encode("utf-8"))
    return base64.urlsafe_b64encode(raw)


def encrypt_storage_state(state: dict, *, secret_key: str | None = None) -> str:
    """把 Playwright storage_state 序列化后加密成 Fernet 密文。"""
    payload = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return Fernet(_derive_key(secret_key)).encrypt(payload).decode("ascii")


def decrypt_storage_state(token: str, *, secret_key: str | None = None) -> dict:
    """解密 storage_state；密钥变更/数据损坏时抛 ValueError（调用方决定降级）。"""
    try:
        raw = Fernet(_derive_key(secret_key)).decrypt(token.encode("ascii"))
        state = json.loads(raw.decode("utf-8"))
    except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
        raise ValueError("登录态解密失败（密钥变更或数据损坏）") from exc
    if not isinstance(state, dict):
        raise ValueError("登录态格式异常")
    return state


async def _get_row(
    db: AsyncSession, *, user_id: UUID, source: str
) -> UserExternalAuth | None:
    result = await db.execute(
        select(UserExternalAuth).where(
            UserExternalAuth.user_id == user_id,
            UserExternalAuth.source == source,
        )
    )
    return result.scalar_one_or_none()


async def save_storage_state(
    db: AsyncSession, *, user_id: UUID, source: str, state: dict
) -> UserExternalAuth:
    """保存/覆盖登录态：加密后入库，状态置 active，绑定时间刷新。"""
    token = encrypt_storage_state(state)
    row = await _get_row(db, user_id=user_id, source=source)
    if row is None:
        row = UserExternalAuth(
            user_id=user_id,
            source=source,
            storage_state_enc=token,
            status=STATUS_ACTIVE,
            bound_at=datetime.now(UTC),
        )
        db.add(row)
    else:
        row.storage_state_enc = token
        row.status = STATUS_ACTIVE
        row.bound_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(row)
    logger.info("external auth bound user=%s source=%s", user_id, source)
    return row


async def get_auth(
    db: AsyncSession, *, user_id: UUID, source: str
) -> UserExternalAuth | None:
    return await _get_row(db, user_id=user_id, source=source)


async def get_binding_status(
    db: AsyncSession, *, user_id: UUID, source: str
) -> dict:
    """给前端/接口用的绑定状态（不含任何凭证内容）。"""
    row = await _get_row(db, user_id=user_id, source=source)
    if row is None:
        return {"source": source, "bound": False, "status": None, "bound_at": None}
    return {
        "source": source,
        "bound": True,
        "status": row.status,
        "bound_at": row.bound_at.isoformat() if row.bound_at else None,
    }


async def load_storage_state(
    db: AsyncSession, *, user_id: UUID, source: str
) -> dict | None:
    """取解密后的 storage_state；未绑定或解密失败返回 None（不抛给检索链路）。"""
    row = await _get_row(db, user_id=user_id, source=source)
    if row is None:
        return None
    try:
        return decrypt_storage_state(row.storage_state_enc)
    except ValueError:
        logger.warning(
            "external auth decrypt failed user=%s source=%s", user_id, source
        )
        return None


async def mark_expired(
    db: AsyncSession, *, user_id: UUID, source: str
) -> bool:
    """检索时发现登录态失效：标记 expired，提示用户重新绑定。"""
    row = await _get_row(db, user_id=user_id, source=source)
    if row is None:
        return False
    row.status = STATUS_EXPIRED
    await db.commit()
    logger.info("external auth expired user=%s source=%s", user_id, source)
    return True


async def delete_auth(
    db: AsyncSession, *, user_id: UUID, source: str
) -> bool:
    """解绑：删除该用户在该来源的登录态。"""
    row = await _get_row(db, user_id=user_id, source=source)
    if row is None:
        return False
    await db.delete(row)
    await db.commit()
    logger.info("external auth unbound user=%s source=%s", user_id, source)
    return True


async def mark_expired_standalone(user_id: UUID) -> None:
    """检索链路发现失效时用独立会话标记，避免提交调用方未完成的事务。

    检索是"失败了也要继续"的路径：任何异常只记日志，不向上抛。
    """
    from app.database import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as db:
            await mark_expired(db, user_id=user_id, source=SOURCE_XMOL)
    except Exception:
        logger.warning("external auth mark expired failed user=%s", user_id, exc_info=True)
