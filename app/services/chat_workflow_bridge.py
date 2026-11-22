"""聊天 ↔ DAG 工作流桥接（F3）：把 YAML 工作流/多智能体收进工作模式。

- 发起：斜杠命令（/综述、/文献对比）或自然语言触发词命中带 command 的定义；
- 执行：复用 workflow_engine 的进程内后台任务 + workflow_runs 落库，聊天流只
  轮询快照，把节点状态转成时间线工具行帧（step key = tool:{node_id}）；
- 预算：聊天内发起的运行统一砍到 CHAT_FLOW_BUDGET_S（超时走引擎既有的收工具
  降级），完整预算仍可在 /workflows 页面发起；
- 确认：文献对比的人工确认节点复用 confirm_signal_service（引擎等待
  {run_id}:{node_id}），聊天确认条的 {request_id}:{idx} key 通过
  _flow_confirm_targets 映射转发，前端确认条零改动。
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from app.services import multi_agent_service, workflow_engine
from app.services.workflow_engine import WorkflowDefinition
from app.services.workflow_store import WorkflowStore

# 聊天内发起的运行预算上限（2026-11-21 用户拍板：聊天里干等 25 分钟不现实；
# 超时节点被收工具降级作答，完整 25 分钟运行仍在 /workflows 页面发起）
CHAT_FLOW_BUDGET_S = 600.0
SNAPSHOT_POLL_INTERVAL_S = 0.8
HEARTBEAT_INTERVAL_S = 10.0
TERMINAL_STATUSES = {"succeeded", "failed", "canceled"}

MULTI_AGENT_KEY = multi_agent_service.MULTI_AGENT_KEY


@dataclass(frozen=True)
class FlowMatch:
    """一次流程命中：定义 + 剥离前缀后的任务文本 + 命中方式。"""

    definition: WorkflowDefinition
    task: str
    matched_by: str  # "command" | "trigger"


def list_chat_flows() -> list[WorkflowDefinition]:
    """进入聊天目录的工作流：YAML 顶层声明了 command 的定义。"""
    return [
        definition
        for definition in workflow_engine.get_definitions().values()
        if definition.command
    ]


def flow_catalog() -> list[dict[str, str]]:
    """斜杠菜单数据源（与技能目录同构，前端只在工作模式展示）。"""
    return [
        {
            "name": definition.command,
            "title": definition.name,
            "label": definition.description or definition.name,
            "kind": "flow",
            "key": definition.key,
        }
        for definition in list_chat_flows()
    ]


def match_flow(query: str | None) -> FlowMatch | None:
    """斜杠命令精确匹配 + 自然语言触发词子串匹配；不命中返回 None。"""
    text = (query or "").strip()
    if not text:
        return None
    slash = re.match(r"^/([^\s]+)", text)
    if slash:
        for definition in list_chat_flows():
            if definition.command and slash.group(1) == definition.command:
                return FlowMatch(
                    definition=definition,
                    task=_strip_command(text, definition.command),
                    matched_by="command",
                )
    for definition in list_chat_flows():
        if any(trigger in text for trigger in definition.triggers):
            return FlowMatch(definition=definition, task=text, matched_by="trigger")
    return None


def _strip_command(text: str, command: str) -> str:
    prefix = f"/{command}"
    if text.startswith(prefix):
        return text[len(prefix) :].strip()
    return text


async def start_flow_run(
    user_id: UUID, match: FlowMatch
) -> tuple[UUID, WorkflowDefinition]:
    """创建并启动一次聊天内工作流运行，返回 (run_id, 生效定义)。"""
    definition = match.definition
    if definition.budget_s > CHAT_FLOW_BUDGET_S:
        definition = replace(definition, budget_s=CHAT_FLOW_BUDGET_S)
    store = WorkflowStore()
    # 两个输入 key 都带上：multi_agent_review 用 input.task，
    # literature_compare 用 input.query，渲染模板各取所需。
    run_id = await store.create_run(
        user_id=user_id,
        workflow_key=definition.key,
        input_data={"task": match.task, "query": match.task},
        node_ids=[node.id for node in definition.nodes],
    )
    on_node_output = (
        multi_agent_service.write_blackboard
        if definition.key == MULTI_AGENT_KEY
        else None
    )
    workflow_engine.launch_run(
        run_id, definition, user_id, store=store, on_node_output=on_node_output
    )
    return run_id, definition


def flow_detail_url(workflow_key: str, run_id: UUID) -> str:
    """运行详情页：多智能体用角色时间线页，其余用通用工作流详情页。"""
    if workflow_key == MULTI_AGENT_KEY:
        return f"/agents/runs/{run_id}"
    return f"/workflows/runs/{run_id}"


# ---------------------------------------------------------------------------
# 聊天确认条 → 工作流确认节点 的 key 映射
# ---------------------------------------------------------------------------

_flow_confirm_targets: dict[str, str] = {}


def register_flow_confirm(chat_key: str, workflow_key: str) -> None:
    """登记映射：聊天确认条的 {request_id}:{idx} → 引擎的 {run_id}:{node_id}。"""
    _flow_confirm_targets[chat_key] = workflow_key


def pop_flow_confirm_target(chat_key: str) -> str | None:
    return _flow_confirm_targets.pop(chat_key, None)


def discard_flow_confirms(run_id: UUID) -> None:
    """运行终态后清掉该 run 遗留的映射（用户一直不确认时的兜底回收）。"""
    prefix = f"{run_id}:"
    for key in [k for k, v in _flow_confirm_targets.items() if v.startswith(prefix)]:
        _flow_confirm_targets.pop(key, None)


# ---------------------------------------------------------------------------
# 快照轮询 → 事件流
# ---------------------------------------------------------------------------


def _step_seconds(step: Any) -> str:
    if step.started_at and step.finished_at:
        return f"{step.finished_at - step.started_at:.1f}s".replace(".0s", "s")
    return ""


def _final_text_from_steps(
    steps: list[Any], definition: WorkflowDefinition
) -> str:
    """取最终稿：final 节点优先，兜底拓扑序最后一个有文本输出的节点。"""
    by_id = {step.node_id: step for step in steps}
    candidates = list(definition.ordered_nodes)
    final_id = definition.final_node_id
    ordered_ids = [final_id] if final_id else []
    ordered_ids += [node.id for node in reversed(candidates) if node.id != final_id]
    for node_id in ordered_ids:
        step = by_id.get(node_id)
        output = (step.output or {}) if step is not None else {}
        text = str(output.get("text") or output.get("result") or "").strip()
        if text:
            return text
    return ""


def _run_tokens(steps: list[Any]) -> dict[str, int]:
    """run 级 token 用量（各节点 output.usage 求和，观测用）。"""
    prompt = completion = 0
    for step in steps:
        usage = ((step.output or {}).get("usage") or {}) if step.output else {}
        prompt += int(usage.get("prompt_tokens") or 0)
        completion += int(usage.get("completion_tokens") or 0)
    return {"prompt_tokens": prompt, "completion_tokens": completion}


async def stream_flow_events(
    run_id: UUID, definition: WorkflowDefinition
) -> AsyncIterator[dict[str, Any]]:
    """轮询 run 快照，产出节点状态变化事件；终态产出 final 事件。

    事件形状：
    - {"kind": "step", "node_id", "status", "detail", "meta"}   节点状态变化
    - {"kind": "confirm_wait", "node_id", "label", "workflow_key", "detail"}
                                                                确认节点等待中
    - {"kind": "heartbeat", "detail"}                            长节点心跳
    - {"kind": "final", "status", "text", "detail_url", "degraded", "error", "tokens"}
    """
    store = WorkflowStore()
    node_by_id = definition.node_map
    last_status: dict[str, str] = {}
    run_started_at = time.monotonic()
    last_event_at = run_started_at
    while True:
        run = await store.get_run(run_id)
        steps = await store.get_steps(run_id)
        if run is None:
            yield {
                "kind": "final",
                "status": "failed",
                "text": "",
                "detail_url": "",
                "degraded": False,
                "error": "运行记录不存在",
                "tokens": 0,
            }
            return
        changed = False
        for step in steps:
            prev = last_status.get(step.node_id)
            if step.status == prev or step.status == "pending":
                continue
            changed = True
            last_status[step.node_id] = step.status
            node = node_by_id.get(step.node_id)
            label = (node.label if node and node.label else step.node_id) or step.node_id
            if step.status == "running":
                detail = f"正在执行 {label}…"
            elif step.status == "ok":
                seconds = _step_seconds(step)
                detail = f"✔ {label} 完成" + (f"（{seconds}）" if seconds else "")
            elif step.status == "failed":
                detail = f"✕ {label} 失败：{str(step.error or '')[:120]}"
            else:
                detail = f"{label} · {step.status}"
            output = step.output or {}
            preview = str(output.get("text") or output.get("result") or "")[:700]
            yield {
                "kind": "step",
                "node_id": step.node_id,
                "status": step.status,
                "detail": detail,
                "meta": {
                    "tool": label,
                    "node_id": step.node_id,
                    "ms": int(
                        (step.finished_at - step.started_at).total_seconds() * 1000
                    )
                    if step.started_at and step.finished_at
                    else None,
                    "result_preview": preview,
                },
            }
            if step.status == "running" and node is not None and node.type == "confirm":
                yield {
                    "kind": "confirm_wait",
                    "node_id": step.node_id,
                    "label": label,
                    "workflow_key": f"{run_id}:{step.node_id}",
                    "detail": f"工作流等待人工确认：{label}",
                }
        if run.status in TERMINAL_STATUSES:
            break
        now = time.monotonic()
        if changed:
            last_event_at = now
        elif now - last_event_at >= HEARTBEAT_INTERVAL_S:
            last_event_at = now
            active = [
                node_by_id[node_id].label or node_id
                for node_id, status in last_status.items()
                if status == "running" and node_id in node_by_id
            ]
            elapsed = f" · 已 {int(now - run_started_at)}s"
            label = active[0] if active else definition.name
            yield {"kind": "heartbeat", "detail": f"{label} 执行中…{elapsed}"}
        await asyncio.sleep(SNAPSHOT_POLL_INTERVAL_S)

    discard_flow_confirms(run_id)
    final_text = ""
    if run.status == "succeeded":
        final_text = _final_text_from_steps(steps, definition)
    yield {
        "kind": "final",
        "status": run.status,
        "text": final_text,
        "detail_url": flow_detail_url(run.workflow_key, run_id),
        "degraded": bool(run.degraded),
        "error": run.error,
        "tokens": _run_tokens(steps),
    }
