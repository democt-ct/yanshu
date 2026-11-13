"""多智能体科研流水线（F2）：五角色协作 + 黑板共享。

实现方式：复用 F1 的 DAG 引擎执行 `multi_agent_review` 定义；每个角色节点
是一次独立 agent 循环（独立 system prompt / 工具白名单 / 上下文），节点输出
既落在 workflow_steps（可续跑），也追加到 blackboard_entries（可回看协作过程）。
预算：定义里每个节点声明 token_share，引擎换算成该角色的 token 上限；超限即
被收工具、降级作答，run 标 degraded 但仍完成。
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from app.database import AsyncSessionLocal
from app.models.blackboard import BlackboardEntry
from app.models.workflow import WorkflowRun, WorkflowStep
from app.services import workflow_engine
from app.services.workflow_engine import NodeSpec, WorkflowDefinition
from app.services.workflow_store import WorkflowStore

MULTI_AGENT_KEY = "multi_agent_review"

ROLE_LABELS = {
    "planner": "规划员",
    "retriever": "检索员",
    "reader": "精读员",
    "writer": "撰写员",
    "critic": "审稿员",
}
KIND_LABELS = {
    "plan": "计划",
    "evidence_list": "候选文献",
    "evidence": "逐篇证据",
    "draft": "草稿",
    "critique": "审稿意见",
    "final": "修订稿",
}


class MultiAgentError(ValueError):
    """多智能体运行的前置条件不满足。"""


def get_definition() -> WorkflowDefinition:
    definition = workflow_engine.get_definition(MULTI_AGENT_KEY)
    if definition is None:
        raise MultiAgentError("多智能体工作流定义未加载（检查 app/workflows/*.yaml）")
    return definition


async def start_run(user_id: UUID, task: str) -> UUID:
    """创建并启动一次多智能体运行。"""
    task = (task or "").strip()
    if not task:
        raise MultiAgentError("任务不能为空")
    definition = get_definition()
    store = WorkflowStore()
    run_id = await store.create_run(
        user_id=user_id,
        workflow_key=definition.key,
        input_data={"task": task},
        node_ids=[node.id for node in definition.nodes],
    )
    workflow_engine.launch_run(
        run_id, definition, user_id, store=store, on_node_output=write_blackboard
    )
    return run_id


async def write_blackboard(node: NodeSpec, output: dict[str, Any], run_id: UUID) -> None:
    """节点成功后的黑板写入（由引擎回调）。"""
    if not node.blackboard_kind:
        return
    async with AsyncSessionLocal() as db:
        db.add(
            BlackboardEntry(
                run_id=run_id,
                kind=node.blackboard_kind,
                agent=node.role or "agent",
                round=1 if node.blackboard_kind == "final" else 0,
                content={
                    "node_id": node.id,
                    "text": str(output.get("text") or ""),
                    "usage": output.get("usage") or {},
                    "stopped_reason": output.get("stopped_reason"),
                },
            )
        )
        await db.commit()


async def list_entries(run_id: UUID) -> list[BlackboardEntry]:
    from sqlalchemy import select

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(BlackboardEntry)
            .where(BlackboardEntry.run_id == run_id)
            .order_by(BlackboardEntry.created_at.asc())
        )
        return list(result.scalars().all())


async def list_runs(user_id: UUID, limit: int = 20) -> list[WorkflowRun]:
    store = WorkflowStore()
    runs = await store.list_runs(user_id, limit=limit * 3)
    return [run for run in runs if run.workflow_key == MULTI_AGENT_KEY][:limit]


def role_timeline(
    definition: WorkflowDefinition, steps: list[WorkflowStep]
) -> list[dict[str, Any]]:
    """把节点状态整理成角色时间线（谁在跑、耗时、token）。"""
    by_id = {step.node_id: step for step in steps}
    timeline: list[dict[str, Any]] = []
    for node in definition.ordered_nodes:
        step = by_id.get(node.id)
        output = (step.output or {}) if step else {}
        usage = output.get("usage") or {}
        seconds = None
        if step is not None and step.started_at and step.finished_at:
            seconds = round((step.finished_at - step.started_at).total_seconds(), 1)
        timeline.append(
            {
                "node_id": node.id,
                "role": node.role or "agent",
                "role_label": ROLE_LABELS.get(node.role, node.role or node.id),
                "kind": node.blackboard_kind,
                "kind_label": KIND_LABELS.get(node.blackboard_kind, node.blackboard_kind),
                "label": node.label or node.id,
                "status": step.status if step else "pending",
                "attempts": step.attempts if step else 0,
                "seconds": seconds,
                "tokens": int(usage.get("prompt_tokens") or 0)
                + int(usage.get("completion_tokens") or 0),
                "stopped_reason": output.get("stopped_reason"),
                "error": step.error if step else None,
            }
        )
    return timeline


def final_draft(run: WorkflowRun) -> str:
    """取最终稿：优先修订稿，其次草稿。"""
    nodes = (run.context or {}).get("nodes") or {}
    for node_id in ("revise", "write"):
        text = str((nodes.get(node_id) or {}).get("text") or "")
        if text:
            return text
    return ""
