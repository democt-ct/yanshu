"""领域知识图谱与研究画像服务（F3）。

流程：文档解析完成 → 取标题/描述/前若干分块（≤6k 字）→ LLM 抽取结构化实体与
关系 → 归一化去重写入 kg_nodes/kg_edges → 按 doc_count 聚合出 user_profiles。

使用点：检索软加权（命中画像实体的结果靠前）、查询扩展（泛问题补画像术语）、
工作模式系统提示注入画像摘要。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document
from app.models.document_chunk import DocumentChunk
from app.models.knowledge_graph import KgEdge, KgNode, UserProfile

logger = logging.getLogger(__name__)

NODE_TYPES = ("method", "dataset", "metric", "task", "conclusion")
TYPE_LABELS = {
    "method": "方法",
    "dataset": "数据集",
    "metric": "指标",
    "task": "任务",
    "conclusion": "结论",
}
RELATIONS = {"uses", "evaluated_on", "improves", "compared_with", "supports"}
# 抽取请求里的复数键 → 节点类型
_PAYLOAD_KEYS = {
    "methods": "method",
    "datasets": "dataset",
    "metrics": "metric",
    "tasks": "task",
    "conclusions": "conclusion",
}
EXTRACT_MAX_CHARS = 6000
TOP_LIMITS = {"method": 8, "dataset": 6, "metric": 6, "task": 5, "conclusion": 5}
GENERIC_QUERY_HINTS = ("方法", "模型", "技术", "进展", "综述", "趋势", "对比")

EXTRACT_SYSTEM = (
    "你是科研文献信息抽取器。只输出一个 JSON 对象，不要解释、不要 Markdown 代码块。"
    "字段：methods/datasets/metrics/tasks/conclusions 为字符串数组；"
    "relations 为 {src,dst,relation} 数组，relation 只能是 "
    "uses/evaluated_on/improves/compared_with/supports，src/dst 必须是前面数组里出现过的名称。"
)


# ---------------------------------------------------------------------------
# 归一化与解析（纯函数，便于单测）
# ---------------------------------------------------------------------------


def normalize_name(name: str) -> str:
    """小写、去空格/下划线/连字符、去结尾版本号（YOLOv8 → yolo）。"""
    value = re.sub(r"[\s_\-]+", "", str(name or "").strip().lower())
    value = re.sub(r"v?\d+(?:\.\d+)*$", "", value)
    return value.strip()


def parse_extraction(text: str) -> dict[str, Any]:
    """容错解析 LLM 输出：剥代码块、截取最外层 JSON、校验字段。"""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("抽取结果为空")
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("抽取结果不是 JSON 对象")
    data = json.loads(raw[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("抽取结果顶层必须是对象")

    payload: dict[str, Any] = {key: [] for key in _PAYLOAD_KEYS}
    for key in _PAYLOAD_KEYS:
        for item in data.get(key) or []:
            if isinstance(item, str):
                name = item.strip()
                aliases: list[str] = []
            elif isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                aliases = [str(a).strip() for a in (item.get("aliases") or []) if str(a).strip()]
            else:
                continue
            if not name or not normalize_name(name):
                continue
            payload[key].append({"name": name[:200], "aliases": aliases[:10]})

    relations = []
    for rel in data.get("relations") or []:
        if not isinstance(rel, dict):
            continue
        src = str(rel.get("src") or "").strip()
        dst = str(rel.get("dst") or "").strip()
        relation = str(rel.get("relation") or "").strip()
        if src and dst and relation in RELATIONS and normalize_name(src) != normalize_name(dst):
            relations.append({"src": src, "dst": dst, "relation": relation})
    payload["relations"] = relations
    return payload


# ---------------------------------------------------------------------------
# 抽取
# ---------------------------------------------------------------------------


async def build_document_text(db: AsyncSession, document: Document) -> str:
    """标题 + 描述 + 前 6 个分块，截断到 6000 字。"""
    result = await db.execute(
        select(DocumentChunk)
        .where(DocumentChunk.document_id == document.id)
        .order_by(DocumentChunk.chunk_index.asc())
        .limit(6)
    )
    chunks = list(result.scalars().all())
    parts = [str(document.title or ""), str(document.description or "")]
    parts.extend(str(chunk.content or "") for chunk in chunks)
    return "\n".join(part for part in parts if part).strip()[:EXTRACT_MAX_CHARS]


async def _llm_extract(text: str) -> dict[str, Any]:
    from app.services.runtime.tool_utils import chat_complete

    message = await chat_complete(
        [
            {"role": "system", "content": EXTRACT_SYSTEM},
            {"role": "user", "content": text},
        ],
        max_tokens=2048,
        temperature=0.1,
    )
    return parse_extraction(str(message.get("content") or ""))


async def extract_document(db: AsyncSession, document: Document) -> dict[str, Any]:
    """抽取一篇文献并写入图谱，随后重建画像。失败重试一次后跳过并记录。"""
    text = await build_document_text(db, document)
    if not text:
        return {"ok": False, "error": "文档没有可抽取的文本"}

    payload: dict[str, Any] | None = None
    last_error = "unknown"
    for attempt in (1, 2):
        try:
            payload = await _llm_extract(text)
            break
        except Exception as exc:  # noqa: BLE001 —— 抽取失败要跳过而不是毁掉解析流水线
            last_error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "kg extract failed document=%s attempt=%d error=%s",
                document.id,
                attempt,
                last_error,
            )
    if payload is None:
        return {"ok": False, "error": last_error}

    stats = await upsert_graph(db, document.user_id, document.id, payload)
    profile = await rebuild_profile(db, document.user_id)
    # 自动分域提议（用户确认制）：失败不影响抽取主流程
    try:
        from app.services import domain_service

        await domain_service.propose_domain(db, document)
    except Exception:  # noqa: BLE001
        logger.warning("domain propose failed document=%s", document.id, exc_info=True)
    return {"ok": True, "profile_doc_count": profile.doc_count, **stats}


async def upsert_graph(
    db: AsyncSession,
    user_id: UUID,
    document_id: UUID,
    payload: dict[str, Any],
) -> dict[str, int]:
    """按 (user, type, normalized) 合并节点、按 (src,dst,relation,doc) 去重边。"""
    stats = {"nodes_created": 0, "nodes_updated": 0, "edges_created": 0}
    doc_key = str(document_id)
    by_normalized: dict[str, KgNode] = {}

    for payload_key, node_type in _PAYLOAD_KEYS.items():
        for item in payload.get(payload_key) or []:
            name = item["name"]
            normalized = normalize_name(name)
            if not normalized:
                continue
            node = (
                await db.execute(
                    select(KgNode).where(
                        KgNode.user_id == user_id,
                        KgNode.type == node_type,
                        KgNode.normalized == normalized,
                    )
                )
            ).scalar_one_or_none()
            if node is None:
                node = KgNode(
                    user_id=user_id,
                    type=node_type,
                    name=name,
                    normalized=normalized,
                    aliases=list(item.get("aliases") or []),
                    doc_ids=[doc_key],
                    doc_count=1,
                )
                db.add(node)
                await db.flush()
                stats["nodes_created"] += 1
            else:
                aliases = list(node.aliases or [])
                for alias in item.get("aliases") or []:
                    if alias not in aliases:
                        aliases.append(alias)
                node.aliases = aliases
                doc_ids = list(node.doc_ids or [])
                if doc_key not in doc_ids:
                    doc_ids.append(doc_key)
                    node.doc_ids = doc_ids
                    node.doc_count = len(doc_ids)
                    stats["nodes_updated"] += 1
            by_normalized.setdefault(normalized, node)

    for rel in payload.get("relations") or []:
        src = by_normalized.get(normalize_name(rel["src"]))
        dst = by_normalized.get(normalize_name(rel["dst"]))
        if src is None or dst is None or src.id == dst.id:
            continue
        exists = (
            await db.execute(
                select(KgEdge.id).where(
                    KgEdge.user_id == user_id,
                    KgEdge.src_id == src.id,
                    KgEdge.dst_id == dst.id,
                    KgEdge.relation == rel["relation"],
                    KgEdge.evidence_doc_id == document_id,
                )
            )
        ).first()
        if exists:
            continue
        db.add(
            KgEdge(
                user_id=user_id,
                src_id=src.id,
                dst_id=dst.id,
                relation=rel["relation"],
                evidence_doc_id=document_id,
                confidence=0.7,
            )
        )
        stats["edges_created"] += 1

    await db.commit()
    return stats


# ---------------------------------------------------------------------------
# 画像
# ---------------------------------------------------------------------------


def _top_entries(nodes: list[KgNode], node_type: str) -> list[dict[str, Any]]:
    limit = TOP_LIMITS[node_type]
    selected = sorted(
        (node for node in nodes if node.type == node_type),
        key=lambda node: (-node.doc_count, node.name.lower()),
    )[:limit]
    return [{"name": node.name, "doc_count": node.doc_count} for node in selected]


def aggregate_profile(nodes: list[KgNode]) -> dict[str, Any]:
    """纯函数：由节点列表聚合出画像字段。"""
    topics = _top_entries(nodes, "task") + _top_entries(nodes, "conclusion")
    doc_ids: set[str] = set()
    for node in nodes:
        doc_ids.update(str(item) for item in (node.doc_ids or []))
    methods = _top_entries(nodes, "method")
    datasets = _top_entries(nodes, "dataset")
    metrics = _top_entries(nodes, "metric")
    summary_parts = []
    for label, entries in (("方法", methods), ("数据集", datasets), ("任务", topics)):
        names = [entry["name"] for entry in entries[:4]]
        if names:
            summary_parts.append(f"{label}：{'、'.join(names)}")
    return {
        "topics": topics,
        "methods": methods,
        "datasets": datasets,
        "metrics": metrics,
        "summary": "；".join(summary_parts)[:400],
        "doc_count": len(doc_ids),
    }


async def rebuild_profile(db: AsyncSession, user_id: UUID) -> UserProfile:
    """从当前图谱重建用户画像（幂等）。"""
    nodes = list(
        (await db.execute(select(KgNode).where(KgNode.user_id == user_id)))
        .scalars()
        .all()
    )
    data = aggregate_profile(nodes)
    profile = (
        await db.execute(select(UserProfile).where(UserProfile.user_id == user_id))
    ).scalar_one_or_none()
    if profile is None:
        profile = UserProfile(user_id=user_id)
        db.add(profile)
    profile.topics = data["topics"]
    profile.methods = data["methods"]
    profile.datasets = data["datasets"]
    profile.metrics = data["metrics"]
    profile.summary = data["summary"]
    profile.doc_count = data["doc_count"]
    await db.commit()
    await db.refresh(profile)
    return profile


async def get_profile(db: AsyncSession, user_id: UUID) -> UserProfile | None:
    return (
        await db.execute(select(UserProfile).where(UserProfile.user_id == user_id))
    ).scalar_one_or_none()


def profile_terms(profile: UserProfile | None, limit: int = 12) -> list[str]:
    """检索加权用的实体名列表（方法/数据集/指标）。"""
    if profile is None:
        return []
    terms: list[str] = []
    for entries in (profile.methods or [], profile.datasets or [], profile.metrics or []):
        for entry in entries:
            name = str(entry.get("name") or "").strip() if isinstance(entry, dict) else ""
            if name and name not in terms:
                terms.append(name)
    return terms[:limit]


def profile_prompt_text(profile: UserProfile | None) -> str:
    """工作模式系统提示里的画像摘要（≤200 字）。"""
    if profile is None or not profile.summary:
        return ""
    return f"用户研究画像（自动从文献库聚合）：{profile.summary}"[:200]


async def profile_prompt(db: AsyncSession, user_id: UUID) -> str:
    return profile_prompt_text(await get_profile(db, user_id))


# ---------------------------------------------------------------------------
# 检索加权与查询扩展
# ---------------------------------------------------------------------------


def boost_items(items: list[Any], terms: list[str], max_lift: int = 3) -> list[Any]:
    """按画像实体命中数做“有限上浮”：最多前移 max_lift 位。

    为什么限制位移：实测把命中项直接排到最前会把黄金片段挤出前六；软加权只该
    微调顺序，不该改变检索的召回集合。
    """
    if not terms or not items:
        return items
    lowered = [term.lower() for term in terms]
    keyed: list[tuple[int, int, Any]] = []
    for index, item in enumerate(items):
        text = str(getattr(item, "content", "") or "").lower()
        hits = sum(1 for term in lowered if term in text)
        keyed.append((max(0, index - min(hits, max_lift)), index, item))
    keyed.sort(key=lambda row: (row[0], row[1]))
    return [row[2] for row in keyed]


def expand_query(query: str, terms: list[str]) -> str:
    """泛问题才补画像术语；具体问题保持原样，避免加权把正确结果挤掉。"""
    text = str(query or "").strip()
    if not text or not terms or not any(hint in text for hint in GENERIC_QUERY_HINTS):
        return text
    lowered = text.lower()
    extras = [term for term in terms if term.lower() not in lowered][:2]
    return f"{text} {' '.join(extras)}".strip() if extras else text
