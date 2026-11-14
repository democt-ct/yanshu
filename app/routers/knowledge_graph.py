"""知识图谱路由：图谱浏览、研究画像、手动重建。"""

from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.document import Document
from app.models.knowledge_graph import KgEdge, KgNode
from app.models.user import User
from app.services import kg_service
from app.tasks.kg_tasks import extract_kg
from app.templating import templates

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/knowledge-graph", tags=["knowledge-graph"])

_TYPE_ORDER = ("method", "dataset", "metric", "task", "conclusion")


@router.get("", response_class=HTMLResponse)
async def graph_index(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> HTMLResponse:
    """图谱页：按类型列出高频节点 + 关系数 + 画像摘要。"""
    nodes = list(
        (
            await db.execute(
                select(KgNode)
                .where(KgNode.user_id == current_user.id)
                .order_by(KgNode.type.asc(), KgNode.doc_count.desc())
            )
        )
        .scalars()
        .all()
    )
    edge_count = (
        await db.execute(
            select(func.count()).select_from(KgEdge).where(KgEdge.user_id == current_user.id)
        )
    ).scalar_one()
    profile = await kg_service.get_profile(db, current_user.id)

    grouped = {node_type: [] for node_type in _TYPE_ORDER}
    for node in nodes:
        grouped.setdefault(node.type, []).append(node)

    return templates.TemplateResponse(
        request,
        "knowledge_graph/index.html",
        {
            "user": current_user,
            "grouped": grouped,
            "type_labels": kg_service.TYPE_LABELS,
            "edge_count": edge_count,
            "node_count": len(nodes),
            "profile": profile,
        },
    )


@router.get("/data")
async def graph_data(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    """关系图数据：按覆盖文献数取前 80 个节点 + 它们之间的关系边。"""
    nodes = list(
        (
            await db.execute(
                select(KgNode)
                .where(KgNode.user_id == current_user.id)
                .order_by(KgNode.doc_count.desc(), KgNode.name.asc())
                .limit(80)
            )
        )
        .scalars()
        .all()
    )
    node_ids = {node.id for node in nodes}
    edges: list[dict[str, str]] = []
    if node_ids:
        rows = (
            await db.execute(select(KgEdge).where(KgEdge.user_id == current_user.id))
        ).scalars().all()
        edges = [
            {
                "source": str(edge.src_id),
                "target": str(edge.dst_id),
                "relation": edge.relation,
            }
            for edge in rows
            if edge.src_id in node_ids and edge.dst_id in node_ids
        ][:200]
    return JSONResponse(
        {
            "nodes": [
                {
                    "id": str(node.id),
                    "name": node.name,
                    "type": node.type,
                    "doc_count": node.doc_count,
                }
                for node in nodes
            ],
            "edges": edges,
        }
    )


@router.get("/node/{node_id}")
async def node_detail(
    node_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    """实体详情：关系分组 + 来源文献——点击实体弹证据抽屉的数据源。"""
    node = (
        await db.execute(
            select(KgNode).where(
                KgNode.id == node_id, KgNode.user_id == current_user.id
            )
        )
    ).scalar_one_or_none()
    if node is None:
        raise HTTPException(status_code=404, detail="实体不存在")

    edges = list(
        (
            await db.execute(
                select(KgEdge).where(
                    KgEdge.user_id == current_user.id,
                    or_(KgEdge.src_id == node_id, KgEdge.dst_id == node_id),
                )
            )
        )
        .scalars()
        .all()
    )
    neighbor_ids = {
        edge.dst_id if edge.src_id == node_id else edge.src_id for edge in edges
    }
    neighbors_map: dict = {}
    if neighbor_ids:
        rows = (
            await db.execute(select(KgNode).where(KgNode.id.in_(neighbor_ids)))
        ).scalars().all()
        neighbors_map = {row.id: row for row in rows}

    neighbors = []
    for edge in edges:
        direction = "out" if edge.src_id == node_id else "in"
        other_id = edge.dst_id if direction == "out" else edge.src_id
        other = neighbors_map.get(other_id)
        if other is None:
            continue
        neighbors.append(
            {
                "id": str(other.id),
                "name": other.name,
                "type": other.type,
                "relation": edge.relation,
                "direction": direction,
            }
        )

    doc_ids = [UUID(value) for value in (node.doc_ids or [])]
    docs: list[dict[str, str]] = []
    if doc_ids:
        rows = (
            await db.execute(
                select(Document.id, Document.title).where(Document.id.in_(doc_ids))
            )
        ).all()
        docs = [
            {"id": str(row.id), "title": row.title or "(未命名文献)"}
            for row in rows
        ]

    return JSONResponse(
        {
            "node": {
                "id": str(node.id),
                "name": node.name,
                "type": node.type,
                "doc_count": node.doc_count,
            },
            "neighbors": neighbors,
            "docs": docs,
        }
    )


@router.post("/rebuild")
async def rebuild_graph(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> JSONResponse:
    """把当前用户已完成的文献重新入队抽取（幂等，可重复点）。"""
    documents = list(
        (
            await db.execute(
                select(Document.id).where(
                    Document.user_id == current_user.id,
                    Document.status == "completed",
                    Document.is_temporary.is_(False),
                )
            )
        )
        .scalars()
        .all()
    )
    queued = 0
    for document_id in documents:
        try:
            extract_kg.delay(str(document_id))
            queued += 1
        except Exception:  # noqa: BLE001 —— 队列不可用时不让页面报错
            logger.warning("知识图谱重建入队失败: %s", document_id, exc_info=True)
    return JSONResponse({"queued": queued, "total": len(documents)})
