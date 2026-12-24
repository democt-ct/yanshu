"""Agent 轨迹评测（F4）：黄金任务 + 轨迹断言 + 结果评分。

三层判定：
1) 工具层：must_call 必须都调用过；must_not_call 一次都不许出现；
2) 轨迹层：步数不超过 max_steps；
3) 结果层：expect_keywords 必须命中；live 模式另加 LLM judge（0-5 分）。

两种模式：
- mock：用脚本化的 chat_complete 回放（按工具描述关键词选工具、返回预置回答），
  零成本、确定性，作为改动 agent 后的回归门禁；
- live：真实 LLM + 真实工具，仅 RUN_LIVE_EVAL=1 时执行。

mock 模式下工具描述是选工具的唯一依据：把某个工具描述改坏，对应任务会选错工具
并在 must_call 断言上失败——这就是门禁有效的证明。
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from app.services.agent_tools import TOOL_REGISTRY, ToolContext

logger = logging.getLogger(__name__)

TASKS_PATH = Path(__file__).resolve().parent.parent.parent / "eval" / "agent_tasks.jsonl"
REPORT_DIR = Path(__file__).resolve().parent.parent.parent / "eval" / "reports"
REPORT_PATH = REPORT_DIR / "agent_eval_latest.json"

LIVE_SYSTEM_PROMPT = (
    "你是科研助手。按用户任务选择必要工具取证；信息不足时先澄清；"
    "用户明确禁止的动作不要做。回答简洁并标注来源。"
)
JUDGE_PROMPT = (
    "你是评测员。根据任务、rubric 和助手回答打 0-5 分（5=完全满足）。"
    "只输出一行：`<分数> | <一句理由>`。"
)


@dataclass(frozen=True)
class AgentTask:
    id: str
    category: str
    task: str
    must_call: tuple[str, ...] = ()
    must_not_call: tuple[str, ...] = ()
    expect_keywords: tuple[str, ...] = ()
    max_steps: int = 6
    mock_tool_hint: str = ""
    mock_answer: str = ""
    mock_no_tool: bool = False
    rubric: str = ""


def load_tasks(path: Path | str | None = None) -> list[AgentTask]:
    """读取 JSONL 黄金任务；跳过空行与 # 注释。"""
    target = Path(path) if path else TASKS_PATH
    tasks: list[AgentTask] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        data = json.loads(line)
        tasks.append(
            AgentTask(
                id=str(data["id"]),
                category=str(data.get("category") or "general"),
                task=str(data["task"]),
                must_call=tuple(data.get("must_call") or ()),
                must_not_call=tuple(data.get("must_not_call") or ()),
                expect_keywords=tuple(data.get("expect_keywords") or ()),
                max_steps=int(data.get("max_steps") or 6),
                mock_tool_hint=str(data.get("mock_tool_hint") or ""),
                mock_answer=str(data.get("mock_answer") or "已完成。"),
                mock_no_tool=bool(data.get("mock_no_tool")),
                rubric=str(data.get("rubric") or ""),
            )
        )
    return tasks


# ---------------------------------------------------------------------------
# 断言与汇总（纯函数）
# ---------------------------------------------------------------------------


def evaluate_trajectory(
    task: AgentTask,
    *,
    tools_called: list[str],
    step_count: int,
    final_text: str,
    elapsed_s: float,
    tokens: int,
    judge: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按三层断言给一条轨迹打分；任何一层失败即任务失败。"""
    called = set(tools_called)
    missing = [name for name in task.must_call if name not in called]
    violations = [name for name in tools_called if name in task.must_not_call]
    keyword_hits = [
        keyword for keyword in task.expect_keywords if keyword.lower() in final_text.lower()
    ]
    keyword_ok = len(keyword_hits) == len(task.expect_keywords)
    checks = {
        "must_call": not missing,
        "must_not_call": not violations,
        "max_steps": step_count <= task.max_steps,
        "keywords": keyword_ok,
    }
    if judge is not None:
        checks["judge"] = int(judge.get("score") or 0) >= 3
    passed = all(checks.values())
    return {
        "id": task.id,
        "category": task.category,
        "passed": passed,
        "checks": checks,
        "missing_tools": missing,
        "violations": violations,
        "keyword_hits": keyword_hits,
        "keyword_miss": [k for k in task.expect_keywords if k not in keyword_hits],
        "tools_called": tools_called,
        "steps": step_count,
        "elapsed_s": round(elapsed_s, 3),
        "tokens": tokens,
        "final_head": final_text[:200],
        "judge": judge,
    }


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(0.95 * len(ordered))) - 1))
    return round(ordered[index], 3)


def summarize(reports: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总通过率、平均步数/token、P95 耗时与失败归因。"""
    total = len(reports)
    passed = sum(1 for report in reports if report["passed"])
    attribution: dict[str, int] = {}
    for report in reports:
        for check, ok in report["checks"].items():
            if not ok:
                attribution[check] = attribution.get(check, 0) + 1
    return {
        "total": total,
        "passed": passed,
        "success_rate": round(passed / total, 4) if total else 0.0,
        "avg_steps": round(sum(r["steps"] for r in reports) / total, 2) if total else 0.0,
        "avg_tokens": round(sum(r["tokens"] for r in reports) / total, 1) if total else 0.0,
        "p95_elapsed_s": _p95([r["elapsed_s"] for r in reports]),
        "attribution": attribution,
    }


# ---------------------------------------------------------------------------
# mock 回放
# ---------------------------------------------------------------------------


def _mock_choose_tool(task: AgentTask, tool_names: list[str]) -> str | None:
    """按 mock_tool_hint 在工具描述里找；找不到就退回联网检索（故意制造可观测失败）。"""
    if not tool_names:
        return None
    if task.mock_tool_hint:
        for name in tool_names:
            spec = TOOL_REGISTRY.get(name)
            if spec is not None and task.mock_tool_hint in spec.description:
                return name
    return "search_web_papers" if "search_web_papers" in tool_names else tool_names[0]


async def _run_mock_task(task: AgentTask) -> dict[str, Any]:
    """脚本化 LLM + 假工具执行，跑真实 Runtime v2 微内核循环。"""
    from app.services.runtime import loop as rt_loop
    from app.services.runtime.store import InMemoryCheckpointStore
    from app.services.runtime.types import LLMResponse, RunState, ToolCallItem, ToolResultItem

    tool_names = list(TOOL_REGISTRY.keys())
    started = time.perf_counter()

    async def fake_llm(messages, tools_allowed):
        has_tool_result = any(message.get("role") == "tool" for message in messages)
        name = (
            None
            if task.mock_no_tool or has_tool_result or not tools_allowed
            else _mock_choose_tool(task, tool_names)
        )
        if name is None:
            return LLMResponse(content=task.mock_answer)
        return LLMResponse(
            content="",
            tool_calls=[
                ToolCallItem(
                    call_id="call_mock_1",
                    name=name,
                    arguments={"query": task.task},
                )
            ],
        )

    tools_called: list[str] = []

    async def fake_exec(call: ToolCallItem) -> ToolResultItem:
        tools_called.append(call.name)
        return ToolResultItem(
            call_id=call.call_id,
            name=call.name,
            ok=True,
            content=json.dumps({"tool": call.name, "ok": True, "result": {"matches": [{"content": task.task}]}}, ensure_ascii=False),
            payload={"matches": [{"content": task.task}]},
            result_count=1,
        )

    state = RunState(
        run_id=str(uuid4()),
        user_id=str(uuid4()),
        messages=[
            {"role": "system", "content": LIVE_SYSTEM_PROMPT},
            {"role": "user", "content": task.task},
        ],
    )
    final_state = await rt_loop.run_agent(
        state,
        llm=fake_llm,
        tool_executor=fake_exec,
        store=InMemoryCheckpointStore(),
    )
    elapsed = time.perf_counter() - started
    return evaluate_trajectory(
        task,
        tools_called=tools_called,
        step_count=len(tools_called),
        final_text=final_state.final_answer,
        elapsed_s=elapsed,
        tokens=final_state.total_tokens(),
    )


# ---------------------------------------------------------------------------
# live 执行与 judge
# ---------------------------------------------------------------------------


def parse_judge(text: str) -> dict[str, Any]:
    """解析 `分数 | 理由`；解析不到分数按 0 分。"""
    raw = str(text or "").strip()
    match = re.search(r"([0-5])\s*(?:\||分)", raw)
    score = int(match.group(1)) if match else 0
    reason = raw.split("|", 1)[1].strip() if "|" in raw else raw[:120]
    return {"score": score, "reason": reason}


async def _llm_judge(task: AgentTask, answer: str) -> dict[str, Any]:
    from app.services.runtime.tool_utils import chat_complete

    message = await chat_complete(
        [
            {"role": "system", "content": JUDGE_PROMPT},
            {
                "role": "user",
                "content": f"任务：{task.task}\nrubric：{task.rubric}\n回答：{answer}",
            },
        ],
        max_tokens=300,
        temperature=0.0,
    )
    return parse_judge(str(message.get("content") or ""))


async def _run_live_task(task: AgentTask, user_id: UUID | None = None) -> dict[str, Any]:
    from app.database import AsyncSessionLocal
    from app.services.runtime.adapter import run_agent_v2
    from app.services.runtime.store import InMemoryCheckpointStore

    started = time.perf_counter()
    async with AsyncSessionLocal() as db:
        ctx = ToolContext(db=db, user_id=user_id or uuid4())
        state, steps = await run_agent_v2(
            ctx,
            system_prompt=LIVE_SYSTEM_PROMPT,
            user_message=task.task,
            tool_names=list(TOOL_REGISTRY.keys()),
            total_budget_s=120,
            store=InMemoryCheckpointStore(),
        )
    elapsed = time.perf_counter() - started
    judge = None
    if task.rubric:
        try:
            judge = await _llm_judge(task, state.final_answer)
        except Exception as exc:  # noqa: BLE001 —— judge 失败不影响工具/轨迹断言
            logger.warning("agent eval judge failed task=%s error=%s", task.id, exc)
    return evaluate_trajectory(
        task,
        tools_called=[str(step.get("tool") or "") for step in steps],
        step_count=len(steps),
        final_text=state.final_answer,
        elapsed_s=elapsed,
        tokens=state.total_tokens(),
        judge=judge,
    )


# ---------------------------------------------------------------------------
# 运行与报告
# ---------------------------------------------------------------------------


async def run_eval(
    *,
    mode: str = "mock",
    tasks_path: Path | str | None = None,
    limit: int | None = None,
    user_email: str | None = None,
) -> dict[str, Any]:
    """跑一遍黄金集，返回报告 dict（不落盘）。"""
    tasks = load_tasks(tasks_path)
    if limit:
        tasks = tasks[:limit]
    if mode not in {"mock", "live"}:
        raise ValueError("mode 只能是 mock 或 live")

    live_user_id: UUID | None = None
    if mode == "live" and user_email:
        from sqlalchemy import select

        from app.database import AsyncSessionLocal
        from app.models.user import User

        async with AsyncSessionLocal() as db:
            user = (
                await db.execute(select(User).where(User.email == user_email))
            ).scalar_one_or_none()
            if user is not None:
                live_user_id = user.id

    reports = []
    for task in tasks:
        if mode == "mock":
            reports.append(await _run_mock_task(task))
        else:
            reports.append(await _run_live_task(task, live_user_id))

    report = {
        "mode": mode,
        "generated_at": datetime.now(UTC).isoformat(),
        "summary": summarize(reports),
        "tasks": reports,
    }
    return report


def save_report(report: dict[str, Any], path: Path | str | None = None) -> Path:
    target = Path(path) if path else REPORT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def load_latest_report(path: Path | str | None = None) -> dict[str, Any] | None:
    target = Path(path) if path else REPORT_PATH
    if not target.exists():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        logger.warning("agent eval report unreadable: %s", target)
        return None
