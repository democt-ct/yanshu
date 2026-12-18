"""Runtime v2 断点恢复、人工审批回注与 Time-Travel Fork 入口。"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from app.services.runtime.builtin_hooks import ApprovalHook
from app.services.runtime.hooks import RuntimeHook
from app.services.runtime.loop import run_agent
from app.services.runtime.store import CheckpointStore
from app.services.runtime.types import (
    EventSink,
    LLMCaller,
    RunState,
    RunStatus,
    ToolExecutor,
)


def _same_user(owner_id: str, actor_id: str) -> bool:
    try:
        return uuid.UUID(str(owner_id)) == uuid.UUID(str(actor_id))
    except (ValueError, TypeError, AttributeError):
        return str(owner_id) == str(actor_id)


async def submit_approval_and_resume(
    run_id: str,
    *,
    user_id: str,
    call_id: str,
    decision: str,
    reason: str | None = None,
    store: CheckpointStore,
    llm: LLMCaller,
    tool_executor: ToolExecutor,
    hooks: Iterable[RuntimeHook] = (),
    on_event: EventSink | None = None,
    max_rounds: int = 20,
) -> RunState:
    """从存储重建 PAUSED 状态的 RunState，回注人工审批决定并断点续跑。"""
    state = await store.load_run(run_id)
    if not _same_user(state.user_id, user_id):
        raise PermissionError(f"User {user_id!r} cannot resume run {run_id!r}")
    if state.status != RunStatus.PAUSED:
        raise ValueError(f"Run {run_id!r} is not PAUSED (current status: {state.status})")

    waiting_id = state.ensure_hook_bucket("approval").get("waiting_call_id")
    if waiting_id is not None and waiting_id != call_id:
        raise ValueError(
            f"Approval call_id mismatch: expected {waiting_id!r}, got {call_id!r}"
        )

    ApprovalHook.apply_decision(state, call_id=call_id, decision=decision, reason=reason)
    return await run_agent(
        state,
        llm=llm,
        tool_executor=tool_executor,
        store=store,
        hooks=hooks,
        on_event=on_event,
        max_rounds=max_rounds,
    )


async def resume_run(
    run_id: str,
    *,
    user_id: str,
    store: CheckpointStore,
    llm: LLMCaller,
    tool_executor: ToolExecutor,
    hooks: Iterable[RuntimeHook] = (),
    on_event: EventSink | None = None,
    max_rounds: int = 20,
    step_seq: int | None = None,
) -> RunState:
    """校验归属并从最新或指定档位恢复执行。"""
    state = await store.load_run(run_id, step_seq=step_seq)
    if not _same_user(state.user_id, user_id):
        raise PermissionError(f"User {user_id!r} cannot resume run {run_id!r}")
    return await run_agent(
        state,
        llm=llm,
        tool_executor=tool_executor,
        store=store,
        hooks=hooks,
        on_event=on_event,
        max_rounds=max_rounds,
    )


async def fork_and_resume(
    source_run_id: str,
    *,
    user_id: str,
    from_step_seq: int,
    store: CheckpointStore,
    llm: LLMCaller,
    tool_executor: ToolExecutor,
    hooks: Iterable[RuntimeHook] = (),
    override_prompt: str | None = None,
    new_run_id: str | None = None,
    on_event: EventSink | None = None,
    max_rounds: int = 20,
) -> RunState:
    """校验源运行归属，从指定档位分叉新运行并从断点继续执行。"""
    run_rec = await store.get_run(source_run_id)
    if run_rec is None:
        raise KeyError(f"Unknown run_id: {source_run_id}")
    if not _same_user(run_rec.user_id, user_id):
        raise PermissionError(f"User {user_id!r} cannot fork run {source_run_id!r}")

    forked_state = await store.fork_run(
        source_run_id,
        from_step_seq,
        new_run_id=new_run_id,
        override_prompt=override_prompt,
    )
    return await run_agent(
        forked_state,
        llm=llm,
        tool_executor=tool_executor,
        store=store,
        hooks=hooks,
        on_event=on_event,
        max_rounds=max_rounds,
    )
