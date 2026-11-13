"""知识图谱路由：图谱浏览、研究画像、手动重建。"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import func, select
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
