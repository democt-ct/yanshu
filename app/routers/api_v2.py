"""Studio 工作台薄 JSON API（/api/v2），复用既有服务与严格多租户隔离。"""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.document import Document
from app.models.document_chunk import DocumentChunk
from app.models.message import Message
from app.models.user import User
from app.services import stream_broker
from app.services.conversation_service import (
    create_conversation,
    delete_conversation,
    get_conversation,
    list_conversations,
    set_conversation_mode,
)
from app.services.runtime.scenario import list_scenario_packs
from app.services.runtime.scenario_loader import get_scenario_registry

router = APIRouter(prefix="/api/v2", tags=["api-v2"])

_VALID_MODES = {"chat", "agent", "enterprise", "deep", "deep_research"}
_SHORT_HEX_RE = re.compile(r"^[0-9a-fA-F]{6,12}$")


def _is_valid_mode(mode: str | None) -> bool:
    if not mode:
        return False
    cleaned = mode.strip().lower()
    if cleaned in _VALID_MODES:
        return True
    return get_scenario_registry().get(cleaned) is not None


class CreateConversationRequest(BaseModel):
    title: str | None = Field(default=None, max_length=500)
    mode: str = Field(default="general_agent", max_length=64)
    document_ids: list[UUID] | None = None


class UpdateConversationRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=500)
    mode: str | None = Field(default=None, max_length=64)
    document_ids: list[UUID] | None = None


def _iso(dt: Any) -> str | None:
    return dt.isoformat() if dt is not None else None


def _serialize_conversation(conv: Any) -> dict[str, Any]:
    return {
        "id": str(conv.id),
        "title": conv.title,
        "mode": conv.mode or "chat",
        "document_ids": [str(d) for d in (conv.document_ids or [])],
        "created_at": _iso(conv.created_at),
        "updated_at": _iso(conv.updated_at),
    }


def _extract_tool_trace(meta: dict[str, Any]) -> list[dict[str, Any]]:
    raw_trace = meta.get("trace")
    if not isinstance(raw_trace, list):
        return []
    steps: list[dict[str, Any]] = []
    index_by_call_id: dict[str, int] = {}
    index_by_step: dict[str, int] = {}
    for item in raw_trace:
        if not isinstance(item, dict):
            continue
        step_key = str(item.get("step") or "")
        if not step_key.startswith("tool:"):
            continue
        m = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        call_id = str(m.get("call_id") or "")
        entry = {
            "step": step_key,
            "call_id": call_id or None,
            "idx": m.get("idx"),
            "round": m.get("round"),
            "tool": str(m.get("tool") or step_key.split(":", 1)[-1]),
            "status": str(item.get("status") or "ok"),
            "detail": str(item.get("detail") or ""),
            "args_summary": str(m.get("args_summary") or ""),
            "raw_args": str(m.get("raw_args") or ""),
            "raw_output": str(m.get("raw_output") or ""),
            "result_preview": str(m.get("result_preview") or ""),
            "result_count": m.get("result_count"),
            "ms": m.get("ms"),
            "ok": m.get("ok"),
            "render": m.get("render"),
        }
        existing_idx: int | None = None
        if call_id and call_id in index_by_call_id:
            existing_idx = index_by_call_id[call_id]
        elif step_key in index_by_step:
            existing_idx = index_by_step[step_key]
        if existing_idx is not None:
            prev = steps[existing_idx]
            merged = {**prev, **entry}
            for keep_field in ("args_summary", "raw_args"):
                if not merged.get(keep_field) and prev.get(keep_field):
                    merged[keep_field] = prev[keep_field]
            steps[existing_idx] = merged
        else:
            pos = len(steps)
            steps.append(entry)
            if call_id:
                index_by_call_id[call_id] = pos
            index_by_step[step_key] = pos
    return steps


def _extract_thinking_segments(meta: dict[str, Any]) -> list[dict[str, Any]]:
    raw_segments = meta.get("thinking_segments")
    segments: list[dict[str, Any]] = []
    if isinstance(raw_segments, list):
        for idx, item in enumerate(raw_segments, start=1):
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            segments.append(
                {
                    "round": int(item.get("round") or idx),
                    "text": text,
                    "ms": int(item.get("ms") or 0) or None,
                }
            )
    if segments:
        return segments
    fallback_text = str(meta.get("thinking") or "").strip()
    if fallback_text:
        ms = int(meta.get("thinking_ms") or 0) or None
        return [{"round": 1, "text": fallback_text, "ms": ms}]
    return []


def _extract_prose(meta: dict[str, Any]) -> list[str]:
    raw_trace = meta.get("trace")
    if not isinstance(raw_trace, list):
        return []
    items: list[str] = []
    for item in raw_trace:
        if not isinstance(item, dict):
            continue
        m = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        if m.get("kind") == "prose":
            text = str(item.get("detail") or "").strip()
            if text:
                items.append(text)
    return items


def _serialize_message(msg: Message) -> dict[str, Any]:
    meta = msg.meta if isinstance(msg.meta, dict) else {}
    delivery_card = (
        meta.get("delivery_card") if isinstance(meta.get("delivery_card"), dict) else None
    )
    anchor_map = (
        delivery_card.get("anchor_map")
        if delivery_card and isinstance(delivery_card.get("anchor_map"), dict)
        else (meta.get("anchor_map") if isinstance(meta.get("anchor_map"), dict) else {})
    )
    thinking_segments = _extract_thinking_segments(meta)
    thinking_text = str(meta.get("thinking") or "") or "\n\n".join(
        s["text"] for s in thinking_segments
    )
    thinking_ms = int(meta.get("thinking_ms") or 0) or None
    return {
        "id": str(msg.id),
        "role": msg.role,
        "content": msg.content,
        "thinking": thinking_text,
        "thinking_ms": thinking_ms,
        "thinking_segments": thinking_segments,
        "prose": _extract_prose(meta),
        "tool_trace": _extract_tool_trace(meta),
        "sources": list(msg.citations or []),
        "attachments": list(msg.attachments or []),
        "request_id": msg.request_id,
        "agentlens_trace_id": meta.get("agentlens_trace_id"),
        "anchor_map": anchor_map,
        "delivery_card": delivery_card,
        "created_at": _iso(msg.created_at),
    }


async def _validate_user_doc_ids(
    db: AsyncSession, user_id: UUID, doc_ids: list[UUID]
) -> list[UUID]:
    if not doc_ids:
        return []
    rows = (
        (
            await db.execute(
                select(Document.id).where(
                    Document.user_id == user_id,
                    Document.id.in_(doc_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    owned = set(rows)
    return [d for d in doc_ids if d in owned]


@router.get("/me")
async def api_me(
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """返回当前登录用户基本信息，供 /studio 统一顶栏展示。"""
    return {
        "id": str(current_user.id),
        "username": current_user.username,
        "email": current_user.email,
        "role": current_user.role,
    }


@router.get("/scenarios")
async def api_list_scenarios(
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """返回所有可见的声明式场景包列表，供工作台顶栏动态切换。"""
    _ = current_user
    packs = list_scenario_packs(visible_only=True)
    return {
        "scenarios": [
            {
                "id": pack.key,
                "label": pack.label,
                "subtitle": pack.subtitle,
                "manifest_hash": pack.manifest_hash,
                "aliases": list(pack.aliases),
                "supports_web": True,
                "default_include_web": False,
            }
            for pack in packs
        ]
    }


@router.get("/conversations")
async def api_list_conversations(
    q: str | None = Query(None, max_length=200),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """列出当前用户的最近对话及后台运行状态。"""
    convs = await list_conversations(
        db, current_user.id, limit=limit, exclude_modes=["insight"]
    )
    if q and q.strip():
        needle = q.strip().lower()
        convs = [c for c in convs if needle in (c.title or "").lower()]
    return {
        "conversations": [_serialize_conversation(c) for c in convs],
        "active_runs": stream_broker.list_active_runs(str(current_user.id)),
    }


@router.post("/conversations", status_code=status.HTTP_201_CREATED)
async def api_create_conversation(
    payload: CreateConversationRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """创建新对话并返回 JSON。"""
    owned_docs = (
        await _validate_user_doc_ids(db, current_user.id, payload.document_ids)
        if payload.document_ids
        else []
    )
    conv = await create_conversation(
        db,
        current_user.id,
        title=(payload.title or "").strip() or "新对话",
        document_ids=owned_docs,
    )
    mode = payload.mode.strip() if _is_valid_mode(payload.mode) else "general_agent"
    if mode != conv.mode:
        await set_conversation_mode(db, conv.id, mode)
        await db.refresh(conv)
    return _serialize_conversation(conv)


@router.patch("/conversations/{conversation_id}")
async def api_update_conversation(
    conversation_id: UUID,
    payload: UpdateConversationRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """重命名、修改模式或更新会话关联文档（严格校验归属）。"""
    conv = await get_conversation(db, conversation_id, current_user.id)
    if conv is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    if payload.title is not None:
        cleaned = payload.title.strip()
        if not cleaned:
            raise HTTPException(status_code=400, detail="会话标题不能为空")
        conv.title = cleaned
    if payload.mode is not None:
        if not _is_valid_mode(payload.mode):
            raise HTTPException(status_code=400, detail="不支持的对话模式")
        conv.mode = payload.mode.strip()
    if payload.document_ids is not None:
        conv.document_ids = await _validate_user_doc_ids(
            db, current_user.id, payload.document_ids
        )
    await db.commit()
    await db.refresh(conv)
    return _serialize_conversation(conv)


@router.delete("/conversations/{conversation_id}")
async def api_delete_conversation(
    conversation_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """删除当前用户的指定会话。"""
    deleted = await delete_conversation(db, conversation_id, current_user.id)
    if not deleted:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"deleted": True, "id": str(conversation_id)}


@router.get("/conversations/{conversation_id}")
async def api_get_conversation_detail(
    conversation_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """返回会话详情、历史消息、关联文档与后台活跃流状态。"""
    conv = await get_conversation(db, conversation_id, current_user.id)
    if conv is None:
        raise HTTPException(status_code=404, detail="会话不存在")

    msg_rows = (
        (
            await db.execute(
                select(Message)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.created_at.asc())
            )
        )
        .scalars()
        .all()
    )

    doc_ids = list(conv.document_ids or [])
    attached_docs: list[dict[str, Any]] = []
    if doc_ids:
        doc_rows = (
            (
                await db.execute(
                    select(Document).where(
                        Document.user_id == current_user.id,
                        Document.id.in_(doc_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        by_id = {d.id: d for d in doc_rows}
        for did in doc_ids:
            d = by_id.get(did)
            if d is None:
                continue
            attached_docs.append(
                {
                    "id": str(d.id),
                    "filename": d.file_name,
                    "title": d.title or d.file_name,
                    "file_type": d.file_type,
                    "status": d.status,
                    "is_temporary": bool(d.is_temporary),
                    "chunk_count": int(d.chunk_count or 0),
                }
            )

    active = stream_broker.get_active_run_for_conversation(
        str(current_user.id), str(conversation_id)
    )
    active_run = (
        {
            "request_id": active.request_id,
            "mode": active.mode,
            "started_at": active.started_at,
            "last_seq": active.seq,
        }
        if active is not None
        else None
    )

    return {
        "conversation": _serialize_conversation(conv),
        "messages": [_serialize_message(m) for m in msg_rows],
        "attached_documents": attached_docs,
        "active_run": active_run,
    }


@router.get("/documents")
async def api_list_documents(
    q: str | None = Query(None, max_length=200),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """返回当前用户知识库文档列表 JSON，供工作台快选挂载。"""
    stmt = select(Document).where(
        Document.user_id == current_user.id,
        Document.is_temporary.is_(False),
    )
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Document.file_name.ilike(pattern),
                Document.title.ilike(pattern),
            )
        )
    rows = (
        (await db.execute(stmt.order_by(Document.created_at.desc()).limit(limit)))
        .scalars()
        .all()
    )
    return {
        "documents": [
            {
                "id": str(d.id),
                "filename": d.file_name,
                "title": d.title or d.file_name,
                "file_type": d.file_type,
                "status": d.status,
                "page_count": int(d.chunk_count or 0),
                "chunk_count": int(d.chunk_count or 0),
                "created_at": _iso(d.created_at),
            }
            for d in rows
        ]
    }


async def _resolve_user_document(
    db: AsyncSession, user_id: UUID, document_ref: str
) -> Document | None:
    ref = (document_ref or "").strip()
    if not ref:
        return None
    try:
        full_uuid = UUID(ref)
        return (
            await db.execute(
                select(Document).where(
                    Document.id == full_uuid,
                    Document.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
    except ValueError:
        pass
    if _SHORT_HEX_RE.match(ref):
        return (
            await db.execute(
                select(Document)
                .where(
                    Document.user_id == user_id,
                    cast(Document.id, String).startswith(ref.lower()),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    return None


@router.get("/documents/{document_id}/excerpt")
async def api_get_document_excerpt(
    document_id: str,
    page: int | None = Query(None, ge=1),
    chunk: int | None = Query(None, ge=0),
    window: int = Query(1, ge=0, le=3),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """返回指定文档对应页/分块的原文片段与前后上下文，供右侧抽屉引用高亮。"""
    doc = await _resolve_user_document(db, current_user.id, document_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="文档不存在")

    rows = (
        (
            await db.execute(
                select(DocumentChunk)
                .where(DocumentChunk.document_id == doc.id)
                .order_by(DocumentChunk.chunk_index.asc())
            )
        )
        .scalars()
        .all()
    )

    def _chunk_page(c: DocumentChunk) -> int | None:
        meta = c.chunk_metadata if isinstance(c.chunk_metadata, dict) else {}
        raw = meta.get("page_num") or meta.get("page")
        try:
            return int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    def _pack(c: DocumentChunk) -> dict[str, Any]:
        return {
            "chunk_index": int(c.chunk_index),
            "page": _chunk_page(c),
            "content": c.content,
        }

    target_pos: int | None = None
    if chunk is not None:
        for i, c in enumerate(rows):
            if int(c.chunk_index) == chunk:
                target_pos = i
                break
    if target_pos is None and page is not None:
        for i, c in enumerate(rows):
            if _chunk_page(c) == page:
                target_pos = i
                break
    if target_pos is None and rows:
        target_pos = 0

    if target_pos is None:
        return {
            "document": {
                "id": str(doc.id),
                "filename": doc.file_name,
                "title": doc.title or doc.file_name,
                "file_type": doc.file_type,
            },
            "target": None,
            "before": [],
            "after": [],
        }

    start = max(0, target_pos - window)
    end = min(len(rows), target_pos + window + 1)
    return {
        "document": {
            "id": str(doc.id),
            "filename": doc.file_name,
            "title": doc.title or doc.file_name,
            "file_type": doc.file_type,
        },
        "target": _pack(rows[target_pos]),
        "before": [_pack(c) for c in rows[start:target_pos]],
        "after": [_pack(c) for c in rows[target_pos + 1 : end]],
    }
