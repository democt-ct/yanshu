"""深度研究流（拆分批 2）：从 routers/chat.py 迁出的 deep 管线编排。

规划 → 检索 → 筛选 → 压缩 → 流式撰写，四阶段进度经 _sse_research_event
下发；落库与观测骨架与 QA/agent 流共用 chat_helpers 的组件。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID

from app.database import AsyncSessionLocal
from app.models.user import User
from app.services.chat_helpers import (
    _complete_despite_cancellation,
    _finalize_qa_run,
    _new_qa_run_info,
    _sse_research_event,
)
from app.services.conversation_service import (
    add_message,
    get_conversation,
    set_conversation_mode,
)
from app.services.deep_research_service import (
    build_fallback_report,
    compress_evidence,
    plan_research,
    retrieve_evidence,
    screen_papers,
    stream_report,
    time_range_to_year_from,
)
from app.services.pipeline_observability import PipelineRecorder
from app.services.qa_run_service import STATUS_COMPLETED, STATUS_FAILED
from app.services.stage_timer import record
from app.services.stop_signal_service import StopSignal

logger = logging.getLogger(__name__)


def _deep_research_meta(
    plan: dict[str, Any],
    phases: list[dict[str, Any]],
    stats: dict[str, Any],
    source_stats: list[dict[str, Any]],
    started: float,
) -> dict[str, Any]:
    return {
        "mode": "deep_research",
        "plan": plan,
        "phases": phases,
        "stats": stats,
        "sources": source_stats,
        "total_ms": int((time.perf_counter() - started) * 1000),
    }


async def _persist_deep_research_message(
    *,
    conversation_id: UUID,
    report: str,
    citations: list[dict[str, Any]],
    request_id: str,
    meta: dict[str, Any],
) -> Any:
    async with AsyncSessionLocal() as db:
        return await add_message(
            db,
            conversation_id,
            "assistant",
            report,
            citations=citations,
            request_id=request_id,
            meta=meta,
        )


_DEEP_PHASE_STAGES = {"planning": "plan", "retrieving": "retrieve", "writing": "write"}


def _sync_deep_phases_to_recorder(
    recorder: PipelineRecorder | None, phases: list[dict[str, Any]]
) -> None:
    """把深度研究已测得的 phases 转成时间线步骤（只转真实测量值，不造假）。"""
    if recorder is None:
        return
    recorder.steps.clear()
    for phase in phases:
        name = _DEEP_PHASE_STAGES.get(str(phase.get("phase")), str(phase.get("phase") or "unknown"))
        meta: dict[str, Any] = {}
        if phase.get("fallback") is not None:
            meta["fallback"] = bool(phase.get("fallback"))
        if phase.get("sources"):
            meta["sources"] = len(phase["sources"])
        record(
            recorder.steps,
            name,
            float(phase.get("elapsed_ms") or 0),
            status=str(phase.get("status") or "ok"),
            **meta,
        )


async def _deep_research_event_stream(
    *,
    conversation_id: UUID,
    query: str,
    current_user: User,
    effective_request_id: str,
    skip_user_message: bool,
    stop_signal: StopSignal,
    recorder: PipelineRecorder | None = None,
    # 四个参数均来自旧版深度参数面板（URL 显式传参优先于问句解析，UI 已下线）；
    # None = 未传，用问句解析结果
    paper_limit: int | None = None,
    deep_range: str | None = None,
    deep_top_venues: bool | None = None,
    deep_screen_mode: str | None = None,
) -> AsyncGenerator[str, None]:
    """深度研究 SSE 编排：规划 → 并行检索 → 压缩 → 流式撰写 → 落库。

    筛选参数（篇数/时间/类型/顶刊）由规划阶段从问句解析（PLAN 模块 B）；
    paper_intent=false 的非文献调研跳过学术源与筛选，只走本地库 + 通用网页。
    """
    run_info = await _new_qa_run_info(
        effective_request_id, conversation_id, query, True, current_user
    )
    run_info["intent_category"] = "literature"
    run_info["answer_mode"] = "deep_research"
    # 观测：phases 里的规划/检索/撰写耗时是真实测量值，结束时转成步骤
    if recorder is not None:
        recorder.attach_run_info(run_info)

    started = time.perf_counter()
    phases: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    source_stats: list[dict[str, Any]] = []
    plan: dict[str, Any] = {"queries": [query], "fallback": True, "elapsed_ms": 0}
    stats: dict[str, Any] = {}
    report = ""
    status = STATUS_COMPLETED
    error: str | None = None

    yield "data: [START]\n\n"
    try:
        async with AsyncSessionLocal() as db:
            conversation = await get_conversation(db, conversation_id, current_user.id)
            if conversation is None:
                run_info["error_stage"] = "conversation"
                yield "data: [ERROR] 会话不存在\n\n"
                yield "data: [DONE]\n\n"
                return
            if not skip_user_message:
                await add_message(db, conversation_id, "user", query)

            # 1) 规划：一次 LLM 同时产出检索查询与筛选参数（失败回退原句 + 默认参数）
            yield _sse_research_event({"phase": "planning", "detail": "正在规划检索方向…"})
            plan = await plan_research(query)
            phases.append(
                {
                    "phase": "planning",
                    "elapsed_ms": plan["elapsed_ms"],
                    "queries": plan["queries"],
                    "fallback": plan["fallback"],
                }
            )
            # 参数合成：URL 显式传参（旧客户端兼容）优先，其次问句解析，兜底默认
            plan_params = plan.get("params") or {}
            paper_intent = bool(plan_params.get("paper_intent", True))
            limit = paper_limit if paper_limit is not None else int(plan_params.get("limit") or 5)
            time_range = deep_range or str(plan_params.get("time_range") or "2y")
            screen_mode = deep_screen_mode or str(plan_params.get("screen_mode") or "survey")
            top_venues_only = (
                deep_top_venues
                if deep_top_venues is not None
                else bool(plan_params.get("top_venues_only", True))
            )
            plan["resolved_params"] = {
                "paper_intent": paper_intent,
                "limit": limit,
                "time_range": time_range,
                "screen_mode": screen_mode,
                "top_venues_only": top_venues_only,
            }
            # 执行过程一句话回显本次参数（PLAN 模块 B 验收项）
            if paper_intent:
                range_label = {"2y": "近 2 年", "5y": "近 5 年", "all": "全部年份"}.get(
                    time_range, time_range
                )
                mode_label = "数据集调研" if screen_mode == "dataset" else "主题综述"
                echo = f"本次按 {limit} 篇 / {range_label} / {mode_label} 筛选"
                if top_venues_only:
                    echo += " / 仅顶刊顶会"
            else:
                echo = "本次为网页调研，未走文献管线"
            yield _sse_research_event(
                {"phase": "planned", "detail": echo, "params": plan["resolved_params"]}
            )

            # 2) 并行检索：本地知识库 + （文献诉求时）多路学术搜索 + 通用网页
            retrieval_detail = (
                f"正在并行检索：本地知识库 + {len(plan['queries'])} 路学术搜索…"
                if paper_intent
                else "正在并行检索：本地知识库 + 通用网页…"
            )
            yield _sse_research_event(
                {
                    "phase": "retrieving",
                    "detail": retrieval_detail,
                    "queries": plan["queries"],
                }
            )
            evidence = await retrieve_evidence(
                db,
                topic=query,
                user_id=current_user.id,
                queries=plan["queries"],
                research_direction=current_user.research_direction,
                time_range=time_range,
                include_papers=paper_intent,
            )
            source_stats = evidence["source_stats"]
            phases.append(
                {
                    "phase": "retrieving",
                    "elapsed_ms": evidence["elapsed_ms"],
                    "sources": source_stats,
                }
            )

            # 2.5) 文献精选（PLAN 阶段 5.2）：硬过滤 + 批量判摘要，一次调用判全部候选。
            # 筛选是增强而非硬门槛：未选出任何一篇时回退用未筛选候选，避免空报告。
            # 非文献调研（paper_intent=false）整段跳过。
            screening: dict[str, Any] | None = None
            screened_papers: list[dict[str, Any]] = []
            if paper_intent:
                yield _sse_research_event(
                    {"phase": "screening", "detail": "正在精选文献（年份/期刊硬过滤 + 批量语义匹配）…"}
                )
                screening = await screen_papers(
                    query,
                    evidence.get("web_papers") or [],
                    limit=limit,
                    year_from=time_range_to_year_from(time_range),
                    top_venues_only=top_venues_only,
                    mode=screen_mode,
                    research_direction=current_user.research_direction,
                )
                screened_papers = [item["paper"] for item in screening["selected"]]
                for item in screening["selected"]:
                    item["paper"]["match_reason"] = item["reason"]
                    if item.get("datasets"):
                        item["paper"]["datasets"] = item["datasets"]
                phases.append(
                    {
                        "phase": "screening",
                        "elapsed_ms": screening["elapsed_ms"],
                        "stats": screening["stats"],
                        "fallback": screening["fallback"],
                    }
                )
                yield _sse_research_event(
                    {
                        "phase": "screened",
                        "detail": (
                            f"文献精选完成：候选 {screening['stats'].get('input', 0)} → "
                            f"硬过滤后 {screening['stats'].get('candidates', 0)} → "
                            f"精选 {screening['stats'].get('matched', 0)} 篇"
                            + ("（LLM 暂不可用，按年份回退）" if screening["fallback"] else "")
                        ),
                        "stats": screening["stats"],
                        "fallback": screening["fallback"],
                    }
                )
            else:
                phases.append({"phase": "screening", "elapsed_ms": 0, "status": "skipped"})

            # 3) 证据压缩（去重、限量、编号与引用对齐）：优先使用精选文献
            compressed = compress_evidence(
                evidence["local_items"],
                screened_papers or evidence.get("web_papers") or [],
                evidence.get("general_results") or [],
            )
            citations = compressed["citations"]
            stats = compressed["stats"]
            run_info.update(
                chunks_count=stats["local_documents"],
                wiki_count=stats["wiki_pages"],
                web_papers_count=stats["public_abstracts"],
                no_context=not citations,
            )
            # 观测详情页"本次回答使用的资料"清单（quick QA 同口径；F3 反馈修复）
            run_info["context_titles"] = [
                str(c.get("title")) for c in citations[:10] if c.get("title")
            ]
            yield _sse_research_event(
                {
                    "phase": "retrieved",
                    "detail": (
                        f"已获得证据：本地 {stats['local_documents']} 篇 · "
                        f"Wiki {stats['wiki_pages']} 页 · "
                        f"公开论文 {stats['public_abstracts']} 篇"
                        f"（题录 {stats['public_metadata_only']} 篇、"
                        f"网页 {stats['web_pages']} 条）"
                    ),
                    "stats": stats,
                    # 源级状态：每个检索通道成功/失败/结果数（展开可见）
                    "sources": source_stats,
                }
            )
            # 会话标记为研究型（历史列表图标区分）
            await set_conversation_mode(db, conversation_id, "deep_research")

        if not citations:
            report = "未检索到与当前主题匹配的本地或公开资料，请调整主题后重试。"
            status = STATUS_FAILED
            error = report
            run_info["error_stage"] = "retrieval"
            yield f"data: [ERROR] {report}\n\n"
        else:
            # 4) 流式撰写（DB 会话已关闭，不占用连接）；数据集模式要求附数据集清单
            yield _sse_research_event({"phase": "writing", "detail": "正在撰写综述…"})
            writing_started = time.perf_counter()
            try:
                async for token in stream_report(
                    query,
                    compressed["context_text"],
                    # 数据集清单只对文献调研有意义；非文献路径按主题综述撰写
                    mode=screen_mode if paper_intent else "survey",
                    stop_signal=stop_signal,
                ):
                    report += token
                    yield f"data: {json.dumps(token, ensure_ascii=False)}\n\n"
                if not report.strip():
                    raise ValueError("empty report")
                phases.append(
                    {
                        "phase": "writing",
                        "elapsed_ms": int((time.perf_counter() - writing_started) * 1000),
                    }
                )
            except asyncio.CancelledError:
                # 客户端断开/停止：已生成内容尽力落库后再传播取消
                await _complete_despite_cancellation(
                    _persist_deep_research_message(
                        conversation_id=conversation_id,
                        report=report or "（生成已中断）",
                        citations=citations,
                        request_id=effective_request_id,
                        meta=_deep_research_meta(plan, phases, stats, source_stats, started),
                    )
                )
                raise
            except Exception:
                logger.exception("deep research report generation failed")
                if not report.strip():
                    fallback = build_fallback_report(
                        citations, reason="模型生成失败，未能完成综述。"
                    )
                    report = fallback
                    yield f"data: {json.dumps(fallback, ensure_ascii=False)}\n\n"
                else:
                    tail = "\n\n（生成中断，以上内容不完整）"
                    report += tail
                    yield f"data: {json.dumps(tail, ensure_ascii=False)}\n\n"
                phases.append(
                    {
                        "phase": "writing",
                        "elapsed_ms": int((time.perf_counter() - writing_started) * 1000),
                        "status": "degraded",
                    }
                )

        _sync_deep_phases_to_recorder(recorder, phases)
        meta = _deep_research_meta(plan, phases, stats, source_stats, started)
        message = await _persist_deep_research_message(
            conversation_id=conversation_id,
            report=report,
            citations=citations,
            request_id=effective_request_id,
            meta=meta,
        )
        yield f"data: [CITATIONS] {json.dumps(citations, ensure_ascii=False)}\n\n"
        yield (
            "data: [MSG_ID] "
            f"{json.dumps({'message_id': str(message.id)}, ensure_ascii=False)}\n\n"
        )
        run_payload = await _finalize_qa_run(run_info, status, error)
        yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
    except asyncio.CancelledError:
        # 断连/停止：把已测得的阶段同步进时间线再传播取消
        _sync_deep_phases_to_recorder(recorder, phases)
        raise
    except Exception:
        logger.exception("deep research stream failed")
        error_text = "研究任务执行失败，请稍后重试。"
        run_info["error_stage"] = "pipeline"
        _sync_deep_phases_to_recorder(recorder, phases)
        yield f"data: [ERROR] {error_text}\n\n"
        run_payload = await _finalize_qa_run(run_info, STATUS_FAILED, error_text)
        yield f"data: [RUN] {json.dumps(run_payload, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
