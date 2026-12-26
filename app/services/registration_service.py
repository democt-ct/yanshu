"""注册准入策略与邀请码管理服务（复用 app_settings 持久化，免重启生效）。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.app_setting import AppSetting

logger = logging.getLogger(__name__)

VALID_REGISTRATION_MODES = ("open", "invite", "closed")
KEY_REGISTRATION_MODE = "registration_mode"
KEY_INVITE_CODES = "registration_invite_codes"

# 去掉易混淆字符 0/O/1/I/L
_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
_CUSTOM_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{3,31}$")


def normalize_registration_mode(raw: str | None) -> str:
    """规范化注册模式，非法值回退 invite。"""
    val = (raw or "").strip().lower()
    if val in VALID_REGISTRATION_MODES:
        return val
    return "invite"


def static_env_invite_codes() -> list[str]:
    """读取 .env 静态邀请码（逗号分隔、大写去重）。"""
    raw = get_settings().registration_invite_codes or ""
    codes: list[str] = []
    for part in raw.split(","):
        cleaned = part.strip().upper()
        if cleaned and cleaned not in codes:
            codes.append(cleaned)
    return codes


async def get_registration_mode(db: AsyncSession | None = None) -> str:
    """获取当前生效的注册模式：优先 app_settings，未设置或异常时回退 .env。"""
    fallback = normalize_registration_mode(get_settings().registration_mode)
    if db is None:
        return fallback
    try:
        row = await asyncio.wait_for(db.get(AppSetting, KEY_REGISTRATION_MODE), timeout=1.5)
        if row and row.value:
            return normalize_registration_mode(row.value)
    except Exception:
        logger.debug("读取 registration_mode 失败，回退环境变量配置", exc_info=True)
    return fallback


async def set_registration_mode(
    db: AsyncSession,
    mode: str,
    updated_by: UUID | None = None,
) -> str:
    """持久化注册准入模式（免重启生效）。"""
    cleaned = (mode or "").strip().lower()
    if cleaned not in VALID_REGISTRATION_MODES:
        raise ValueError(f"不支持的注册模式：{mode}")
    row = await db.get(AppSetting, KEY_REGISTRATION_MODE)
    if row is None:
        row = AppSetting(key=KEY_REGISTRATION_MODE, value=cleaned, updated_by=updated_by)
        db.add(row)
    else:
        row.value = cleaned
        row.updated_by = updated_by
        row.updated_at = datetime.now(UTC)
    await db.commit()
    return cleaned


async def _load_invite_list(db: AsyncSession) -> list[dict]:
    try:
        row = await db.get(AppSetting, KEY_INVITE_CODES)
    except Exception:
        logger.debug("读取邀请码列表失败", exc_info=True)
        return []
    if row is None or not row.value:
        return []
    try:
        parsed = json.loads(row.value)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict) and item.get("code")]


async def _save_invite_list(
    db: AsyncSession,
    items: list[dict],
    updated_by: UUID | None = None,
) -> None:
    payload = json.dumps(items, ensure_ascii=False)
    row = await db.get(AppSetting, KEY_INVITE_CODES)
    if row is None:
        row = AppSetting(key=KEY_INVITE_CODES, value=payload, updated_by=updated_by)
        db.add(row)
    else:
        row.value = payload
        row.updated_by = updated_by
        row.updated_at = datetime.now(UTC)
    await db.commit()


async def list_invite_codes(db: AsyncSession) -> list[dict]:
    """返回所有数据库内管理的邀请码（按创建时间倒序）。"""
    items = await _load_invite_list(db)
    return sorted(items, key=lambda x: str(x.get("created_at") or ""), reverse=True)


def _generate_code() -> str:
    p1 = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
    p2 = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
    return f"YS-{p1}-{p2}"


async def create_invite_code(
    db: AsyncSession,
    *,
    note: str = "",
    max_uses: int = 1,
    custom_code: str = "",
    created_by: UUID | None = None,
) -> dict:
    """创建新邀请码。max_uses=0 表示不限次数，>=1 表示可用次数上限。"""
    items = await _load_invite_list(db)
    existing_codes = {str(x.get("code", "")).upper() for x in items}

    cleaned_custom = (custom_code or "").strip().upper()
    if cleaned_custom:
        if not _CUSTOM_CODE_RE.match(cleaned_custom):
            raise ValueError("自定义邀请码需为 4~32 位字母、数字、短横线或下划线")
        if cleaned_custom in existing_codes:
            raise ValueError(f"邀请码 {cleaned_custom} 已存在")
        code = cleaned_custom
    else:
        code = _generate_code()
        while code in existing_codes:
            code = _generate_code()

    bounded_uses = max(0, min(int(max_uses), 10000))
    record = {
        "code": code,
        "note": (note or "").strip()[:120],
        "max_uses": bounded_uses,
        "used_count": 0,
        "enabled": True,
        "created_at": datetime.now(UTC).isoformat(),
        "created_by": str(created_by) if created_by else None,
    }
    items.append(record)
    await _save_invite_list(db, items, updated_by=created_by)
    return record


async def toggle_invite_code(
    db: AsyncSession,
    code: str,
    updated_by: UUID | None = None,
) -> bool:
    """启用或停用指定邀请码，返回更新后的 enabled 状态。"""
    target = (code or "").strip().upper()
    items = await _load_invite_list(db)
    for item in items:
        if str(item.get("code", "")).upper() == target:
            item["enabled"] = not bool(item.get("enabled", True))
            await _save_invite_list(db, items, updated_by=updated_by)
            return bool(item["enabled"])
    raise ValueError(f"邀请码不存在：{target}")


async def delete_invite_code(
    db: AsyncSession,
    code: str,
    updated_by: UUID | None = None,
) -> bool:
    """删除指定邀请码。"""
    target = (code or "").strip().upper()
    items = await _load_invite_list(db)
    remaining = [item for item in items if str(item.get("code", "")).upper() != target]
    if len(remaining) == len(items):
        raise ValueError(f"邀请码不存在：{target}")
    await _save_invite_list(db, remaining, updated_by=updated_by)
    return True


async def check_invite_code(db: AsyncSession, raw_code: str | None) -> tuple[bool, str | None]:
    """校验邀请码是否有效（不消耗次数，用于创建用户前的预检查）。"""
    code = (raw_code or "").strip().upper()
    if not code:
        return False, "请输入邀请码"

    if code in static_env_invite_codes():
        return True, None

    items = await _load_invite_list(db)
    for item in items:
        if str(item.get("code", "")).upper() != code:
            continue
        if not item.get("enabled", True):
            return False, "该邀请码已停用"
        max_uses = int(item.get("max_uses", 1) or 0)
        used_count = int(item.get("used_count", 0) or 0)
        if max_uses > 0 and used_count >= max_uses:
            return False, "该邀请码已达到使用次数上限"
        return True, None

    return False, "邀请码无效，请向管理员获取有效邀请码"


async def consume_invite_code(db: AsyncSession, raw_code: str | None) -> bool:
    """在用户创建成功后记录邀请码已使用一次。"""
    code = (raw_code or "").strip().upper()
    if not code:
        return False
    items = await _load_invite_list(db)
    for item in items:
        if str(item.get("code", "")).upper() == code:
            item["used_count"] = int(item.get("used_count", 0) or 0) + 1
            await _save_invite_list(db, items)
            return True
    return code in static_env_invite_codes()
