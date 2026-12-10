"""会话记忆（P1 记忆重构）：记忆卡落库 + 增量压缩 + 预算触发。

与旧的 `_smart_truncate_messages` 的区别（借鉴业界压缩记忆的做法）：

- **记忆卡持久化**：压缩结果写在 `conversations.memory_card`，跨轮复用；
  旧实现每轮请求都现场让 LLM 重新压缩一遍早期消息，纯浪费。
- **增量压缩**：只压缩"记忆卡还没覆盖"的早期消息，合并进已有卡；
  卡里记录 `covered_message_id`，已覆盖的消息永不重压。
- **预算触发**：按字符预算（≈token 预算）触发压缩，而不是数消息条数。
- **最近消息保真**：最近 KEEP_RECENT_MESSAGES 条永远保留原文，不进摘要。

装配顺序（发给模型的上下文）：系统提示词（调用方拼）→ 记忆卡 system 消息 →
最近消息原文 → 当前问题。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, update

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.models.conversation import Conversation

logger = logging.getLogger(__name__)
settings = get_settings()

KEEP_RECENT_MESSAGES = 8        # 永远保留原文的最近消息数
MAX_RECENT_CHARS = 8000         # 最近消息的字符预算（超出从旧到新丢）
COMPRESS_TRIGGER_CHARS = 6000   # 未覆盖旧消息超过该字符数 → 触发增量压缩
FIRST_COMPRESS_MIN_MESSAGES = 10  # 首次压缩的最少消息数（沿用旧行为，避免过早压缩）
COMPRESS_INPUT_CHARS = 6000     # 单次压缩输入上限（超出截断并标注）


def card_to_message(card: dict[str, Any] | None) -> dict[str, str] | None:
    """记忆卡 dict → 注入上下文的 system 消息。

    2026-12-10 泛化为领域无关 6 字段（topic/key_entities/constraints/
    conclusions/open_questions/summary）；存量旧卡的 methods/datasets
    兜底并入 key_entities 渲染——零迁移，旧卡照常可用。
    """
    if not isinstance(card, dict):
        return None
    parts: list[str] = []
    if card.get("topic"):
        parts.append(f"主题：{card['topic']}")
    entities = [str(e) for e in (card.get("key_entities") or []) if str(e).strip()]
    # 旧卡兼容：methods / datasets 兜底并入实体清单（去重、保持原顺序）
    for legacy in ("methods", "datasets"):
        for item in card.get(legacy) or []:
            text = str(item).strip()
            if text and text not in entities:
                entities.append(text)
    if entities:
        parts.append("关键对象：" + "、".join(entities))
    if card.get("constraints"):
        parts.append("用户约束与已否决方案：" + "；".join(map(str, card["constraints"])))
    if card.get("conclusions"):
        parts.append("已确认结论：" + "；".join(map(str, card["conclusions"])))
    if card.get("open_questions"):
        parts.append("未决问题：" + "；".join(map(str, card["open_questions"])))
    if card.get("summary"):
        parts.append(f"摘要：{card['summary']}")
    if not parts:
        return None
    return {"role": "system", "content": "【对话记忆（较早轮次已压缩）】\n" + "\n".join(parts)}


def _render_messages_for_prompt(messages: list[dict[str, Any]]) -> str:
    lines = [
        f"{'用户' if m.get('role') == 'user' else 'AI'}: {str(m.get('content') or '')[:400]}"
        for m in messages
    ]
    text = "\n".join(lines)
    if len(text) > COMPRESS_INPUT_CHARS:
        text = text[:COMPRESS_INPUT_CHARS] + "\n[早期对话已截断]"
    return text


def _parse_card(content: str) -> dict[str, Any] | None:
    """解析模型输出；JSON 失败时退化为平铺摘要卡（不丢信息）。"""
    content = content.strip()
    if not content:
        return None
    try:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content)
        card = json.loads(cleaned)
        if isinstance(card, dict) and card.get("topic"):
            return card
    except (json.JSONDecodeError, ValueError):
        logger.warning("记忆卡 JSON 解析失败，退化为平铺摘要")
    return {"topic": "早期对话", "summary": content[:800]}


async def compress_memory_card(
    existing: dict[str, Any] | None,
    messages: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """把「已有记忆卡 + 新增早期消息」合并成更新后的记忆卡；失败返回 None。"""
    if not messages or not settings.llm_api_key:
        return None

    from app.services.http_client import get_async_client

    existing_json = json.dumps(existing, ensure_ascii=False) if existing else "（无，首张卡）"
    prompt = (
        "你是对话记忆整理器（领域无关：科研问答与企业核查对话通用）。"
        "下面是已有记忆卡与新增的一段早期对话，请合并成更新后的记忆卡，"
        "只输出 JSON（不要 markdown 代码块）：\n"
        "{"
        '\n  "topic": "这段对话讨论的主题（一句话）",'
        '\n  "key_entities": ["关键对象、术语、模型/数据集、合同/标段/条款或文档版本号（保留原文）"],'
        '\n  "constraints": ["用户明确约束、计算口径约定、已否决的方案（重点保留，防止长对话后遗忘或重复试错）"],'
        '\n  "conclusions": ["已达成的结论或事实，优先保留具体数值与引用锚点"],'
        '\n  "open_questions": ["尚未解决的问题或待办"],'
        '\n  "summary": "300字以内的连贯摘要，保留关键数值"'
        "\n}"
        "\n\n规则：新对话与旧卡冲突时以新信息为准；只依据给定内容，不要杜撰；"
        "没有的维度留空数组；卡片保持精简（总长不超过 800 字）。\n\n"
        f"已有记忆卡：\n{existing_json}\n\n"
        f"新增对话：\n{_render_messages_for_prompt(messages)}"
    )
    try:
        client = get_async_client()
        resp = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": 0.2,
                # 推理型模型 reasoning 先耗预算，需预留 content 空间
                "max_tokens": 1500,
            },
            timeout=20.0,
        )
        resp.raise_for_status()
        content = (resp.json()["choices"][0]["message"].get("content") or "").strip()
        return _parse_card(content)
    except Exception as exc:
        logger.warning("记忆卡压缩失败: %s", exc)
        return None


async def _load_memory_card(conversation_id: UUID) -> dict[str, Any] | None:
    async with AsyncSessionLocal() as db:
        row = await db.execute(
            select(Conversation.memory_card).where(Conversation.id == conversation_id)
        )
        card = row.scalar_one_or_none()
        return card if isinstance(card, dict) else None


async def _save_memory_card(conversation_id: UUID, card: dict[str, Any]) -> None:
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(memory_card=card)
            )
            await db.commit()
    except Exception as exc:
        logger.warning("记忆卡落库失败 conversation=%s: %s", conversation_id, exc)


def _trim_recent(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    """最近消息按字符预算从旧到新丢弃，只保留 role/content。"""
    recent = list(messages)
    total = sum(len(str(m.get("content") or "")) for m in recent)
    while total > MAX_RECENT_CHARS and len(recent) > 1:
        dropped = recent.pop(0)
        total -= len(str(dropped.get("content") or ""))
    return [
        {"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")}
        for m in recent
    ]


async def assemble_previous_messages(
    conversation_id: UUID,
    messages: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """装配发给模型的早期消息：记忆卡 + 最近原文，必要时增量压缩并落库。

    Args:
        conversation_id: 会话 ID
        messages: 历史消息 [{id, role, content}]（按时间有序，不含当前问题）
    """
    if not messages:
        return []

    card = await _load_memory_card(conversation_id)
    covered_id = str((card or {}).get("covered_message_id") or "")

    # 找到记忆卡覆盖到的位置；覆盖id找不到（异常）时视全部未覆盖，但保留卡
    start = 0
    if covered_id:
        for i, m in enumerate(messages):
            if str(m.get("id") or "") == covered_id:
                start = i + 1
                break

    uncovered = messages[start:]
    keep_n = min(len(uncovered), KEEP_RECENT_MESSAGES)
    keep = uncovered[len(uncovered) - keep_n:] if keep_n else []
    older = uncovered[: len(uncovered) - keep_n]

    older_chars = sum(len(str(m.get("content") or "")) for m in older)
    should_compress = bool(older) and (
        older_chars > COMPRESS_TRIGGER_CHARS
        or (card is None and len(older) >= FIRST_COMPRESS_MIN_MESSAGES)
    )

    compressed_ok = False
    if should_compress:
        merged = await compress_memory_card(card, older)
        if merged:
            merged["covered_message_id"] = str(older[-1].get("id") or "")
            merged["updated_at"] = datetime.now(UTC).isoformat()
            prev_count = int((card or {}).get("covered_count") or 0)
            merged["covered_count"] = prev_count + len(older)
            await _save_memory_card(conversation_id, merged)
            card = merged
            compressed_ok = True
            logger.info(
                "memory_card updated conversation=%s covered_total=%s new=%d",
                conversation_id,
                merged.get("covered_count"),
                len(older),
            )

    assembled: list[dict[str, str]] = []
    card_msg = card_to_message(card)
    if card_msg:
        assembled.append(card_msg)
    # 压缩成功 → 旧消息已进卡，只留最近原文；
    # 未触发/失败 → 旧消息原文继续携带（按预算截断，绝不静默丢弃）
    assembled.extend(_trim_recent(keep if compressed_ok else uncovered))
    return assembled
