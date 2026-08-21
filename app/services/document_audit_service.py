"""共享文献方向自动审核：按标题+摘要判别与目标方向的匹配度。

判定链路：
1. 标题+摘要 embedding 与各方向画像（DIRECTION_AUDIT_PROFILES）的余弦相似度；
2. ≥ AUDIT_SIM_HIGH 自动通过；< AUDIT_SIM_LOW 判不匹配并建议更匹配的方向；
3. 中间地带调一次 LLM 判定；任何异常都降级为 pending，绝不阻断处理流水线。

个人文档（visibility='personal'）不参与审核，review_status 保持 NULL。
"""

import json
import logging
import math
import re
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.constants import DIRECTION_AUDIT_PROFILES, DIRECTION_LABELS
from app.models.document import Document
from app.services.document_parser import ParsedDocument, parse_document
from app.services.embedding_service import embed_texts
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)
settings = get_settings()

_ABSTRACT_HEADING_RE = re.compile(r"^(abstract|摘要)\b", re.IGNORECASE)
_ABSTRACT_SPAN_RE = re.compile(
    r"\babstract\b[\s—:\-]*(.*?)(?:\b(?:1\.?\s+)?introduction\b|keywords|关键词|关键字)",
    re.IGNORECASE | re.DOTALL,
)

# 方向画像 embedding 的进程内缓存（key 含模型名，换模型自动失效）
_profile_embeddings: dict[str, list[float]] = {}


def _extract_abstract(parsed: ParsedDocument) -> str:
    """从解析结果中提取摘要；提取失败返回空串。"""
    max_chars = settings.audit_abstract_max_chars

    # 1. 优先：Abstract/摘要 标题之后的正文段落
    sections = parsed.sections or []
    for i, sec in enumerate(sections):
        if sec.get("type") != "heading" or not _ABSTRACT_HEADING_RE.match(
            sec.get("text", "").strip()
        ):
            continue
        parts: list[str] = []
        total = 0
        for nxt in sections[i + 1 :]:
            if nxt.get("type") == "heading":
                break
            if nxt.get("type") == "paragraph":
                parts.append(nxt["text"])
                total += len(nxt["text"])
                if total > max_chars:
                    break
        text = " ".join(parts).strip()
        if len(text) >= 100:
            return text[:max_chars]

    # 2. 回退：全文中 abstract…introduction/keywords 之间的文本
    match = _ABSTRACT_SPAN_RE.search(parsed.text[:8000])
    if match:
        text = re.sub(r"\s+", " ", match.group(1)).strip()
        if len(text) >= 100:
            return text[:max_chars]

    # 3. 兜底：正文开头一段（arXiv 等无显式 Abstract 标头的版式）
    fallback = re.sub(r"\s+", " ", parsed.text[:max_chars]).strip()
    return fallback if len(fallback) >= 100 else ""


def _profile_reference_text(direction: str) -> str:
    profile = DIRECTION_AUDIT_PROFILES[direction]
    keywords = "、".join(profile["keywords"])
    return (
        f"{DIRECTION_LABELS.get(direction, direction)}：{profile['description']} 关键词：{keywords}"
    )


async def _get_profile_embeddings() -> dict[str, list[float]]:
    """获取全部方向画像的 embedding（进程内缓存）。"""
    prefix = settings.embedding_model
    missing = [d for d in DIRECTION_AUDIT_PROFILES if f"{prefix}:{d}" not in _profile_embeddings]
    if missing:
        embeddings = await embed_texts([_profile_reference_text(d) for d in missing])
        for direction, emb in zip(missing, embeddings, strict=False):
            _profile_embeddings[f"{prefix}:{direction}"] = emb
    return {d: _profile_embeddings[f"{prefix}:{d}"] for d in DIRECTION_AUDIT_PROFILES}


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


_LLM_JUDGE_PROMPT = """判断一篇论文是否属于指定研究方向，只输出 JSON。

研究方向：{direction_label}
方向说明：{direction_description}

论文标题：{title}
论文摘要：{abstract}

输出格式（不要输出其他内容）：
{{"fit": true 或 false, "reason": "一句话理由"}}"""


async def _llm_judge(title: str, abstract: str, direction: str) -> tuple[bool, str] | None:
    """边界 case 交 LLM 判定；失败返回 None（调用方降级 pending）。"""
    if not settings.llm_api_key:
        return None
    profile = DIRECTION_AUDIT_PROFILES.get(direction, {})
    prompt = _LLM_JUDGE_PROMPT.format(
        direction_label=DIRECTION_LABELS.get(direction, direction),
        direction_description=profile.get("description", ""),
        title=title or "（无标题）",
        abstract=abstract[:1200],
    )
    try:
        client = get_async_client()
        response = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": 0.0,
                "max_tokens": 150,
            },
            timeout=30.0,
        )
        response.raise_for_status()
        content = response.json().get("choices", [{}])[0].get("message", {}).get("content", "")
        match = re.search(r"\{.*\}", content, re.DOTALL)
        if not match:
            return None
        data = json.loads(match.group(0))
        return bool(data.get("fit")), str(data.get("reason", "")).strip()
    except Exception as exc:
        logger.warning("方向审核 LLM 判定失败: %s", exc)
        return None


async def _classify(document: Document) -> tuple[str, str]:
    """计算审核结论：(review_status, review_reason)。"""
    if not settings.audit_enabled:
        return "auto_approved", "方向审核未启用"

    direction = document.research_direction
    if direction not in DIRECTION_AUDIT_PROFILES:
        return "pending", f"未知研究方向 {direction}，待本人确认"

    parsed = parse_document(Path(document.file_path), document.file_type)
    title = document.title or parsed.metadata.get("title") or ""
    abstract = _extract_abstract(parsed)
    if not abstract:
        return "pending", "未能提取摘要，无法自动判别方向，请确认后手动共享"

    query_text = f"{title}\n{abstract}" if title else abstract
    profiles = await _get_profile_embeddings()
    (query_emb,) = await embed_texts([query_text])
    sims = {d: _cosine(query_emb, emb) for d, emb in profiles.items()}
    target_sim = sims[direction]
    best_direction = max(sims, key=lambda d: sims[d])
    target_label = DIRECTION_LABELS.get(direction, direction)

    if target_sim >= settings.audit_sim_high:
        return "auto_approved", f"标题摘要与「{target_label}」匹配（相似度 {target_sim:.2f}）"

    if target_sim < settings.audit_sim_low:
        if best_direction != direction and sims[best_direction] > target_sim:
            best_label = DIRECTION_LABELS.get(best_direction, best_direction)
            return (
                "rejected",
                f"与「{target_label}」匹配度较低（{target_sim:.2f}），"
                f"更接近「{best_label}」（{sims[best_direction]:.2f}），"
                f"可删除后重传到该方向，或确认仍要共享",
            )
        return (
            "rejected",
            f"与所有研究方向的匹配度都较低（最高 {sims[best_direction]:.2f}），"
            f"如确认属于本方向请手动共享",
        )

    # 边界地带：LLM 判定
    verdict = await _llm_judge(title, abstract, direction)
    if verdict is None:
        return "pending", f"相似度 {target_sim:.2f} 处于边界且 LLM 判定不可用，待本人确认"
    fit, reason = verdict
    if fit:
        return "auto_approved", f"LLM 判定匹配「{target_label}」：{reason}"
    return "rejected", f"LLM 判定不属于「{target_label}」：{reason}（如误判请手动共享）"


async def audit_document_direction(db: AsyncSession, document: Document) -> Document:
    """审核共享文档的方向匹配度，写入 review_* 字段。

    只处理 visibility='shared' 的文档；任何异常降级为 pending，不向外抛出，
    保证不阻断文档处理流水线。
    """
    if document.visibility != "shared":
        return document

    try:
        status, reason = await _classify(document)
    except Exception:
        logger.exception("方向审核异常 document_id=%s", document.id)
        status, reason = "pending", "方向审核服务异常，待本人确认"

    document.review_status = status
    document.review_reason = reason
    document.reviewed_at = datetime.now(UTC)
    await db.flush()
    logger.info(
        "方向审核完成 document_id=%s direction=%s status=%s",
        document.id,
        document.research_direction,
        status,
    )
    return document
