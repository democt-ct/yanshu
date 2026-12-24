"""聊天构造层（拆分批 1）：从 routers/chat.py 迁出的纯构造与落库件。

- 轨迹压缩与运行徽章（历史消息/页面装配用）
- agent 落库三件套（草稿 upsert / 正式落库 / 断线兜底）
- 引用构造（跨域门槛 + 提及过滤）与产物/轨迹负载

调用方：routers/chat.py（re-export 兼容旧测试 patch 点）；后续拆分出的
流编排模块直接 import 本模块，不再绕 chat 命名空间。
"""

from __future__ import annotations

import contextlib
import logging
import re as _re
import time
from pathlib import Path as _Path
from typing import Any
from uuid import UUID

from sqlalchemy import select

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.services.chat_helpers import _finalize_qa_run, build_agent_progress_summary
from app.services.conversation_service import add_message
from app.services.qa_run_service import STATUS_STOPPED

logger = logging.getLogger(__name__)


_QA_TRACE_STEP_LABELS = {
    "intent": "意图",
    "retrieval": "检索",
    "generation": "生成",
    "recommend": "推荐筛选",
}

# 工具名中文标签：必须与 static/js/chat.js 的 TL_TOOL_LABELS 保持一致
# （实时卡片用前端那份，历史回看用这份；两处不同会出现"生成时中文、刷新后英文"）。
_TOOL_DISPLAY_LABELS = {
    "search_knowledge": "检索本地文献",
    "search_web_papers": "学术搜索",
    "save_note": "记笔记",
    "list_documents": "文献清单",
    "read_document": "读文献",
    "run_code": "运行代码",
    "run_shell": "执行命令",
    "fetch_web_page": "读网页",
    "analyze_image": "看图",
    "export_citation": "导出引用",
    "read_artifact": "读产物",
    "save_to_library": "存文库",
    "ask_user": "询问你",
    "load_skill": "加载技能",
    "read_skill_file": "读技能文件",
}


def _compact_trace_steps(meta: dict | None) -> list[dict]:
    """从消息 meta.trace 提取步骤（历史消息"轨迹"块用）。

    两段来源：
    - 智能体：只取 tool:N 帧的最终状态（ok/failed），含工具名/参数摘要/耗时/
      结果条数；running 中间帧与 confirm 帧不重复计入。
    - 快速问答（2026-11-14 起）：意图/检索/生成/推荐筛选帧，标题用中文标签，
      摘要取 detail——刷新历史后与实时视图看到的轨迹保持一致。
    """
    trace = (meta or {}).get("trace") or []
    # 同一步骤可能有多个终态帧（工具执行完先发一帧，回喂循环再补出定型
    # render/结果条数）。历史取"最后一条终态帧"，否则会丢掉 1A 的定型数据。
    latest: dict[str, dict] = {}
    order: list[str] = []
    for frame in trace:
        if not isinstance(frame, dict):
            continue
        step_key = str(frame.get("step") or "")
        is_tool = step_key.startswith("tool:")
        is_qa_phase = step_key in _QA_TRACE_STEP_LABELS
        is_prose = step_key.startswith("prose:")
        if not (is_tool or is_qa_phase or is_prose):
            continue
        if frame.get("status") not in ("ok", "failed", "degraded"):
            continue
        if step_key not in latest:
            order.append(step_key)
        latest[step_key] = frame

    steps: list[dict] = []
    for step_key in order:
        frame = latest[step_key]
        info = frame.get("meta") or {}
        if step_key.startswith("tool:"):
            raw_tool = str(info.get("tool") or "")
            steps.append(
                {
                    # 中文标签与实时工具卡保持一致；原始工具名留在 tool_key 备查
                    "tool": _TOOL_DISPLAY_LABELS.get(raw_tool, raw_tool),
                    "tool_key": raw_tool,
                    "args_summary": str(info.get("args_summary") or "")[:120],
                    "ms": info.get("ms"),
                    "result_count": info.get("result_count"),
                    "ok": frame.get("status") != "failed",
                    # 结果摘要：历史轨迹每步点开可见，与执行中的工具卡一致
                    "preview": str(info.get("result_preview") or "")[:240],
                    # 命令/代码输出尾部：历史回看时终端区仍有内容
                    "output": str(info.get("output_tail") or "")[-800:],
                    # 展示定型（1A）：历史与实时共用同一份结构
                    "render": info.get("render") or None,
                }
            )
        elif step_key.startswith("prose:"):
            steps.append(
                {
                    "kind": "prose",
                    "prose": str(frame.get("detail") or "")[:500],
                    "tool": "过程",
                    "args_summary": "",
                    "ms": None,
                    "result_count": None,
                    "ok": True,
                }
            )
        else:
            label = _QA_TRACE_STEP_LABELS[step_key]
            detail = str(frame.get("detail") or "")
            # 去掉与标签重复的前缀（"意图：…"→"…"；"推荐筛选完成：…"→"完成：…"）
            if detail.startswith(label):
                detail = detail[len(label):].lstrip("：: ")
            steps.append(
                {
                    "tool": label,
                    "args_summary": detail[:120],
                    "ms": info.get("retrieve_ms"),
                    "result_count": None,
                    "ok": frame.get("status") != "failed",
                }
            )
    return steps


def _build_run_badge(run: Any) -> dict[str, Any]:
    """把最近一次 qa_run 转成输入框下方徽章的文案与明细（历史回看用）。"""
    prompt_tokens = int(getattr(run, "prompt_tokens", 0) or 0)
    completion_tokens = int(getattr(run, "completion_tokens", 0) or 0)
    context_tokens = int(getattr(run, "context_tokens", 0) or 0)
    rounds = getattr(run, "rounds", None)
    used = prompt_tokens + completion_tokens

    if context_tokens:
        note = f"上下文≈{context_tokens / 1000:.1f}k token · 本轮累计 {used / 1000:.1f}k"
    elif used:
        note = f"本轮输入 {prompt_tokens / 1000:.1f}k · 输出 {completion_tokens / 1000:.1f}k"
    else:
        note = "上下文用量未记录"

    details: list[str] = []
    if context_tokens:
        details.append(f"上下文估算：≈{context_tokens} token")
    if rounds:
        details.append(f"工具轮数：{rounds}")
    if used:
        details.append(f"本轮用量：输入 {prompt_tokens} / 输出 {completion_tokens}")
    hits = []
    if getattr(run, "chunks_count", 0):
        hits.append(f"分块 {run.chunks_count}")
    if getattr(run, "wiki_count", 0):
        hits.append(f"卡片 {run.wiki_count}")
    if getattr(run, "web_papers_count", 0):
        hits.append(f"论文 {run.web_papers_count}")
    if hits:
        details.append("命中：" + " · ".join(hits))
    if getattr(run, "total_ms", None):
        details.append(f"耗时：{run.total_ms / 1000:.1f}s")
    return {"note": note, "details": details}


# 自动升级信号的用户可读文案（模块 D：执行过程首行明示原因）


async def _upsert_draft_message(
    *,
    conversation_id: UUID,
    request_id: str,
    steps: list[dict[str, Any]],
) -> None:
    """增量落库（2026-11-20）：每完成一步就 upsert 一条"执行中"草稿消息。

    把已完成（ok/failed）的工具步骤转成统一 trace 帧格式写进 meta.trace，
    历史渲染与实时共用同一份数据结构。进程任何死法（reload/重启/kill）
    都至少保住已执行步骤的轨迹；正常收尾时由 _persist_agent_message 原地
    转正，不产生第二条消息。
    """
    from app.models.message import Message

    draft_trace: list[dict[str, Any]] = []
    done = 0
    for s in steps or []:
        status = str(s.get("status") or "")
        if status not in ("ok", "failed"):
            continue
        done += 1
        draft_trace.append(
            {
                "phase": "agent",
                "step": f"tool:{s.get('idx') or len(draft_trace) + 1}",
                "status": status,
                "meta": {
                    "tool": str(s.get("tool") or ""),
                    "args_summary": str(s.get("args_summary") or ""),
                    "ms": s.get("elapsed_ms"),
                    "result_count": s.get("result_count"),
                    "result_preview": str(s.get("result_preview") or "")[:240],
                    "render": s.get("render") or None,
                },
            }
        )
    if not draft_trace:
        return
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(
                select(Message)
                .where(
                    Message.request_id == request_id,
                    Message.conversation_id == conversation_id,
                    Message.role == "assistant",
                )
                .order_by(Message.created_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if row is None:
            db.add(
                Message(
                    conversation_id=conversation_id,
                    role="assistant",
                    content=f"（执行中…已完成 {done} 步，下方轨迹实时更新）",
                    request_id=request_id,
                    meta={"mode": "agent", "draft": True, "trace": draft_trace},
                )
            )
        elif (row.meta or {}).get("draft"):
            meta = dict(row.meta or {})
            meta["trace"] = draft_trace
            row.content = f"（执行中…已完成 {done} 步，下方轨迹实时更新）"
            row.meta = meta
        await db.commit()


async def _persist_agent_message(
    *,
    conversation_id: UUID,
    text: str,
    request_id: str,
    meta: dict[str, Any],
    citations: list[dict[str, Any]] | None = None,
) -> Any:
    """智能体最终答案落库（独立会话，与流式生成解耦）。

    增量落库（2026-11-20）：若本请求已存在"执行中"草稿消息，则原地转正
    （更新正文/meta、去掉 draft 标记），不再插入第二条——刷新前后同一条
    消息从"执行中"变为最终回答；进程被杀时草稿仍在，轨迹不丢。
    """
    from app.models.message import Message

    async with AsyncSessionLocal() as db:
        draft = (
            await db.execute(
                select(Message)
                .where(
                    Message.request_id == request_id,
                    Message.conversation_id == conversation_id,
                    Message.role == "assistant",
                )
                .order_by(Message.created_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if draft is None:
            return await add_message(
                db,
                conversation_id,
                "assistant",
                text,
                citations=citations,
                request_id=request_id,
                meta=meta,
            )
        # 草稿转正：合并旧 meta（保留 trace 等），写入最终内容
        old_meta = dict(draft.meta or {})
        old_meta.pop("draft", None)
        old_meta.update(meta or {})
        draft.content = text
        draft.citations = list(citations) if citations else []
        draft.meta = old_meta
        await db.commit()
        await db.refresh(draft)
        # 产物登记回填（与 add_message 同逻辑）
        from sqlalchemy import update as _update

        from app.models.artifact import Artifact

        await db.execute(
            _update(Artifact)
            .where(
                Artifact.request_id == request_id,
                Artifact.conversation_id == conversation_id,
                Artifact.message_id.is_(None),
            )
            .values(message_id=draft.id)
        )
        await db.commit()
        return draft


async def _persist_aborted_agent_turn(
    *,
    conversation_id: UUID,
    request_id: str,
    text: str,
    steps: list[dict[str, Any]],
    citations: list[dict[str, Any]] | None = None,
    trace: list[dict[str, Any]],
    started: float,
    run_info: dict[str, Any],
    recorder: Any | None = None,
    tool_results: list[dict[str, Any]] | None = None,
) -> None:
    """断线取消后的兜底落库：保住已流出的正文、工具步骤与引用，观测标成停止。

    客户端断开时生成器被取消，正常收尾（落库/观测）不会执行；不补这一步，
    用户刷新回来整轮答案消失，qa_runs 还会被记成"已完成"。
    断点续跑（2026-11-19）：已获得的工具成果同时整理成进度摘要存 meta，
    下一轮装配注入——重发消息从存档继续，不再从头检索。
    """
    body = (text or "").strip()
    if not body and not steps:
        return  # 什么都没产出，不留空消息
    progress_summary = build_agent_progress_summary(tool_results)
    body = body or "（回答生成已中断，未产出正文。）"
    body += "\n\n（连接已断开，生成已停止。）"
    if progress_summary:
        body += "\n（中断前的进度已存档，重新发送任务可从存档继续，不必从头检索。）"
    await _persist_agent_message(
        conversation_id=conversation_id,
        text=body,
        request_id=request_id,
        meta={
            "mode": "agent",
            "trace": trace or [],
            "pipeline_steps": [
                {
                    "stage": str(s.get("tool") or "unknown"),
                    "status": str(s.get("status") or "ok"),
                    "ms": s.get("elapsed_ms"),
                    "meta": {
                        "round": s.get("round"),
                        "args": s.get("args_summary"),
                        "result_count": s.get("result_count"),
                        "preview": str(s.get("result_preview") or "")[:240],
                    },
                }
                for s in steps
            ],
            "stopped_reason": "disconnected",
            "total_ms": int((time.perf_counter() - started) * 1000),
            **({"progress_summary": progress_summary} if progress_summary else {}),
        },
        citations=citations or None,
    )
    if recorder is not None:
        with contextlib.suppress(Exception):
            recorder.mark_stopped()
    await _finalize_qa_run(run_info, STATUS_STOPPED)


_CITE_NORM_RE = _re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_CITE_WORD_RE = _re.compile(r"[0-9a-z\u4e00-\u9fff]{2,}")
_CITE_STOPWORDS = {
    "a", "an", "the", "of", "for", "and", "based", "on", "with", "in", "to", "via", "using",
}


def _title_mention_keys(title: str) -> list[str]:
    """题名的"被答案提及"判定键（归一化后做子串匹配）。

    三层键，命中任一即算提及：
    - 全串归一化（最严格，模型照抄题名时命中）；
    - 冒号短名："AM-DETR: adaptive…" → "amdetr"（论文题名最常见形态）；
    - 前五个内容词连写（无冒号题名的特征词组，如
      "lightweightdefectdetectiontransformerprinted"——通用词已被剔除，
      答案泛谈"缺陷检测"不会误命中）。
    """
    normalized_title = _CITE_NORM_RE.sub("", (title or "").lower())
    keys: list[str] = []
    if normalized_title:
        keys.append(normalized_title)
    head = _re.match(r"\s*([A-Za-z0-9][A-Za-z0-9\-]{1,24})\s*:", title or "")
    if head:
        key = _CITE_NORM_RE.sub("", head.group(1).lower())
        if key:
            keys.append(key)
    words = [
        word
        for word in _CITE_WORD_RE.findall((title or "").lower())
        if word not in _CITE_STOPWORDS
    ][:5]
    if len(words) >= 3:
        keys.append("".join(words))
    return keys


def _agent_citations_from_tool_results(
    tool_results: list[dict[str, Any]],
    answer_text: str = "",
) -> list[dict[str, Any]]:
    """把智能体工具结果映射为引用卡（回答下方引用区 + 右侧资料栏）。

    来源：search_web_papers 的 papers（联网论文）、search_knowledge 的 matches
    （本地 chunk / Wiki）、read_document（精读文献）。按首次出现编号并按
    url/document_id/标题去重；list_documents 是目录不是证据，save_note 与
    run_code 与引用无关，均不进引用。

    本地文献两道过滤（2026-11-21）：① 向量相似度低于
    RAG_CITATION_SIMILARITY_THRESHOLD 的 chunk 不进（跨域查询足迹）；
    ② answer_text 非空时，题名未被答案提及的本地文献不进（同域顺带捞上的
    " consulted ≠ cited"，呈现只保留答案真正依据的来源）。answer_text 为空
    （评测/旧调用方）不过滤提及，保持旧语义。联网与 Wiki 不做提及过滤。
    """
    citations: list[dict[str, Any]] = []
    seen: set[str] = set()
    answer_norm = _CITE_NORM_RE.sub("", (answer_text or "").lower())

    def _mentioned(title: str) -> bool:
        if not answer_norm:
            return True
        return any(key and key in answer_norm for key in _title_mention_keys(title))

    def _push(cite: dict[str, Any]) -> None:
        key = str(
            cite.get("url") or cite.get("document_id") or cite.get("title") or ""
        ).strip().lower()
        if not key or key in seen:
            return
        seen.add(key)
        cite["number"] = len(citations) + 1
        citations.append(cite)

    for item in tool_results:
        tool = str(item.get("tool") or "")
        payload = item.get("result")
        if not isinstance(payload, dict):
            continue
        if tool == "search_web_papers":
            for paper in payload.get("papers") or []:
                if not isinstance(paper, dict):
                    continue
                title = str(paper.get("title") or "").strip()
                if not title:
                    continue
                _push({"type": "web", "title": title, "url": paper.get("url")})
        elif tool == "search_knowledge":
            # 相关性门槛（2026-11-21）：向量检索永不返回空——问题与本地库无关时
            # 也会带出"最近的"低分 chunk，那只是查询足迹不是答案依据。按向量
            # 相似度逐条过滤（实测 bge-m3：跨域查询 ≤0.60、同域相关 ≥0.62，
            # 门槛取 0.62；换 embedding 模型需重校准）。关键词通道命中无 score，
            # 字面命中即足迹成立，不过滤；Wiki 命中是用户主动沉淀的分析卡，不过滤。
            threshold = get_settings().rag_citation_similarity_threshold
            for match in payload.get("matches") or []:
                if not isinstance(match, dict):
                    continue
                if match.get("type") == "chunk":
                    title = str(match.get("doc_title") or "").strip()
                    if not title:
                        continue
                    score = match.get("score")
                    if (
                        threshold > 0
                        and isinstance(score, (int, float))
                        and score < threshold
                    ):
                        continue
                    if not _mentioned(title):
                        continue
                    _push(
                        {
                            "type": "local",
                            "title": title,
                            "document_id": match.get("document_id") or None,
                        }
                    )
                elif match.get("type") == "wiki":
                    title = str(match.get("title") or match.get("slug") or "").strip()
                    if title:
                        _push({"type": "wiki", "title": title})
        elif tool == "read_document":
            if not payload.get("found"):
                continue
            title = str(payload.get("title") or "").strip()
            if title and _mentioned(title):
                _push(
                    {
                        "type": "local",
                        "title": title,
                        "document_id": payload.get("document_id") or None,
                    }
                )
    return citations


def _agent_tool_trace_payload(step: dict[str, Any]) -> dict[str, Any]:
    """把 agent_loop 的工具步骤转成统一链路事件负载（前端工具行渲染）。"""
    tool = str(step.get("tool") or "tool")
    status = str(step.get("status") or "running")
    if status == "running":
        detail = f"正在调用 {tool}…"
    elif status == "ok":
        count = step.get("result_count")
        detail = f"✔ {tool} · {count} 条结果" if count is not None else f"✔ {tool}"
    else:
        detail = f"✕ {tool} 调用失败"
    args_summary = str(step.get("args_summary") or "")
    if args_summary:
        detail = f"{detail}（{args_summary}）" if status == "running" else detail
    return {
        "phase": "agent",
        "step": f"tool:{step.get('idx') or tool}",
        "status": status,
        "detail": detail,
        "meta": {
            "call_id": str(step.get("call_id") or ""),
            "idx": step.get("idx"),
            "round": step.get("round"),
            "tool": tool,
            "args_summary": args_summary,
            "raw_args": str(step.get("raw_args") or "")[:4500],
            "raw_output": str(step.get("raw_output") or "")[:8500],
            "ms": step.get("elapsed_ms"),
            "result_count": step.get("result_count"),
            "ok": step.get("ok"),
            # 工具输出摘要（≤700 字）：工具卡展开时显示，历史/观测不依赖它
            "result_preview": str(step.get("result_preview") or "")[:20000],
            # 执行进度（工具内部上报的最新阶段）与序号：前端实时显示；
            # 序号参与去重，保证"只有进度变化"的帧也能送到前端。
            "progress": str(step.get("progress") or "")[:80],
            "progress_seq": int(step.get("progress_seq") or 0),
            # 命令/代码实时输出尾部：工具卡终端区边跑边刷新；序号参与去重，
            # 保证"只有输出变化"的帧也能送到前端。
            "output_tail": str(step.get("output_tail") or "")[-2400:],
            "output_seq": int(step.get("output_seq") or 0),
            # 步骤开始时间（毫秒）：前端工具卡计时用（历史回看用 ms）
            "started_at": step.get("started_at"),
            # 子智能体进度（spawn_subagent）：父卡里按子任务行显示
            "children": step.get("children") or [],
            "nested_seq": int(step.get("nested_seq") or 0),
            # 展示定型（1A）：实时卡与历史轨迹共用；前端按 render.type 套模板
            "render": step.get("render"),
        },
    }


def _agent_artifacts_from_tool_results(
    tool_results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """收集代码/命令产物（沙箱落盘后带本人鉴权下载 URL），供聊天流渲染下载卡。"""
    artifacts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in tool_results:
        if str(item.get("tool") or "") not in ("run_code", "run_shell"):
            continue
        payload = item.get("result")
        if not isinstance(payload, dict):
            continue
        for art in payload.get("artifacts") or []:
            if not isinstance(art, dict):
                continue
            url = str(art.get("url") or "")
            filename = str(art.get("filename") or "")
            if not url or not filename or url in seen:
                continue
            seen.add(url)
            artifacts.append(
                {
                    "filename": filename,
                    "size_bytes": int(art.get("size_bytes") or 0),
                    "url": url,
                }
            )
    return artifacts


async def _verify_agent_artifacts(artifacts: list[dict[str, Any]]) -> list[str]:
    """交付前自检（回路批次2）：产物文件存在且结构有效；pptx 页数>0 且无整页空白。"""
    settings = get_settings()
    problems: list[str] = []
    from app.services.agent_tools import extract_artifact_structure

    for art in artifacts[:5]:
        url = str(art.get("url") or "")
        parts = url.strip("/").split("/")
        if len(parts) != 5:
            continue
        path = _Path(settings.upload_dir) / "sandbox" / parts[2] / parts[3] / parts[4]
        if not path.is_file() or path.stat().st_size == 0:
            problems.append(f"{art.get('filename')} 文件缺失或为空")
            continue
        if path.suffix.lower() == ".pptx":
            try:
                structure = extract_artifact_structure(path)
                if not structure.get("total_pages"):
                    problems.append(f"{art.get('filename')} 没有任何页面")
                else:
                    empty = [
                        pg["page"] for pg in structure.get("pages", [])
                        if pg.get("title") == "(空页)" and not pg.get("texts")
                    ]
                    if empty:
                        problems.append(
                            f"{art.get('filename')} 第 {empty} 页为空白页"
                        )
            except Exception as exc:  # noqa: BLE001 —— 损坏文件给出可读原因
                problems.append(f"{art.get('filename')} 无法解析（{type(exc).__name__}）")
    return problems
