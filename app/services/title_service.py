"""会话自动短标题（P4，借鉴 DSH 的 session-title）。

- 首轮回答结束后由前端显式调用一次端点触发（不放后台游离任务：
  游离任务会在测试的临时事件循环里建数据库连接，污染连接池）；
- 输入只有首条用户提问，一次小 LLM 调用（低温度、短输出）；
- 失败/无 key 时回退为提问的截断清洗版，绝不抛错；
- 已有正式标题（用户改名或已生成过）时不覆盖、也不调用 LLM。
"""

from __future__ import annotations

import logging
import re
from uuid import UUID

from sqlalchemy import select, update

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.models.conversation import Conversation

logger = logging.getLogger(__name__)
settings = get_settings()

DEFAULT_TITLES = ("", "新对话")
MAX_TITLE_CHARS = 20


def _clean_title(text: str) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", text or "")
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    cleaned = cleaned.strip("“”\"'「」《》 ")
    return cleaned[:MAX_TITLE_CHARS].strip()


def fallback_title(query: str) -> str:
    """LLM 不可用时的兜底标题：提问清洗后截断。"""
    cleaned = _clean_title(query)
    return cleaned or "新对话"


def _needs_title(title: str | None) -> bool:
    return (title or "").strip() in DEFAULT_TITLES


async def generate_title(query: str) -> str | None:
    """让模型把提问概括成短标题；失败返回 None。"""
    if not settings.llm_api_key or not (query or "").strip():
        return None
    from app.services.http_client import get_async_client

    prompt = (
        "把下面的用户提问概括成一个会话标题：不超过 12 个字，不要引号、不要标点结尾、"
        "不要 emoji，不要「关于/如何」以外的前缀词。只输出标题本身。\n\n"
        f"{query[:500]}"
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
                "temperature": 0.1,
                # 推理型模型 reasoning 先耗预算，预留 content 空间
                "max_tokens": 300,
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        content = (resp.json()["choices"][0]["message"].get("content") or "").strip()
        title = _clean_title(content.splitlines()[0] if content else "")
        return title or None
    except Exception as exc:
        logger.warning("会话标题生成失败: %s", exc)
        return None


def _plausible_title(title: str, query: str) -> bool:
    """守卫：标题必须和提问有词元交集（模型偶发返回无关文本时退回截断标题）。"""
    if not title:
        return False
    q = re.sub(r"\s+", "", query or "")
    t = re.sub(r"\s+", "", title)
    if not q or not t:
        return False
    for i in range(len(t) - 1):
        frag = t[i:i + 2]
        if re.fullmatch(r"[一-鿿A-Za-z0-9]{2}", frag) and frag in q:
            return True
    for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9.+_-]{1,}", t):
        if token.lower() in q.lower():
            return True
    return False


async def _load_title(conversation_id: UUID) -> str | None:
    async with AsyncSessionLocal() as db:
        row = await db.execute(
            select(Conversation.title).where(Conversation.id == conversation_id)
        )
        return row.scalar_one_or_none()


async def _write_title(conversation_id: UUID, title: str) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(title=title[:500])
        )
        await db.commit()


async def ensure_conversation_title(conversation_id: UUID, query: str) -> str | None:
    """给默认标题的会话生成短标题；返回最终标题（无需生成/失败返回 None）。

    异常一律吞掉——标题是增强功能，不能影响任何主流程。
    """
    if not (query or "").strip():
        return None
    try:
        current = await _load_title(conversation_id)
        if not _needs_title(current):
            return None  # 用户改过名或已生成过
        generated = await generate_title(query)
        title = (
            generated
            if generated and _plausible_title(generated, query)
            else fallback_title(query)
        )
        await _write_title(conversation_id, title)
        logger.info(
            "conversation title generated conversation=%s title=%s", conversation_id, title
        )
        return title
    except Exception as exc:
        logger.warning("会话标题落库失败 conversation=%s: %s", conversation_id, exc)
        return None
