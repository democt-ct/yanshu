"""声明式 DAG 工作流引擎（F1）。

能力：
- 从 `app/workflows/*.yaml` 加载定义，校验节点类型/依赖存在性/无环；
- 拓扑序执行，节点级超时与重试；
- 运行与节点状态落库，失败保留现场，resume 跳过已 ok 的节点从断点继续；
- 节点类型：llm（一次生成）/ tool（单工具调用）/ agent（带白名单的子 agent）/
  confirm（人工确认，复用进程内确认信号）；
- run 级时间与 token 预算，超限标 failed(budget) 并保留已完成节点。

执行是进程内 asyncio 任务（个人服务规模足够）；进程重启导致的中断由
resume 恢复——running 节点会被重置为 pending 重新执行。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import yaml

from app.database import AsyncSessionLocal
from app.services.agent_tools import ToolContext, execute_tool
from app.services.confirm_signal_service import get_confirm_signal_service
from app.services.runtime.adapter import run_agent_v2
from app.services.runtime.store import InMemoryCheckpointStore
from app.services.runtime.tool_utils import chat_complete
from app.services.workflow_store import WorkflowStore

logger = logging.getLogger(__name__)

WORKFLOWS_DIR = Path(__file__).resolve().parent.parent / "workflows"
NODE_TYPES = {"llm", "tool", "agent", "confirm"}
DEFAULT_RUN_BUDGET_S = 600.0
DEFAULT_TOKEN_BUDGET = 400_000
DEFAULT_NODE_TIMEOUT_S = 120.0
DEFAULT_CONFIRM_TIMEOUT_S = 900.0
RETRY_BACKOFF_S = 1.0

LLM_SYSTEM_PROMPT = (
    "你是科研工作流里的生成节点。只完成当前节点的任务，输出直接给下游使用；"
    "不要复述指令，不要编造原文没有的证据。"
)
AGENT_SYSTEM_PROMPT = (
    "你是科研工作流里的子 agent。按任务要求调用工具取证，"
    "每一条结论都要能追溯到读到的文献内容；证据不足就明确说明。"
)


class WorkflowDefinitionError(ValueError):
    """工作流定义不合法（启动时或按需加载时抛出）。"""


class WorkflowAbortedError(Exception):
    """执行中止的基类。"""


class WorkflowFailedError(WorkflowAbortedError):
    """节点最终失败或预算耗尽。"""


class WorkflowCanceledError(WorkflowAbortedError):
    """用户主动取消。"""


# ---------------------------------------------------------------------------
# 定义
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NodeSpec:
    id: str
    type: str
    label: str = ""
    prompt: str = ""
    system_prompt: str = ""
    tool: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    tools: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    retry_max: int = 0
    timeout_s: float = DEFAULT_NODE_TIMEOUT_S
    max_tokens: int = 8192
    # 多智能体扩展（F2）：角色名、写入黑板的条目类型、token 预算占比
    role: str = ""
    blackboard_kind: str = ""
    token_share: float = 0.0
    # 聊天桥接（F3）：标记最终输出节点（正文取该节点的 text）
    final: bool = False


@dataclass(frozen=True)
class WorkflowDefinition:
    key: str
    name: str
    description: str
    triggers: tuple[str, ...]
    budget_s: float
    token_budget: int
    nodes: tuple[NodeSpec, ...]
    order: tuple[str, ...]
    # 聊天桥接（F3）：斜杠命令词（不带 /），如"综述"；空表示不进聊天目录
    command: str = ""

    @property
    def node_map(self) -> dict[str, NodeSpec]:
        return {node.id: node for node in self.nodes}

    @property
    def ordered_nodes(self) -> list[NodeSpec]:
        return [self.node_map[node_id] for node_id in self.order]

    @property
    def final_node_id(self) -> str | None:
        """最终输出节点：显式 final 标记优先，否则取拓扑序最后一个非 confirm 节点。"""
        for node in self.ordered_nodes:
            if node.final:
                return node.id
        for node in reversed(self.ordered_nodes):
            if node.type != "confirm":
                return node.id
        return None


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_definition(data: dict[str, Any], *, source: str = "<inline>") -> WorkflowDefinition:
    """把 YAML dict 解析成定义并做完整校验。"""
    if not isinstance(data, dict):
        raise WorkflowDefinitionError(f"{source}: 顶层必须是映射")

    key = str(data.get("key") or "").strip()
    if not key:
        raise WorkflowDefinitionError(f"{source}: 缺少 key")
    raw_nodes = data.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise WorkflowDefinitionError(f"{source}: nodes 必须是非空列表")

    nodes: list[NodeSpec] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_nodes):
        if not isinstance(raw, dict):
            raise WorkflowDefinitionError(f"{source}: 第 {index + 1} 个节点不是映射")
        node_id = str(raw.get("id") or "").strip()
        if not node_id:
            raise WorkflowDefinitionError(f"{source}: 第 {index + 1} 个节点缺少 id")
        if node_id in seen:
            raise WorkflowDefinitionError(f"{source}: 节点 id 重复：{node_id}")
        seen.add(node_id)

        node_type = str(raw.get("type") or "").strip()
        if node_type not in NODE_TYPES:
            raise WorkflowDefinitionError(
                f"{source}/{node_id}: type 必须是 {sorted(NODE_TYPES)} 之一"
            )
        if node_type in {"llm", "agent"} and not str(raw.get("prompt") or "").strip():
            raise WorkflowDefinitionError(f"{source}/{node_id}: {node_type} 节点必须有 prompt")
        if node_type == "tool" and not str(raw.get("tool") or "").strip():
            raise WorkflowDefinitionError(f"{source}/{node_id}: tool 节点必须有 tool 名")

        retry = raw.get("retry") or {}
        if not isinstance(retry, dict):
            retry = {}
        depends_on = raw.get("depends_on") or []
        tools = raw.get("tools") or []
        params = raw.get("params") or {}
        if not isinstance(depends_on, list) or not isinstance(tools, list):
            raise WorkflowDefinitionError(f"{source}/{node_id}: depends_on/tools 必须是列表")
        if not isinstance(params, dict):
            raise WorkflowDefinitionError(f"{source}/{node_id}: params 必须是映射")

        nodes.append(
            NodeSpec(
                id=node_id,
                type=node_type,
                label=str(raw.get("label") or "").strip(),
                prompt=str(raw.get("prompt") or ""),
                system_prompt=str(raw.get("system_prompt") or ""),
                tool=str(raw.get("tool") or ""),
                params=dict(params),
                tools=tuple(str(item) for item in tools),
                depends_on=tuple(str(item) for item in depends_on),
                retry_max=max(0, _as_int(retry.get("max"), 0)),
                timeout_s=_as_float(raw.get("timeout_s"), DEFAULT_NODE_TIMEOUT_S),
                max_tokens=max(256, _as_int(raw.get("max_tokens"), 8192)),
                role=str(raw.get("role") or "").strip(),
                blackboard_kind=str(raw.get("writes") or "").strip(),
                token_share=max(0.0, _as_float(raw.get("token_share"), 0.0)),
                final=bool(raw.get("final") or False),
            )
        )

    node_ids = {node.id for node in nodes}
    for node in nodes:
        missing = [dep for dep in node.depends_on if dep not in node_ids]
        if missing:
            raise WorkflowDefinitionError(
                f"{source}/{node.id}: depends_on 指向不存在的节点：{missing}"
            )

    order = topological_order(nodes)
    triggers = data.get("triggers") or []
    return WorkflowDefinition(
        key=key,
        name=str(data.get("name") or key),
        description=str(data.get("description") or ""),
        triggers=tuple(str(item) for item in triggers) if isinstance(triggers, list) else (),
        budget_s=_as_float(data.get("budget_s"), DEFAULT_RUN_BUDGET_S),
        token_budget=max(1000, _as_int(data.get("token_budget"), DEFAULT_TOKEN_BUDGET)),
        nodes=tuple(nodes),
        order=tuple(order),
        command=str(data.get("command") or "").strip(),
    )


def topological_order(nodes: list[NodeSpec]) -> list[str]:
    """Kahn 拓扑排序；有环直接报错（DAG 的硬约束）。"""
    by_id = {node.id: node for node in nodes}
    indegree = {node.id: len(node.depends_on) for node in nodes}
    children: dict[str, list[str]] = {node.id: [] for node in nodes}
    for node in nodes:
        for dep in node.depends_on:
            children[dep].append(node.id)

    queue = [node.id for node in nodes if indegree[node.id] == 0]
    order: list[str] = []
    while queue:
        current = queue.pop(0)
        order.append(current)
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if len(order) != len(by_id):
        cyclic = sorted(node_id for node_id, degree in indegree.items() if degree > 0)
        raise WorkflowDefinitionError(f"依赖存在环：{cyclic}")
    return order


def load_definitions(directory: Path | None = None) -> dict[str, WorkflowDefinition]:
    """加载目录下全部 *.yaml；同名 key 视为配置错误。"""
    directory = directory or WORKFLOWS_DIR
    definitions: dict[str, WorkflowDefinition] = {}
    if not directory.exists():
        return definitions
    for path in sorted(directory.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise WorkflowDefinitionError(f"{path.name}: YAML 解析失败：{exc}") from exc
        definition = parse_definition(data, source=path.name)
        if definition.key in definitions:
            raise WorkflowDefinitionError(f"{path.name}: key 重复：{definition.key}")
        definitions[definition.key] = definition
    return definitions


_definitions: dict[str, WorkflowDefinition] | None = None


def get_definitions(reload: bool = False) -> dict[str, WorkflowDefinition]:
    global _definitions
    if reload or _definitions is None:
        _definitions = load_definitions(WORKFLOWS_DIR)
    return _definitions


def get_definition(key: str) -> WorkflowDefinition | None:
    return get_definitions().get(key)


# ---------------------------------------------------------------------------
# 模板渲染
# ---------------------------------------------------------------------------

_TEMPLATE_RE = re.compile(
    r"\{\{\s*(input|nodes)\.([A-Za-z0-9_]+)(?:\.([A-Za-z0-9_]+))?\s*\}\}"
)


def render_template(text: str, context: dict[str, Any]) -> str:
    """渲染 {{ input.x }} / {{ nodes.id.field }}；缺失值渲染为空串。"""

    def replace(match: re.Match[str]) -> str:
        root, key, sub = match.group(1), match.group(2), match.group(3)
        if root == "input":
            value = (context.get("input") or {}).get(key)
        else:
            value = (context.get("nodes") or {}).get(key)
            if sub and isinstance(value, dict):
                value = value.get(sub)
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    return _TEMPLATE_RE.sub(replace, text or "")


def _render_params(params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    rendered: dict[str, Any] = {}
    for key, value in params.items():
        rendered[key] = render_template(value, context) if isinstance(value, str) else value
    return rendered


# ---------------------------------------------------------------------------
# 节点执行
# ---------------------------------------------------------------------------


def _usage_tokens(output: dict[str, Any]) -> int:
    usage = output.get("usage") or {}
    try:
        return int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        return 0


# 角色被预算收工具后的停止原因：run 标 degraded，但结果仍可用
_DEGRADED_REASONS = {
    "budget_forced",
    "token_budget_forced",
    "budget_exceeded",
    "rounds_exhausted",
}


def _is_degraded(output: dict[str, Any]) -> bool:
    return str(output.get("stopped_reason") or "") in _DEGRADED_REASONS


async def _run_llm_node(node: NodeSpec, prompt: str, user_id: UUID) -> dict[str, Any]:
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    message = await chat_complete(
        [
            {"role": "system", "content": node.system_prompt or LLM_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        max_tokens=node.max_tokens,
        usage_sink=usage,
    )
    text = str(message.get("content") or "").strip()
    if not text:
        raise RuntimeError("LLM 节点返回空内容")
    return {"text": text, "usage": usage}


async def _run_tool_node(node: NodeSpec, params: dict[str, Any], user_id: UUID) -> dict[str, Any]:
    async with AsyncSessionLocal() as db:
        ctx = ToolContext(db=db, user_id=user_id)
        result = await execute_tool(node.tool, params, ctx)
    if not result.get("ok"):
        raise RuntimeError(f"工具 {node.tool} 失败：{result.get('error')}")
    return {"tool": node.tool, "result": result.get("result")}


async def _run_agent_node(
    node: NodeSpec,
    prompt: str,
    user_id: UUID,
    budget_s: float,
    token_budget: int | None = None,
) -> dict[str, Any]:
    async with AsyncSessionLocal() as db:
        ctx = ToolContext(db=db, user_id=user_id)
        state, steps = await run_agent_v2(
            ctx,
            system_prompt=node.system_prompt or AGENT_SYSTEM_PROMPT,
            user_message=prompt,
            tool_names=list(node.tools),
            total_budget_s=budget_s,
            store=InMemoryCheckpointStore(),
        )
    text = (state.final_answer or "").strip()
    if not text:
        raise RuntimeError(
            f"子 agent 未产出结果：{state.stopped_reason or 'empty'}"
            "（模型无输出）"
        )
    return {
        "text": text,
        "stopped_reason": state.stopped_reason or "final_answer",
        "steps": len(steps),
        "usage": dict(state.usage_totals),
    }


async def _run_confirm_node(node: NodeSpec, run_id: UUID, timeout_s: float) -> dict[str, Any]:
    approved = await get_confirm_signal_service().wait(
        f"{run_id}:{node.id}", timeout_s=timeout_s
    )
    if not approved:
        raise RuntimeError("人工确认超时或被拒绝")
    return {"approved": True}


async def _execute_node(
    node: NodeSpec,
    context: dict[str, Any],
    user_id: UUID,
    run_id: UUID,
    remaining_s: float,
    token_budget: int | None = None,
) -> dict[str, Any]:
    """按节点类型执行一次（不含重试与状态落库）。"""
    prompt = render_template(node.prompt, context)
    if node.type == "llm":
        return await _run_llm_node(node, prompt, user_id)
    if node.type == "tool":
        return await _run_tool_node(node, _render_params(node.params, context), user_id)
    if node.type == "agent":
        budget = min(node.timeout_s, remaining_s) if remaining_s > 0 else node.timeout_s
        return await _run_agent_node(node, prompt, user_id, budget, token_budget)
    return await _run_confirm_node(node, run_id, min(node.timeout_s, remaining_s))


async def _execute_with_retry(
    node: NodeSpec,
    context: dict[str, Any],
    user_id: UUID,
    run_id: UUID,
    remaining_s: float,
    store: WorkflowStore,
    token_budget: int | None = None,
) -> dict[str, Any]:
    """节点级重试：失败按 retry.max 重来，最终仍失败则标记并抛 RunFailed。"""
    last_error = "unknown"
    for attempt in range(1, node.retry_max + 2):
        await store.mark_step_running(run_id, node.id, attempt)
        timeout_s = max(1.0, min(node.timeout_s, remaining_s))
        try:
            output = await asyncio.wait_for(
                _execute_node(node, context, user_id, run_id, remaining_s, token_budget),
                timeout=timeout_s,
            )
        except TimeoutError:
            last_error = f"节点超时（上限 {timeout_s:.0f}s）"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 节点失败要折叠成状态与文案
            last_error = f"{type(exc).__name__}: {exc}"
        else:
            await store.mark_step_ok(run_id, node.id, output)
            return output
        logger.warning(
            "workflow node failed run=%s node=%s attempt=%d/%d error=%s",
            run_id,
            node.id,
            attempt,
            node.retry_max + 1,
            last_error,
        )
        if attempt <= node.retry_max:
            await asyncio.sleep(RETRY_BACKOFF_S)
    await store.mark_step_failed(run_id, node.id, last_error)
    raise WorkflowFailedError(f"节点 {node.id} 失败：{last_error}")


# ---------------------------------------------------------------------------
# 运行编排
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


async def execute_run(
    run_id: UUID,
    definition: WorkflowDefinition,
    user_id: UUID,
    *,
    store: WorkflowStore | None = None,
    on_node_output: Callable[[NodeSpec, dict[str, Any], UUID], Awaitable[None]] | None = None,
) -> None:
    """执行（或续跑）一次工作流；所有异常折叠为 run 状态，不向调用方抛。

    on_node_output：节点成功后的回调（多智能体用它把角色输出写入黑板）；
    回调异常只记日志，不影响执行。
    """
    store = store or WorkflowStore()
    run = await store.get_run(run_id)
    if run is None:
        logger.warning("workflow run not found: %s", run_id)
        return

    started = time.perf_counter()
    await store.update_run(run_id, status="running", started_at=_now(), error=None)
    steps = {step.node_id: step for step in await store.get_steps(run_id)}
    context: dict[str, Any] = {"input": run.input_data or {}, "nodes": {}}
    for node_id, step in steps.items():
        if step.status == "ok" and step.output is not None:
            context["nodes"][node_id] = step.output

    tokens_used = 0
    degraded = bool(getattr(run, "degraded", False))
    try:
        for node in definition.ordered_nodes:
            step = steps.get(node.id)
            if step is not None and step.status == "ok":
                continue
            remaining = definition.budget_s - (time.perf_counter() - started)
            if remaining <= 0:
                raise WorkflowFailedError(f"运行预算 {definition.budget_s:.0f}s 已用尽")
            if tokens_used >= definition.token_budget:
                raise WorkflowFailedError(f"运行 token 预算 {definition.token_budget} 已用尽")

            node_token_budget = (
                int(definition.token_budget * node.token_share) if node.token_share > 0 else None
            )
            output = await _execute_with_retry(
                node, context, user_id, run_id, remaining, store, node_token_budget
            )
            tokens_used += _usage_tokens(output)
            if _is_degraded(output):
                degraded = True
            context["nodes"][node.id] = output
            await store.update_run(run_id, context=context, degraded=degraded)
            if on_node_output is not None:
                try:
                    await on_node_output(node, output, run_id)
                except Exception:  # noqa: BLE001 —— 黑板写入失败不该毁掉整次运行
                    logger.warning("workflow node hook failed run=%s node=%s", run_id, node.id)

        await store.update_run(
            run_id,
            status="succeeded",
            finished_at=_now(),
            context=context,
            error=None,
            degraded=degraded,
        )
    except WorkflowCanceledError as exc:
        await store.update_run(
            run_id, status="canceled", error=str(exc), finished_at=_now(), context=context
        )
    except WorkflowFailedError as exc:
        await store.update_run(
            run_id, status="failed", error=str(exc), finished_at=_now(), context=context
        )
    except asyncio.CancelledError:
        await store.update_run(
            run_id, status="canceled", error="任务被中止", finished_at=_now(), context=context
        )
        raise
    except Exception as exc:  # noqa: BLE001 —— 引擎兜底，绝不让任务静默消失
        logger.exception("workflow run crashed run=%s", run_id)
        await store.update_run(
            run_id,
            status="failed",
            error=f"{type(exc).__name__}: {exc}",
            finished_at=_now(),
            context=context,
        )


# ---------------------------------------------------------------------------
# 进程内任务登记（取消/防重复启动）
# ---------------------------------------------------------------------------

_tasks: dict[str, asyncio.Task] = {}


def is_running(run_id: UUID) -> bool:
    task = _tasks.get(str(run_id))
    return task is not None and not task.done()


def launch_run(
    run_id: UUID,
    definition: WorkflowDefinition,
    user_id: UUID,
    *,
    store: WorkflowStore | None = None,
    on_node_output: Callable[[NodeSpec, dict[str, Any], UUID], Awaitable[None]] | None = None,
) -> bool:
    """启动后台执行任务；同一 run 已在跑时返回 False。"""
    key = str(run_id)
    if is_running(run_id):
        return False
    task = asyncio.create_task(
        execute_run(
            run_id, definition, user_id, store=store, on_node_output=on_node_output
        ),
        name=f"workflow:{key}",
    )
    _tasks[key] = task

    def _done(finished: asyncio.Task) -> None:
        _tasks.pop(key, None)
        if finished.cancelled():
            return
        error = finished.exception()
        if error is not None:
            logger.error("workflow task crashed run=%s error=%s", key, error)

    task.add_done_callback(_done)
    return True


def cancel_run(run_id: UUID) -> bool:
    """取消正在执行的 run；没有活动任务返回 False（状态由路由兜底写库）。"""
    task = _tasks.get(str(run_id))
    if task is None or task.done():
        return False
    task.cancel()
    return True
