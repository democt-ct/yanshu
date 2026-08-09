"""A bounded, read-only literature research agent.

The model is only used for the final evidence-grounded draft.  Tool selection,
permissions, maximum steps and execution order stay in application code.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document_chunk import DocumentChunk
from app.models.research_run import ResearchRun
from app.models.wiki_page import WikiPage
from app.services.rag_service import build_citations_list, retrieve_context, stream_answer
from app.services.search_service import search_academic

logger = logging.getLogger(__name__)

STATUS_PLANNED = "planned"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"

ERROR_NO_EVIDENCE = "未检索到与当前主题匹配的本地或公开资料，请调整主题后重试。"


def assess_evidence(
    local_items: list[Any], web_papers: list[dict[str, Any]]
) -> dict[str, Any]:
    """Assess evidence coverage using deterministic, explainable rules."""
    document_ids = {
        str(item.document_id)
        for item in local_items
        if isinstance(item, DocumentChunk)
    }
    wiki_count = sum(1 for item in local_items if isinstance(item, WikiPage))
    public_abstracts = [
        paper for paper in web_papers if str(paper.get("abstract") or "").strip()
    ]
    metadata_only_count = len(web_papers) - len(public_abstracts)

    source_types: set[str] = set()
    if document_ids:
        source_types.add("private_full_text")
    if wiki_count:
        source_types.add("lab_wiki")
    if public_abstracts:
        source_types.add("public_abstract")
    usable_sources = len(document_ids) + wiki_count + len(public_abstracts)
    if len(document_ids) >= 3 and usable_sources >= 5 and len(source_types) >= 2:
        level = "high"
    elif usable_sources >= 3 and (document_ids or len(public_abstracts) >= 2):
        level = "medium"
    else:
        level = "low"

    missing: list[str] = []
    if len(document_ids) < 2:
        missing.append("本地全文覆盖不足（少于 2 篇）")
    if len(public_abstracts) < 2:
        missing.append("可用于论证的公开论文摘要不足（少于 2 篇）")
    if len(source_types) < 2:
        missing.append("证据来源类型较单一")
    if metadata_only_count:
        missing.append(f"{metadata_only_count} 篇联网论文只有元数据，未用于结论生成")

    return {
        "level": level,
        "sufficient": level in {"medium", "high"},
        "private_full_text_documents": len(document_ids),
        "lab_wiki_pages": wiki_count,
        "public_abstracts": len(public_abstracts),
        "public_metadata_only": metadata_only_count,
        "usable_sources": usable_sources,
        "source_diversity": len(source_types),
        "missing": missing,
    }


def _evidence_notice(assessment: dict[str, Any]) -> str:
    labels = {"high": "高", "medium": "中", "low": "低"}
    level = labels.get(str(assessment.get("level")), "未知")
    missing = assessment.get("missing") or []
    details = "；".join(str(item) for item in missing) if missing else "未发现明显资料缺口"
    return (
        f"> **证据说明：** 当前证据充足度为{level}。"
        f"全文 {assessment.get('private_full_text_documents', 0)} 篇，"
        f"Wiki {assessment.get('lab_wiki_pages', 0)} 页，"
        f"公开摘要 {assessment.get('public_abstracts', 0)} 篇。{details}。"
    )


def _no_evidence_error(steps: list[dict[str, Any]]) -> str:
    """Return a user-safe diagnostic without exposing provider responses or secrets."""
    failed_tools = {step["tool"] for step in steps if step.get("status") == "failed"}
    if "local_retrieve" in failed_tools and "academic_search" in failed_tools:
        return "本地语义检索和公开学术搜索均不可用，请检查网络与模型配置后重试。"
    if "local_retrieve" in failed_tools:
        return "本地语义检索不可用，请检查 Embedding 服务的网络与模型配置后重试。"
    if "academic_search" in failed_tools:
        return "公开学术搜索不可用，请检查网络后重试。"
    return ERROR_NO_EVIDENCE


def build_research_plan(*, include_web: bool, max_steps: int) -> list[dict[str, str]]:
    """Return an allow-listed plan; clients and LLMs cannot inject arbitrary tools."""
    plan = [
        {"id": "local_retrieve", "tool": "local_retrieve", "purpose": "检索本人可访问的本地文献和 Wiki"},
    ]
    if include_web and max_steps >= 3:
        plan.append(
            {"id": "academic_search", "tool": "academic_search", "purpose": "检索公开学术元数据来源"}
        )
    plan.append({"id": "write_report", "tool": "write_report", "purpose": "仅依据已检索证据生成综述"})
    return plan


async def _collect_answer(
    topic: str,
    local_items: list[Any],
    web_papers: list[dict[str, Any]],
    research_direction: str | None,
) -> str:
    """Consume the existing RAG writer without exposing it as an executable tool."""
    chunks: list[str] = []
    async for chunk in stream_answer(
        topic,
        local_items,
        web_papers,
        use_knowledge_base=True,
        mode="survey",
        research_direction=research_direction,
        intent_category="literature",
    ):
        chunks.append(chunk)
    return "".join(chunks).strip()


async def run_research_agent(
    db: AsyncSession,
    *,
    topic: str,
    user_id: UUID,
    research_direction: str | None,
    include_web: bool,
    max_steps: int,
) -> ResearchRun:
    """Execute the fixed read-only workflow and persist an auditable trace."""
    plan = build_research_plan(include_web=include_web, max_steps=max_steps)
    run = ResearchRun(
        user_id=user_id,
        topic=topic,
        research_direction=research_direction,
        include_web=include_web,
        max_steps=max_steps,
        status=STATUS_PLANNED,
        plan=plan,
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)

    started = time.perf_counter()
    steps: list[dict[str, Any]] = []
    try:
        run.status = STATUS_RUNNING
        await db.commit()

        async def local_retrieve() -> tuple[list[Any], list[dict[str, Any]]]:
            return await retrieve_context(
                db, topic, user_id, research_direction=research_direction, include_web=False
            )

        local_task: Awaitable[tuple[list[Any], list[dict[str, Any]]]] = local_retrieve()
        academic_task: Awaitable[dict[str, Any]] | None = None
        if any(step["tool"] == "academic_search" for step in plan):
            academic_task = search_academic(topic, limit=6, direction=research_direction)

        if academic_task is not None:
            local_result, academic_result = await asyncio.gather(
                local_task, academic_task, return_exceptions=True
            )
        else:
            local_result = await local_task
            academic_result = None

        local_items: list[Any] = []
        if isinstance(local_result, Exception):
            logger.warning("Research agent local retrieval failed: %s", type(local_result).__name__)
            steps.append({"tool": "local_retrieve", "status": "failed", "result_count": 0})
        else:
            local_items, _ = local_result
            steps.append(
                {"tool": "local_retrieve", "status": "completed", "result_count": len(local_items)}
            )

        web_papers: list[dict[str, Any]] = []
        if academic_task is not None:
            if isinstance(academic_result, Exception):
                logger.warning("Research agent academic search failed: %s", type(academic_result).__name__)
                steps.append({"tool": "academic_search", "status": "failed", "result_count": 0})
            else:
                web_papers = academic_result.get("papers", [])
                steps.append(
                    {
                        "tool": "academic_search",
                        "status": "completed",
                        "result_count": len(web_papers),
                        "source_statuses": academic_result.get("source_statuses", []),
                    }
                )

        assessment = assess_evidence(local_items, web_papers)
        run.evidence_assessment = assessment
        evidence_web_papers = [
            paper for paper in web_papers if str(paper.get("abstract") or "").strip()
        ]

        if not local_items and not evidence_web_papers:
            run.status = STATUS_FAILED
            run.steps = steps
            run.error = (
                _no_evidence_error(steps)
                if any(step.get("status") == "failed" for step in steps)
                else "检索结果只有标题或元数据，缺少可用于生成结论的正文与摘要。"
            )
            run.total_ms = int((time.perf_counter() - started) * 1000)
            await db.commit()
            await db.refresh(run)
            return run

        citations = build_citations_list(local_items, web_papers)
        report = ""
        if any(step["tool"] == "write_report" for step in plan):
            try:
                report = await _collect_answer(
                    topic, local_items, evidence_web_papers, research_direction
                )
                if not report.strip():
                    raise ValueError("LLM returned an empty research report")
                report = f"{_evidence_notice(assessment)}\n\n{report}"
                steps.append(
                    {"tool": "write_report", "status": "completed", "evidence_count": len(citations)}
                )
            except Exception:
                logger.exception("Research agent report generation failed; returning evidence list")
                report = (
                    f"{_evidence_notice(assessment)}\n\n"
                    "模型生成暂不可用，以下是本次检索到的资料，请基于原文进一步阅读。"
                )
                steps.append(
                    {"tool": "write_report", "status": "degraded", "evidence_count": len(citations)}
                )

        run.status = STATUS_COMPLETED
        run.steps = steps
        run.citations = citations
        run.report = report
        run.total_ms = int((time.perf_counter() - started) * 1000)
        await db.commit()
        await db.refresh(run)
        return run
    except Exception:
        logger.exception("Literature research agent failed run_id=%s", run.id)
        await db.rollback()
        try:
            run.status = STATUS_FAILED
            run.steps = steps
            run.error = "研究任务执行失败，请稍后重试"
            run.total_ms = int((time.perf_counter() - started) * 1000)
            await db.commit()
            await db.refresh(run)
        except Exception:
            logger.exception("Failed to persist research agent failure run_id=%s", run.id)
        return run
