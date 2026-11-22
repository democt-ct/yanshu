"""Agent 用户态上下文快照：把库/文献/笔记/卡片/共享注入系统提示词。

Agent 的工具只能"查"，但"有哪些库、最近传了什么、记过哪些笔记、共享给谁"
这类结构信息既不在提示词、也不在 ToolContext 里——不注入就只能反问或瞎猜。
快照保持精简（几百字），每次开聊查一次（毫秒级），失败不影响主流程。
"""

import logging
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document
from app.models.document_share import DocumentShare
from app.models.knowledge_library import KnowledgeLibrary
from app.models.note import Note
from app.models.wiki_page import WikiPage

logger = logging.getLogger(__name__)


def _clip(text: str | None, limit: int = 24) -> str:
    value = (text or "").strip().replace("\n", " ")
    return value if len(value) <= limit else value[: limit - 1] + "…"


async def build_user_snapshot(db: AsyncSession, user_id: UUID) -> str:
    """返回注入系统提示词的用户知识库快照；完全空库时返回空串。"""
    lines: list[str] = []

    lib_rows = (
        await db.execute(
            select(
                KnowledgeLibrary.name,
                KnowledgeLibrary.description,
                func.count(Document.id),
            )
            .outerjoin(
                Document,
                and_(
                    Document.library_id == KnowledgeLibrary.id,
                    Document.user_id == user_id,
                    Document.is_temporary.is_(False),
                ),
            )
            .where(KnowledgeLibrary.user_id == user_id)
            .group_by(KnowledgeLibrary.id, KnowledgeLibrary.name, KnowledgeLibrary.description)
            .order_by(KnowledgeLibrary.name)
        )
    ).all()
    unclassified = (
        await db.execute(
            select(func.count(Document.id)).where(
                Document.user_id == user_id,
                Document.is_temporary.is_(False),
                Document.library_id.is_(None),
            )
        )
    ).scalar() or 0

    if lib_rows or unclassified:
        # 库描述是建库时填的主题说明（如"PCB 缺陷检测"）：模型据此判断问题与
        # 库的相关性，决定要不要搜本地库。描述为空省略；截 20 字防快照膨胀。
        def _lib_label(name: str, description: str | None, count: int) -> str:
            desc = _clip(description, 20)
            return f"{name}（{count} 篇，{desc}）" if desc else f"{name}（{count} 篇）"

        libs = (
            "、".join(_lib_label(name, desc, count) for name, desc, count in lib_rows)
            or "（尚未建库）"
        )
        lines.append(f"- 知识库：{libs}；未分类 {unclassified} 篇")

    recent = (
        await db.execute(
            select(Document.title, KnowledgeLibrary.name)
            .outerjoin(KnowledgeLibrary, KnowledgeLibrary.id == Document.library_id)
            .where(Document.user_id == user_id, Document.is_temporary.is_(False))
            .order_by(Document.created_at.desc())
            .limit(5)
        )
    ).all()
    if recent:
        items = "｜".join(f"{_clip(title)}（{lib or '未分类'}）" for title, lib in recent)
        total_docs = sum(count for _, _, count in lib_rows) + unclassified
        lines.append(f"- 最近 {len(recent)} 篇（共 {total_docs} 篇）：{items}")

    note_rows = (
        (
            await db.execute(
                select(Note.title)
                .where(Note.user_id == user_id)
                .order_by(Note.created_at.desc())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    note_total = (
        await db.execute(select(func.count(Note.id)).where(Note.user_id == user_id))
    ).scalar() or 0
    if note_total:
        titles = "；".join(_clip(title, 20) for title in note_rows)
        lines.append(f"- 笔记 {note_total} 条：{titles}")

    card_total = (
        await db.execute(
            select(func.count(WikiPage.id)).where(
                WikiPage.user_id == user_id, WikiPage.page_type == "analysis"
            )
        )
    ).scalar() or 0
    if card_total:
        lines.append(f"- 知识卡片：{card_total} 张")

    shared_out = (
        await db.execute(
            select(func.count(DocumentShare.id))
            .join(Document, Document.id == DocumentShare.document_id)
            .where(Document.user_id == user_id)
        )
    ).scalar() or 0
    shared_in = (
        await db.execute(
            select(func.count(DocumentShare.id)).where(
                DocumentShare.grantee_user_id == user_id
            )
        )
    ).scalar() or 0
    if shared_out or shared_in:
        lines.append(f"- 共享：已共享出去 {shared_out} 篇；别人共享给我 {shared_in} 篇")

    if not lines:
        return ""

    header = (
        "## 用户知识库快照（截至本轮开始；需要精确数据请用 list_documents / "
        "search_knowledge 查，冲突时以工具结果为准）\n"
    )
    return header + "\n".join(lines)
