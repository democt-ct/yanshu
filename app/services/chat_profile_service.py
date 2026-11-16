"""跨会话对话画像服务。

数据来源：会话记忆卡（chat_memory_service 增量压缩产物，含 topic/methods/
datasets/open_questions/summary）。规则化合并（不额外调 LLM，零成本、幂等）：
- topics 保留最近 5 个（新在前）
- methods / datasets / open_questions 去重后保留最近 N 个（超出丢最旧）
- 按记忆卡 updated_at 判断某会话是否有新内容，避免重复合并
- 渲染成一行注入 Agent 系统提示（≤260 字）
"""

from __future__ import annotations

import logging
import re
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.chat_profile import ChatProfile
from app.models.conversation import Conversation

logger = logging.getLogger(__name__)

_LIST_CAPS = {"methods": 30, "datasets": 20, "open_questions": 10}
_TOPICS_CAP = 5


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _merge_list(existing: list[str], incoming: list[str], cap: int) -> list[str]:
    """按首次出现去重；超出上限时丢最旧（保留最近信息）。"""
    seen: set[str] = set()
    merged: list[str] = []
    for item in [*(existing or []), *(incoming or [])]:
        text = str(item or "").strip()
        key = _norm(text)
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(text)
    return merged[-cap:] if len(merged) > cap else merged


def merge_card_into_profile(profile: dict | None, card: dict) -> dict:
    """纯函数：把一张记忆卡合并进画像（不触碰数据库，便于单测）。"""
    base = dict(profile or {})
    topic = str(card.get("topic") or "").strip()
    topics = [str(t).strip() for t in (base.get("topics") or []) if str(t).strip()]
    if topic:
        topics = [topic] + [t for t in topics if _norm(t) != _norm(topic)]
    base["topics"] = topics[:_TOPICS_CAP]
    for field, cap in _LIST_CAPS.items():
        base[field] = _merge_list(
            [str(x) for x in (base.get(field) or [])],
            [str(x) for x in (card.get(field) or [])],
            cap,
        )
    base["conversations_count"] = int(base.get("conversations_count") or 0) + 1
    if card.get("summary"):
        base["last_summary"] = str(card["summary"])[:300]
    return base


async def _get_row(db: AsyncSession, user_id: UUID) -> ChatProfile | None:
    result = await db.execute(select(ChatProfile).where(ChatProfile.user_id == user_id))
    return result.scalar_one_or_none()


async def maybe_merge_profile(user_id: UUID, conversation_id: UUID) -> bool:
    """会话收尾钩子：记忆卡有更新则合并进用户画像（幂等、失败不影响主流程）。"""
    try:
        async with AsyncSessionLocal() as db:
            card_row = await db.execute(
                select(Conversation.memory_card).where(Conversation.id == conversation_id)
            )
            card = card_row.scalar_one_or_none()
            if not isinstance(card, dict) or not card:
                return False
            marker = str(card.get("updated_at") or "")
            if not marker:
                return False
            row = await _get_row(db, user_id)
            current = dict(row.profile) if row and isinstance(row.profile, dict) else {}
            merged_cards = dict(current.get("merged_cards") or {})
            if merged_cards.get(str(conversation_id)) == marker:
                return False
            new_profile = merge_card_into_profile(
                {k: v for k, v in current.items() if k != "merged_cards"}, card
            )
            merged_cards[str(conversation_id)] = marker
            new_profile["merged_cards"] = merged_cards
            if row is None:
                db.add(ChatProfile(user_id=user_id, profile=new_profile))
            else:
                row.profile = new_profile
            await db.commit()
            logger.info(
                "chat_profile merged user=%s conv=%s count=%s",
                user_id,
                conversation_id,
                new_profile.get("conversations_count"),
            )
            return True
    except Exception:
        logger.warning(
            "对话画像合并失败 user=%s conv=%s", user_id, conversation_id, exc_info=True
        )
        return False


def render_profile_line(profile: dict | None) -> str:
    """画像 → 注入系统提示的一行文本（≤260 字）；空画像返回空串。"""
    data = profile or {}
    parts: list[str] = []
    topics = [str(t) for t in (data.get("topics") or []) if str(t).strip()][:3]
    if topics:
        parts.append("常问主题：" + "、".join(topics))
    methods = [str(t) for t in (data.get("methods") or []) if str(t).strip()][-6:]
    if methods:
        parts.append("关注方法：" + "、".join(methods))
    datasets = [str(t) for t in (data.get("datasets") or []) if str(t).strip()][-4:]
    if datasets:
        parts.append("常用数据集：" + "、".join(datasets))
    questions = [str(t) for t in (data.get("open_questions") or []) if str(t).strip()][-2:]
    if questions:
        parts.append("待解决问题：" + "、".join(questions))
    if not parts:
        return ""
    return ("用户对话画像（跨会话累积，仅供个性化参考，不要逐条复述）："
            + "；".join(parts))[:260]


async def get_profile_prompt(user_id: UUID) -> str:
    """读取并渲染用户对话画像，供 Agent 系统提示注入；失败返回空串。"""
    try:
        async with AsyncSessionLocal() as db:
            row = await _get_row(db, user_id)
            return render_profile_line(row.profile if row else None)
    except Exception:
        logger.warning("对话画像读取失败 user=%s", user_id, exc_info=True)
        return ""
