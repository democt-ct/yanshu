"""LLM 模型档案：多供应商预置 + 管理员一键切换（免重启）。

设计（2026-11-18 用户拍板方案 A）：
- 档案来源：`.env` 里每组 `LLM_PROFILE_<名字>_(LABEL|BASE_URL|API_KEY|MODEL)` 一个档案；
  另有内置 default 档案 = 老的 `LLM_BASE_URL/LLM_API_KEY/LLM_MODEL` 直配（兼容现状，
  未配任何档案时只有它）。容器由 compose `env_file` 注入环境变量，宿主机直跑则
  回退读 `.env` 文件本身，两边都能解析到。
- 生效指针：`app_settings` 表 key=`llm_active_profile`，持久化、重启不丢。
- 进程内生效：切换后把 base_url/api_key/model 写回 `get_settings()` 单例——
  全部 LLM 调用点都从这个单例读三元组（86 处引用零改动），一处写、处处生效。
  这是刻意的全局态：模型是全局资源，不存在"按用户选模型"的语义。
- 跨进程同步：Web 进程 lifespan 按 `LLM_PROFILE_SYNC_INTERVAL_S` 轮询（0=关闭）；
  Celery 侧在会触发 LLM 的任务入口显式 `apply_to_settings()`。
- 安全：key 只存在于 `.env` 与本进程内存，数据库与接口响应里永远只有脱敏形式。
"""

import logging
import os
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import httpx
from dotenv import dotenv_values
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import get_settings
from app.database import create_fresh_engine
from app.models.app_setting import AppSetting

logger = logging.getLogger(__name__)

ACTIVE_PROFILE_KEY = "llm_active_profile"
# 进程内缓存生效指针的时长：设置页/轮询之外的高频调用直接吃缓存
ACTIVE_CACHE_TTL_S = 10.0
_PROFILE_ENV_RE = re.compile(r"^LLM_PROFILE_([A-Z0-9_]+)_(LABEL|BASE_URL|API_KEY|MODEL)$")

# default 档案的快照：必须在进程启动（任何切换发生前）定格。
# 若每次都从 get_settings() 现读，切换改写单例后"default"会漂移成上一个档案，
# "切回默认"就再也回不去了（2026-11-18 实测踩过）。
_settings_at_import = get_settings()
_DEFAULT_SNAPSHOT = (
    _settings_at_import.llm_base_url,
    _settings_at_import.llm_api_key,
    _settings_at_import.llm_model,
)


@dataclass(frozen=True)
class LlmProfile:
    """一套可切换的模型配置。name 用于表单/落库，label 用于展示。"""

    name: str
    label: str
    base_url: str
    api_key: str
    model: str

    def public_dict(self) -> dict[str, str]:
        """给前端的字典：key 一律脱敏，绝不回传原文。"""
        return {
            "name": self.name,
            "label": self.label,
            "base_url": self.base_url,
            "model": self.model,
            "key_masked": mask_key(self.api_key),
        }


def mask_key(key: str) -> str:
    """密钥脱敏：只露首 4 尾 4，短的直接全遮。"""
    key = (key or "").strip()
    if len(key) <= 8:
        return "****"
    return f"{key[:4]}****{key[-4:]}"


def _merged_env() -> dict[str, str]:
    """os.environ 叠加在 .env 文件之上：容器里前者为准，宿主机直跑靠后者。"""
    values: dict[str, str] = {}
    env_file = get_settings().model_config.get("env_file")
    if env_file and Path(env_file).exists():
        raw = dotenv_values(env_file)
        values.update({k: v for k, v in raw.items() if v is not None})
    values.update(dict(os.environ))
    return values


def parse_profiles(env_map: Mapping[str, str], *, default_api_key: str, snapshot: tuple[str, str, str]) -> list[LlmProfile]:
    """从扁平的环境键值里解析档案列表；default 档案排最前，不完整的档案跳过。

    snapshot = (base_url, api_key, model)，必须传进程启动时定格的 .env 原值。
    """
    grouped: dict[str, dict[str, str]] = {}
    for key, value in env_map.items():
        matched = _PROFILE_ENV_RE.match(key)
        if not matched or value is None:
            continue
        env_name, field = matched.groups()
        grouped.setdefault(env_name, {})[field.lower()] = value.strip()

    profiles: list[LlmProfile] = []
    if default_api_key.strip():
        profiles.append(
            LlmProfile(
                name="default",
                label="默认（.env 直配）",
                base_url=snapshot[0],
                api_key=snapshot[1],
                model=snapshot[2],
            )
        )
    for env_name in sorted(grouped):
        fields = grouped[env_name]
        if not (fields.get("base_url") and fields.get("api_key") and fields.get("model")):
            logger.warning("模型档案 %s 不完整（需 BASE_URL/API_KEY/MODEL），已跳过", env_name)
            continue
        profiles.append(
            LlmProfile(
                name=env_name.lower(),
                label=fields.get("label") or env_name,
                base_url=fields["base_url"],
                api_key=fields["api_key"],
                model=fields["model"],
            )
        )
    return profiles


def available_profiles() -> list[LlmProfile]:
    """当前环境里的全部档案；无 default key 时不产档案。"""
    return parse_profiles(
        _merged_env(),
        default_api_key=_DEFAULT_SNAPSHOT[1],
        snapshot=_DEFAULT_SNAPSHOT,
    )


# ---- 进程内状态：指针缓存 + 已应用到配置单例的档案名 ----
_state_lock = threading.Lock()
_active_cached_at = 0.0
_active_name: str | None = None
_applied_name: str | None = None


def _invalidate_cache() -> None:
    global _active_cached_at, _active_name
    with _state_lock:
        _active_cached_at = 0.0
        _active_name = None


async def _read_active_name() -> str | None:
    """读生效指针。每次独立 NullPool engine：与 Celery/事件循环陷阱隔离（仓库既有惯例）。"""
    engine = create_fresh_engine()
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            return await db.scalar(
                select(AppSetting.value).where(AppSetting.key == ACTIVE_PROFILE_KEY)
            )
    finally:
        await engine.dispose()


async def resolve_active(force: bool = False) -> LlmProfile | None:
    """当前应生效的档案；指针丢失/失效时回退 default，其次第一个。无任何档案返回 None。"""
    global _active_cached_at, _active_name
    name: str | None = None
    with _state_lock:
        if not force and _active_name is not None and time.monotonic() - _active_cached_at < (
            ACTIVE_CACHE_TTL_S
        ):
            name = _active_name
    if name is None:
        try:
            name = await _read_active_name()
        except Exception:
            logger.warning("读取模型档案指针失败，回退默认配置", exc_info=True)
            name = None
        with _state_lock:
            _active_name = name
            _active_cached_at = time.monotonic()

    profiles = available_profiles()
    for profile in profiles:
        if profile.name == name:
            return profile
    for profile in profiles:
        if profile.name == "default":
            return profile
    return profiles[0] if profiles else None


async def apply_to_settings(force: bool = False) -> LlmProfile | None:
    """把生效档案写进配置单例；档案名没变就跳过，避免高频重复赋值。"""
    profile = await resolve_active(force=force)
    if profile is None:
        return None
    global _applied_name
    with _state_lock:
        if _applied_name == profile.name:
            return profile
        settings = get_settings()
        settings.llm_base_url = profile.base_url
        settings.llm_api_key = profile.api_key
        settings.llm_model = profile.model
        _applied_name = profile.name
    logger.info("LLM 档案已生效：%s（model=%s）", profile.label, profile.model)
    return profile


async def set_active(name: str, updated_by: UUID) -> LlmProfile:
    """切换生效档案：校验 → 落库 → 失效缓存 → 立即应用到本进程。未知档案抛 ValueError。"""
    global _active_cached_at, _active_name
    matched = next((p for p in available_profiles() if p.name == name), None)
    if matched is None:
        raise ValueError(f"未知模型档案：{name}")

    engine = create_fresh_engine()
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            row = await db.scalar(select(AppSetting).where(AppSetting.key == ACTIVE_PROFILE_KEY))
            if row is None:
                db.add(AppSetting(key=ACTIVE_PROFILE_KEY, value=name, updated_by=updated_by))
            else:
                row.value = name
                row.updated_by = updated_by
            await db.commit()
    finally:
        await engine.dispose()

    with _state_lock:
        _active_name = name
        _active_cached_at = time.monotonic()
    return await apply_to_settings(force=True)


async def test_profile(profile: LlmProfile) -> dict[str, object]:
    """连通性测试：一次 max_tokens=8 的补全。返回值绝不包含 key 原文。"""
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                f"{profile.base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {profile.api_key}"},
                json={
                    "model": profile.model,
                    "messages": [{"role": "user", "content": "只回复两个字母：ok"}],
                    "max_tokens": 8,
                    "temperature": 0,
                },
            )
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"网络错误：{type(exc).__name__}"}
    latency_ms = int((time.monotonic() - started) * 1000)
    if response.status_code >= 400:
        return {
            "ok": False,
            "latency_ms": latency_ms,
            "error": f"HTTP {response.status_code}: {_provider_error(response)}",
        }
    return {"ok": True, "latency_ms": latency_ms, "model": profile.model}


def _provider_error(response: httpx.Response) -> str:
    """提取供应商错误里能给人看的一句话（截 200 字），失败就给通用文案。"""
    try:
        payload = response.json()
        message = payload.get("error", {}).get("message") or payload.get("message") or ""
    except Exception:
        message = ""
    message = str(message).strip()[:200]
    return message or "调用失败（响应不可解析）"
