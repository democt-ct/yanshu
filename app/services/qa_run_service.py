"""问答运行记录服务：RAG 问答可观测链路的写入与查询。"""

import logging
import math
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import DIRECTION_LABELS
from app.database import AsyncSessionLocal
from app.models.document_chunk import DocumentChunk
from app.models.qa_run import QaRun
from app.models.wiki_page import WikiPage

logger = logging.getLogger(__name__)

# 运行状态
STATUS_COMPLETED = "completed"
STATUS_STOPPED = "stopped"
STATUS_FAILED = "failed"
STATUS_RETRIEVAL_FAILED = "retrieval_failed"
STATUS_CACHED = "cached"

ALL_STATUSES = [
    STATUS_COMPLETED,
    STATUS_STOPPED,
    STATUS_FAILED,
    STATUS_RETRIEVAL_FAILED,
    STATUS_CACHED,
]

STATUS_LABELS = {
    STATUS_COMPLETED: "已完成",
    STATUS_STOPPED: "已停止",
    STATUS_FAILED: "失败",
    STATUS_RETRIEVAL_FAILED: "检索失败",
    STATUS_CACHED: "缓存命中",
}


def serialize_qa_run(run: QaRun) -> dict[str, Any]:
    """将单条问答运行记录序列化为前端弹窗/API 使用的完整字典。"""
    return {
        "id": str(run.id),
        "request_id": run.request_id,
        "created_at": (
            run.created_at.strftime("%Y-%m-%d %H:%M:%S") if run.created_at else None
        ),
        "status": run.status,
        "status_label": STATUS_LABELS.get(run.status, run.status),
        "research_direction": run.research_direction,
        "direction_label": DIRECTION_LABELS.get(
            run.research_direction, run.research_direction or "未设置"
        ),
        "query": run.query,
        "intent_category": run.intent_category,
        "answer_mode": run.answer_mode,
        "include_web": run.include_web,
        "chunks_count": run.chunks_count,
        "wiki_count": run.wiki_count,
        "web_papers_count": run.web_papers_count,
        "general_web_count": run.general_web_count,
        "context_titles": run.context_titles or [],
        "cache_hit": run.cache_hit,
        "no_context": run.no_context,
        "retrieval_degraded": run.retrieval_degraded,
        "retrieve_ms": run.retrieve_ms,
        "first_token_ms": run.first_token_ms,
        "total_ms": run.total_ms,
        "prompt_tokens": run.prompt_tokens,
        "completion_tokens": run.completion_tokens,
        "validation_passed": run.validation_passed,
        "validation_issues": run.validation_issues or [],
        "error": run.error,
        "error_stage": run.error_stage,
        "feedback": run.feedback,
        "feedback_reason": run.feedback_reason,
        "feedback_note": run.feedback_note,
        "feedback_at": (
            run.feedback_at.strftime("%Y-%m-%d %H:%M:%S") if run.feedback_at else None
        ),
    }


def count_local_items(local_items: list[Any]) -> tuple[int, int]:
    """统计本地检索结果中文献分块与 Wiki 页数量。"""
    chunks = sum(1 for it in local_items or [] if isinstance(it, DocumentChunk))
    wikis = sum(1 for it in local_items or [] if isinstance(it, WikiPage))
    return chunks, wikis


def build_context_titles(
    local_items: list[Any],
    web_papers: list[dict[str, Any]],
    general_web_results: list[dict[str, Any]] | None = None,
    limit: int = 10,
) -> list[str]:
    """汇总本次回答实际使用的上下文条目标题（去重、截断到前 limit 条）。"""
    titles: list[str] = []
    for item in local_items or []:
        if isinstance(item, DocumentChunk):
            meta = item.chunk_metadata or {}
            titles.append(f"文献《{meta.get('doc_title', '未知文献')}》")
        elif isinstance(item, WikiPage):
            titles.append(f"知识库《{item.title}》")
    for paper in web_papers or []:
        titles.append(f"论文《{paper.get('title', '')}》")
    for result in general_web_results or []:
        titles.append(f"网页《{result.get('title', '')}》")

    seen: set[str] = set()
    deduped: list[str] = []
    for title in titles:
        if title not in seen:
            seen.add(title)
            deduped.append(title)
    return deduped[:limit]


# QaRun 的真实列名集合：入库前过滤掉纯观测用的键（generate_ms / validate_ms /
# persist_ms 等只服务于时间线，不是表字段）。此前这些键直接漏进 `QaRun(**fields)`
# 导致每次写入都抛 TypeError、观测记录全丢。
_QA_RUN_COLUMNS: frozenset[str] = frozenset(c.name for c in QaRun.__table__.columns)


def filter_qa_run_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """只保留 QaRun 真实存在的列，避免观测埋点新增键炸掉整条记录。"""
    return {key: value for key, value in fields.items() if key in _QA_RUN_COLUMNS}


async def record_qa_run(fields: dict[str, Any]) -> None:
    """写入一条问答运行记录（独立 session）；失败只记日志，不影响回答。"""
    payload = filter_qa_run_fields(fields)
    dropped = set(fields) - set(payload)
    if dropped:
        # 只记键名不记值：这些是观测键，出现即说明调用方多传了字段
        logger.debug("问答记录忽略非表字段: %s", sorted(dropped))
    try:
        async with AsyncSessionLocal() as session:
            session.add(QaRun(**payload))
            await session.commit()
    except Exception:
        logger.exception("写入问答运行记录失败 request_id=%s", fields.get("request_id"))


async def list_qa_runs(
    db: AsyncSession,
    *,
    user_id: UUID | None = None,
    direction: str | None = None,
    status: str | None = None,
    validation_failed: bool = False,
    page: int = 1,
    per_page: int = 20,
) -> tuple[list[QaRun], int]:
    """分页查询问答运行记录，按创建时间倒序。

    user_id 传入时只返回该用户的记录（列表页隐私口径与详情 JSON 一致）；
    不传返回全部——仅限内部聚合/脚本，页面路由必须传。
    """
    stmt = select(QaRun)
    count_stmt = select(func.count()).select_from(QaRun)
    filters = []
    if user_id is not None:
        filters.append(QaRun.user_id == user_id)
    if direction:
        filters.append(QaRun.research_direction == direction)
    if status:
        filters.append(QaRun.status == status)
    if validation_failed:
        filters.append(QaRun.validation_passed.is_(False))
    for condition in filters:
        stmt = stmt.where(condition)
        count_stmt = count_stmt.where(condition)

    total = await db.scalar(count_stmt) or 0
    result = await db.execute(
        stmt.order_by(QaRun.created_at.desc()).offset((page - 1) * per_page).limit(per_page)
    )
    return list(result.scalars().all()), total


async def get_qa_run(db: AsyncSession, run_id: UUID) -> QaRun | None:
    """按 ID 查询单条运行记录。"""
    result = await db.execute(select(QaRun).where(QaRun.id == run_id))
    return result.scalar_one_or_none()


async def get_qa_run_by_request_id(db: AsyncSession, request_id: str) -> QaRun | None:
    """按问答请求 ID 查询最新一条运行记录（历史消息"查看观测"入口）。"""
    result = await db.execute(
        select(QaRun)
        .where(QaRun.request_id == request_id)
        .order_by(QaRun.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


FEEDBACK_VALUES = ("helpful", "unhelpful")
FEEDBACK_REASONS = (
    "citation_wrong",   # 引用/来源错误
    "not_relevant",     # 没找到想要的内容
    "too_shallow",      # 回答太浅
    "wrong_direction",  # 理解错方向
    "other",
)


async def record_feedback(
    db: AsyncSession,
    run_id: UUID,
    user_id: UUID,
    *,
    feedback: str,
    reason: str | None = None,
    note: str | None = None,
) -> QaRun | None:
    """记录用户对一次问答的反馈；仅本人可反馈，幂等覆盖。

    feedback 合法值 helpful/unhelpful；reason 为可选受限枚举；
    未通过归属校验或 run 不存在返回 None（由路由转 404）。
    """
    if feedback not in FEEDBACK_VALUES:
        return None
    result = await db.execute(select(QaRun).where(QaRun.id == run_id))
    run = result.scalar_one_or_none()
    if run is None or run.user_id != user_id:
        return None
    run.feedback = feedback
    run.feedback_reason = reason if reason in FEEDBACK_REASONS else None
    run.feedback_note = (note or "").strip()[:2000] or None
    run.feedback_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(run)
    return run


def _percentile(sorted_values: list[int], ratio: float) -> int | None:
    """计算分位数（最近秩法），空列表返回 None。"""
    if not sorted_values:
        return None
    index = max(0, math.ceil(ratio * len(sorted_values)) - 1)
    return sorted_values[index]


async def compute_qa_metrics(db: AsyncSession, days: int = 7) -> dict[str, Any]:
    """聚合近 N 天的问答运行指标。"""
    since = datetime.now(UTC) - timedelta(days=days)
    result = await db.execute(
        select(QaRun).where(QaRun.created_at >= since).order_by(QaRun.created_at.desc())
    )
    runs = list(result.scalars().all())

    total = len(runs)
    cached = sum(1 for r in runs if r.cache_hit)
    no_context = sum(1 for r in runs if r.no_context)
    degraded = sum(1 for r in runs if r.retrieval_degraded)
    validated = [r for r in runs if r.validation_passed is not None]
    validation_failed = sum(1 for r in runs if r.validation_passed is False)
    stopped = sum(1 for r in runs if r.status == STATUS_STOPPED)
    feedback_count = sum(1 for r in runs if r.feedback)
    feedback_helpful = sum(1 for r in runs if r.feedback == "helpful")

    # 出错环节分布：按 error_stage 聚合失败请求，定位高频故障环节
    error_stage_dist: dict[str, int] = {}
    for r in runs:
        if r.error_stage:
            error_stage_dist[r.error_stage] = error_stage_dist.get(r.error_stage, 0) + 1

    latencies = sorted(r.total_ms for r in runs if r.total_ms is not None)
    # 检索与生成分环节延迟：定位慢在检索还是首 token（生成）
    retrieve_latencies = sorted(r.retrieve_ms for r in runs if r.retrieve_ms is not None)
    first_token_latencies = sorted(
        r.first_token_ms for r in runs if r.first_token_ms is not None
    )
    # 上下文构成均值：观察检索命中量趋势（质量恶化时通常先掉命中数）
    retrieved_runs = [
        r for r in runs if r.chunks_count or r.wiki_count or r.web_papers_count
    ]

    def _avg(values: list[int]) -> float | None:
        return round(sum(values) / len(values), 1) if values else None

    status_dist: dict[str, int] = {}
    for r in runs:
        status_dist[r.status] = status_dist.get(r.status, 0) + 1

    direction_dist: dict[str, int] = {}
    for r in runs:
        key = r.research_direction or "未设置"
        direction_dist[key] = direction_dist.get(key, 0) + 1

    return {
        "days": days,
        "total": total,
        "cache_hit_rate": cached / total if total else 0.0,
        "no_context_rate": no_context / total if total else 0.0,
        "degraded_count": degraded,
        "degraded_rate": degraded / total if total else 0.0,
        "validated_count": len(validated),
        "validation_failure_rate": (
            validation_failed / len(validated) if validated else 0.0
        ),
        "stop_rate": stopped / total if total else 0.0,
        "error_stage_dist": error_stage_dist,
        "feedback_count": feedback_count,
        "feedback_helpful_rate": (
            feedback_helpful / feedback_count if feedback_count else 0.0
        ),
        "p50_ms": _percentile(latencies, 0.50),
        "p95_ms": _percentile(latencies, 0.95),
        "retrieve_p50_ms": _percentile(retrieve_latencies, 0.50),
        "retrieve_p95_ms": _percentile(retrieve_latencies, 0.95),
        "first_token_p50_ms": _percentile(first_token_latencies, 0.50),
        "first_token_p95_ms": _percentile(first_token_latencies, 0.95),
        "avg_chunks": _avg([r.chunks_count for r in retrieved_runs]),
        "avg_wiki": _avg([r.wiki_count for r in retrieved_runs]),
        "avg_web_papers": _avg([r.web_papers_count for r in retrieved_runs]),
        "status_dist": status_dist,
        "direction_dist": direction_dist,
        "status_labels": STATUS_LABELS,
    }
