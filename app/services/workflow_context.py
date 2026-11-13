"""Workflow 运行时辅助：精读卡的服务端准备工作（定位文献 + 取片段）。

设计目标：把"找文献/找内容"全部搬到服务端一次完成，模型只负责按固定小节写卡，
避免模型反复检索把时间与 token 烧光（实测 160s/26 轮/59 步的教训）。
"""

from __future__ import annotations

import re
from typing import Any


def title_score(title: str, query: str) -> float:
    """标题与提问的匹配分：英文/数字 token 命中为主，中文二字片段为辅。"""
    t = re.sub(r"\s+", "", (title or "").lower())
    q = re.sub(r"\s+", "", (query or "").lower())
    if not t or not q:
        return 0.0
    if t in q:
        return 100.0
    score = 0.0
    for token in re.findall(r"[a-z0-9][a-z0-9._-]{2,}", t):
        if token in q:
            score += 10.0
    for gram in re.findall(r"[\u4e00-\u9fff]{2}", t):
        if gram in q:
            score += 2.0
    return score


async def resolve_workflow_document(
    db: Any, query: str, user: Any
) -> tuple[str, str] | None:
    """按提问里的标题线索定位用户可见文献，返回 (document_id, 标题)。"""
    from app.services.document_service import list_documents as list_docs

    docs = await list_docs(
        db,
        limit=200,
        research_direction=getattr(user, "research_direction", None),
        viewer_user_id=getattr(user, "id", None),
    )
    best: tuple[float, str, str] | None = None
    for doc in docs:
        title = str(
            getattr(doc, "title", None) or getattr(doc, "file_name", "") or ""
        )
        score = title_score(title, query)
        if score <= 0:
            continue
        if best is None or score > best[0]:
            best = (score, str(getattr(doc, "id", "")), title)
    if best is None or best[0] < 10.0:
        return None
    return best[1], best[2]


async def _collect_fragments(
    db: Any, user: Any, document_id: str, title: str, limit: int = 10
) -> str:
    """用知识库检索取该文献的片段（优先同 document_id），拼成注入文本。"""
    from app.services.agent_tools import TOOL_REGISTRY, ToolContext

    spec = TOOL_REGISTRY.get("search_knowledge")
    if spec is None:
        return ""
    ctx = ToolContext(
        db=db,
        user_id=getattr(user, "id", None),
        research_direction=getattr(user, "research_direction", None),
    )
    try:
        result = await spec.handler(ctx, title, top_k=limit)
    except Exception:
        return ""
    matches = result.get("matches") or []
    own = [
        m
        for m in matches
        if str(m.get("document_id") or "") == str(document_id)
        and m.get("type") == "chunk"
    ]
    picked = own or [m for m in matches if m.get("type") == "chunk"]
    parts = [str(m.get("content") or "").strip()[:1500] for m in picked[:limit]]
    return "\n\n".join(p for p in parts if p)[:12000]


async def prepare_deep_read_context(
    db: Any, query: str, user: Any
) -> dict[str, str] | None:
    """精读卡准备：定位文献 + 取片段；找不到文献返回 None（走通用回退）。"""
    hit = await resolve_workflow_document(db, query, user)
    if hit is None:
        return None
    document_id, title = hit
    fragments = await _collect_fragments(db, user, document_id, title)
    return {"document_id": document_id, "title": title, "fragments": fragments}


def deep_read_prompt(document_id: str, title: str, fragments: str) -> str:
    """精读卡注入文案：已备好材料，模型只写卡、禁止再调工具。"""
    head = (
        "\n\n【精读卡执行上下文】目标文献："
        + title
        + "（document_id="
        + document_id
        + "）。"
    )
    if fragments:
        return (
            head
            + "\n服务器已读取该文献的可用片段（可能不完整）：\n\n"
            + fragments
            + "\n\n请直接基于以上片段输出六个小节；禁止再调用任何工具"
            "（不要再检索、不要读文件）。片段未覆盖的内容写“原文未提及”。"
        )
    return (
        head
        + "\n该文献暂时没有可用的正文片段。请直接输出六个小节，"
        + "每节内容写“原文未提及”，并在末尾注明"
        + "“全文不可读，需上传可解析版本或重新解析”；禁止调用工具。"
    )
