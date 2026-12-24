"""自动研究分域（用户确认制）。

文献消化完成后自动提议领域：与用户现有域的实体集合算 Jaccard 重叠，
归入重叠最大的域；无重叠则用 LLM 从 top 实体起名建新域。所有提议都是
"待确认"状态——用户在图谱页点确认才生效，可改可删；未确认的域不参与
检索加权。刻意不设"固定研究方向"：领域是学出来的，用户只做确认。
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document
from app.models.knowledge_graph import KgNode

logger = logging.getLogger(__name__)

# 实体 Jaccard 重叠达到该值才归入已有域，否则提议新域。
# 论文级实体稀疏（两篇共享方法通常只占各自实体的小部分），实测 0.25 会把
# 同领域论文全拆成新域；0.12 能聚住，跨领域（重叠≈0）仍分得开。
ENTITY_OVERLAP_THRESHOLD = 0.12


def _valid_domain_name(name: str) -> bool:
    """领域名合法性：2-20 字、字母/汉字开头，不含数字/百分号/标点（实体碎片特征）。"""
    import re

    name = (name or "").strip()
    if not 2 <= len(name) <= 20:
        return False
    if any(ch in name for ch in "%×.:：（）/\\0123456789'“”「」"):
        return False
    return bool(re.match(r"^[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z \-]*$", name))


# ---------------------------------------------------------------------------
# 纯函数（便于单测）
# ---------------------------------------------------------------------------


def classify_domain(
    doc_entities: set[str],
    domain_entities: dict[str, set[str]],
    threshold: float = ENTITY_OVERLAP_THRESHOLD,
) -> tuple[str | None, float]:
    """按实体重叠把文档归入已有域；返回 (域名, 重叠分)，无匹配返回 (None, 0)。"""
    if not doc_entities or not domain_entities:
        return None, 0.0
    best_name, best_score = None, 0.0
    for name, entities in domain_entities.items():
        union = entities | doc_entities
        score = len(entities & doc_entities) / len(union) if union else 0.0
        if score > best_score:
            best_name, best_score = name, score
    if best_score < threshold:
        return None, best_score
    return best_name, best_score


def fallback_domain_name(entities: list[str]) -> str:
    """命名兜底：固定占位名（实体碎片不可靠），用户可在确认时调整。"""
    return "未命名领域" if not entities else entities[0][:20]


# ---------------------------------------------------------------------------
# LLM 起名
# ---------------------------------------------------------------------------

_NAMING_PROMPT = (
    "根据一篇论文抽取出的实体清单，判断这篇论文属于哪个研究领域。"
    "只输出 2-8 个字的领域名称（如：缺陷检测、LLM智能体、遥感图像），不要解释。"
)


async def _name_domain(entities: list[str]) -> str:
    from app.services.runtime.tool_utils import chat_complete

    # 推理型模型的思考也占输出预算：max_tokens=32 时输出全被思考吃掉，
    # 只剩实体碎片——实测 768 才能拿到干净领域名。
    message = await chat_complete(
        [
            {
                "role": "user",
                "content": (
                    f"实体清单：{'、'.join(entities[:15])}\n"
                    "判断这篇论文属于哪个研究领域。直接输出一个 2-8 字的领域名称，"
                    "不要输出思考过程，不要解释，不要复述实体。"
                ),
            }
        ],
        max_tokens=768,
        temperature=0.1,
    )
    name = str(message.get("content") or "").strip().strip("\"'。 ")
    return name[:30] if name else ""


# ---------------------------------------------------------------------------
# 数据访问与编排
# ---------------------------------------------------------------------------


async def _user_graph_entities(
    db: AsyncSession, user_id: UUID
) -> tuple[dict[str, set[str]], dict[str, str | None]]:
    """返回 (文档id → 实体名集合, 文档id → 当前域名)。"""
    nodes = list(
        (
            await db.execute(select(KgNode).where(KgNode.user_id == user_id))
        )
        .scalars()
        .all()
    )
    docs = list(
        (
            await db.execute(
                select(Document).where(
                    Document.user_id == user_id, Document.is_temporary.is_(False)
                )
            )
        )
        .scalars()
        .all()
    )
    doc_entities: dict[str, set[str]] = {}
    for node in nodes:
        for doc_key in node.doc_ids or []:
            doc_entities.setdefault(str(doc_key), set()).add(node.name)
    doc_domain = {str(doc.id): doc.research_direction for doc in docs}
    return doc_entities, doc_domain


async def propose_domain(db: AsyncSession, document: Document) -> str | None:
    """给文档提议领域并写入 research_direction（待确认）。失败只记日志。"""
    user_id = document.user_id
    doc_entities, doc_domain = await _user_graph_entities(db, user_id)
    doc_node_names = doc_entities.get(str(document.id), set())
    if not doc_node_names:
        return None

    domain_entities: dict[str, set[str]] = {}
    for doc_key, name in doc_domain.items():
        if name and doc_key != str(document.id):
            domain_entities.setdefault(name, set()).update(doc_entities.get(doc_key, set()))

    matched, _ = classify_domain(doc_node_names, domain_entities)
    if matched:
        document.research_direction = matched
        document.domain_confirmed = False
        logger.info("domain propose doc=%s domain=%s (matched)", document.id, matched)
        return matched

    # 起名：任务型实体优先（确定性、可控），LLM 兜底（需校验，防实体碎片）
    task_nodes = list(
        (
            await db.execute(
                select(KgNode)
                .where(
                    KgNode.user_id == user_id,
                    KgNode.type == "task",
                    KgNode.doc_ids.contains([str(document.id)]),
                )
                .order_by(KgNode.doc_count.desc())
            )
        )
        .scalars()
        .all()
    )
    entity_list = sorted(doc_node_names)
    name = next(
        (candidate for candidate in (node.name for node in task_nodes)
         if _valid_domain_name(candidate)),
        "",
    )
    if not name:
        try:
            name = await _name_domain(entity_list)
        except Exception as exc:  # noqa: BLE001 —— 起名失败走兜底
            logger.warning("domain naming failed doc=%s error=%s", document.id, exc)
            name = ""
    if not _valid_domain_name(name):
        name = fallback_domain_name(entity_list)

    document.research_direction = name
    document.domain_confirmed = False
    logger.info("domain propose doc=%s domain=%s (new)", document.id, name)
    return name


async def list_domains(db: AsyncSession, user_id: UUID) -> list[dict[str, Any]]:
    """用户的领域清单：域名、篇数、确认状态、各域文档明细。"""
    docs = list(
        (
            await db.execute(
                select(Document)
                .where(
                    Document.user_id == user_id,
                    Document.is_temporary.is_(False),
                )
                .order_by(Document.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    grouped: dict[str, dict[str, Any]] = {}
    for doc in docs:
        name = doc.research_direction
        if not name:
            continue
        bucket = grouped.setdefault(
            name, {"name": name, "total": 0, "confirmed": 0, "docs": []}
        )
        bucket["total"] += 1
        bucket["confirmed"] += 1 if doc.domain_confirmed else 0
        bucket["docs"].append(
            {
                "id": str(doc.id),
                "title": doc.title or "(未命名)",
                "confirmed": bool(doc.domain_confirmed),
            }
        )
    return sorted(grouped.values(), key=lambda item: -item["total"])


async def confirm_domain(db: AsyncSession, user_id: UUID, name: str) -> int:
    """确认一个域：其下全部文档 domain_confirmed=True。返回确认篇数。"""
    docs = list(
        (
            await db.execute(
                select(Document).where(
                    Document.user_id == user_id,
                    Document.research_direction == name,
                )
            )
        )
        .scalars()
        .all()
    )
    for doc in docs:
        doc.domain_confirmed = True
    await db.commit()
    return len(docs)


async def remove_domain(db: AsyncSession, user_id: UUID, name: str) -> int:
    """移除一个域：其下文档的领域标注清空（可重新提议）。返回影响篇数。"""
    docs = list(
        (
            await db.execute(
                select(Document).where(
                    Document.user_id == user_id,
                    Document.research_direction == name,
                )
            )
        )
        .scalars()
        .all()
    )
    for doc in docs:
        doc.research_direction = None
        doc.domain_confirmed = False
    await db.commit()
    return len(docs)


async def merge_domain(db: AsyncSession, user_id: UUID, source: str, target: str) -> int:
    """把 source 域的文献并入 target 域（用户手动合并，视为确认）。"""
    if source == target:
        return 0
    docs = list(
        (
            await db.execute(
                select(Document).where(
                    Document.user_id == user_id,
                    Document.research_direction == source,
                )
            )
        )
        .scalars()
        .all()
    )
    for doc in docs:
        doc.research_direction = target
        doc.domain_confirmed = True
    await db.commit()
    return len(docs)


async def reassign_document(
    db: AsyncSession, user_id: UUID, document_id: UUID, name: str | None
) -> Document | None:
    """用户手动指定单篇文献的领域（手动指定即视为确认；传空清除）。"""
    document = (
        await db.execute(
            select(Document).where(
                Document.id == document_id, Document.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if document is None:
        return None
    document.research_direction = name or None
    document.domain_confirmed = bool(name)
    await db.commit()
    return document
