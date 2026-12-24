"""Minimal domain-agnostic agent micro-kernel loop with checkpoint milestones."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import Iterable
from typing import Any

from app.services.runtime.hooks import HookChain, RuntimeHook
from app.services.runtime.store import CheckpointStore
from app.services.runtime.types import (
    EventSink,
    LLMCaller,
    RunState,
    RunStatus,
    RuntimeEvent,
    ToolCallItem,
    ToolExecutor,
    ToolResultItem,
)

DEFAULT_READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "search_knowledge",
        "read_document",
        "list_documents",
        "search_web",
        "fetch_web_page",
        "list_artifacts",
        "read_artifact",
        "load_skill",
        "read_skill_file",
    }
)


def _flush_elapsed(state: RunState, seg_start: float) -> float:
    now = time.perf_counter()
    state.elapsed_s += max(0.0, now - seg_start)
    return now


async def _emit(on_event: EventSink | None, state: RunState, event_type: str, data: dict[str, Any] | None = None) -> None:
    if on_event is None:
        return
    event = RuntimeEvent(
        type=event_type,
        data=data or {},
        run_id=state.run_id,
        step_seq=state.step_seq,
        round_index=state.round_index,
    )
    res = on_event(event)
    if inspect.isawaitable(res):
        await res


async def _append_msg(state: RunState, store: CheckpointStore, msg: dict[str, Any]) -> None:
    state.messages.append(msg)
    records = await store.append_messages(state.run_id, [msg])
    if records:
        state.last_msg_seq = records[-1].seq


async def _safe_exec_tool(tool_executor: ToolExecutor, call: ToolCallItem) -> ToolResultItem:
    try:
        return await tool_executor(call)
    except Exception as exc:  # noqa: BLE001
        err_msg = f"{type(exc).__name__}: {exc}"
        payload = {"ok": False, "error": err_msg}
        return ToolResultItem(
            call_id=call.call_id,
            name=call.name,
            ok=False,
            content=json.dumps(payload, ensure_ascii=False),
            payload=payload,
            error=err_msg,
        )


async def _pause_run(
    state: RunState,
    store: CheckpointStore,
    on_event: EventSink | None,
    payload: dict[str, Any] | None,
) -> RunState:
    state.status = RunStatus.PAUSED
    state.pause_payload = dict(payload) if payload is not None else {}
    await store.save_checkpoint(state)
    await _emit(on_event, state, "paused", dict(state.pause_payload))
    return state


async def _finish_run(
    state: RunState,
    store: CheckpointStore,
    on_event: EventSink | None,
    *,
    status: RunStatus,
    reason: str,
    answer: str = "",
) -> RunState:
    state.status = status
    state.stopped_reason = reason
    if answer:
        state.final_answer = answer
    await store.save_checkpoint(state)
    event_type = "completed" if status == RunStatus.COMPLETED else "stopped"
    await _emit(on_event, state, event_type, {"reason": reason, "final_answer": state.final_answer})
    return state


async def _drain_pending_tools(
    state: RunState,
    *,
    chain: HookChain,
    tool_executor: ToolExecutor,
    store: CheckpointStore,
    on_event: EventSink | None,
    seg_start: float,
    read_only_tools: frozenset[str] = DEFAULT_READ_ONLY_TOOLS,
    max_parallel_tools: int = 4,
) -> tuple[str, float, dict[str, Any] | None, str]:
    notices: list[str] = []
    parallel_limit = max(1, int(max_parallel_tools))
    while state.pending_tool_calls:
        # 统计头部连续属于只读集合的工具调用数量
        ro_count = 0
        for pending in state.pending_tool_calls:
            if pending.name in read_only_tools:
                ro_count += 1
            else:
                break

        if ro_count >= 2 and parallel_limit > 1:
            batch_calls = list(state.pending_tool_calls[:ro_count])
            staged: list[tuple[str, ToolCallItem, Any]] = []
            halted: tuple[str, dict[str, Any] | None, str] | None = None
            seg_start = _flush_elapsed(state, seg_start)

            # 1) 按原始顺序依次执行 before_tool Hook（保持预算/白名单/死循环记账确定性）
            for call in batch_calls:
                dec = await chain.run_before_tool(state, call)
                if dec.model_notice:
                    notices.append(dec.model_notice)
                if dec.action == "pause":
                    halted = ("pause", dec.payload, dec.reason or "paused")
                    break
                if dec.action == "stop":
                    halted = ("stop", None, dec.reason or "stopped")
                    break
                if dec.action == "reject":
                    staged.append(("reject", call, dec))
                else:
                    staged.append(("run", call, dec))

            # 2) 对通过 before_tool 的只读调用并发执行（Semaphore 限流）
            run_indices = [i for i, (kind, _, _) in enumerate(staged) if kind == "run"]
            results_by_idx: dict[int, ToolResultItem] = {}
            if run_indices:
                sem = asyncio.Semaphore(parallel_limit)

                async def _exec_one(
                    idx: int,
                    c: ToolCallItem,
                    _sem: asyncio.Semaphore = sem,
                ) -> tuple[int, ToolResultItem]:
                    async with _sem:
                        await _emit(
                            on_event,
                            state,
                            "tool_start",
                            {"call_id": c.call_id, "name": c.name, "arguments": c.arguments},
                        )
                        return idx, await _safe_exec_tool(tool_executor, c)

                pairs = await asyncio.gather(
                    *(_exec_one(i, staged[i][1]) for i in run_indices)
                )
                for idx, res in pairs:
                    results_by_idx[idx] = res
                seg_start = _flush_elapsed(state, seg_start)

            # 3) 严格按原始顺序执行 after_tool、追加消息并落盘 Checkpoint
            for i, (kind, call, dec) in enumerate(staged):
                if kind == "reject":
                    reason = dec.reason or "tool call rejected"
                    await _append_msg(
                        state,
                        store,
                        {
                            "role": "tool",
                            "tool_call_id": call.call_id,
                            "name": call.name,
                            "content": json.dumps(
                                {"ok": False, "rejected": True, "reason": reason},
                                ensure_ascii=False,
                            ),
                        },
                    )
                    state.pending_tool_calls.pop(0)
                    await store.save_checkpoint(state)
                    await _emit(
                        on_event,
                        state,
                        "tool_rejected",
                        {
                            "call_id": call.call_id,
                            "name": call.name,
                            "reason": reason,
                            "user_notice": dec.user_notice,
                        },
                    )
                    continue

                result = results_by_idx[i]
                after_dec = await chain.run_after_tool(state, call, result)
                if after_dec.model_notice:
                    notices.append(after_dec.model_notice)
                await _append_msg(state, store, result.to_message())
                state.pending_tool_calls.pop(0)
                await store.save_checkpoint(state)
                await _emit(
                    on_event,
                    state,
                    "tool_result",
                    {
                        "call_id": call.call_id,
                        "name": call.name,
                        "ok": result.ok,
                        "user_notice": after_dec.user_notice,
                    },
                )
                if after_dec.action == "pause":
                    return "pause", seg_start, after_dec.payload, after_dec.reason or "paused"
                if after_dec.action == "stop":
                    return "stop", seg_start, None, after_dec.reason or "stopped"

            if halted is not None:
                return halted[0], seg_start, halted[1], halted[2]
            continue

        # 非只读或单条调用：严格串行执行
        call = state.pending_tool_calls[0]
        seg_start = _flush_elapsed(state, seg_start)
        dec = await chain.run_before_tool(state, call)
        if dec.model_notice:
            notices.append(dec.model_notice)
        if dec.action == "pause":
            return "pause", seg_start, dec.payload, dec.reason or "paused"
        if dec.action == "stop":
            return "stop", seg_start, None, dec.reason or "stopped"
        if dec.action == "reject":
            reason = dec.reason or "tool call rejected"
            await _append_msg(
                state,
                store,
                {"role": "tool", "tool_call_id": call.call_id, "name": call.name, "content": json.dumps({"ok": False, "rejected": True, "reason": reason}, ensure_ascii=False)},
            )
            state.pending_tool_calls.pop(0)
            await store.save_checkpoint(state)
            await _emit(on_event, state, "tool_rejected", {"call_id": call.call_id, "name": call.name, "reason": reason, "user_notice": dec.user_notice})
            continue
        await _emit(on_event, state, "tool_start", {"call_id": call.call_id, "name": call.name, "arguments": call.arguments})
        result = await _safe_exec_tool(tool_executor, call)
        seg_start = _flush_elapsed(state, seg_start)
        after_dec = await chain.run_after_tool(state, call, result)
        if after_dec.model_notice:
            notices.append(after_dec.model_notice)
        await _append_msg(state, store, result.to_message())
        state.pending_tool_calls.pop(0)
        await store.save_checkpoint(state)
        await _emit(on_event, state, "tool_result", {"call_id": call.call_id, "name": call.name, "ok": result.ok, "user_notice": after_dec.user_notice})
        if after_dec.action == "pause":
            return "pause", seg_start, after_dec.payload, after_dec.reason or "paused"
        if after_dec.action == "stop":
            return "stop", seg_start, None, after_dec.reason or "stopped"
    for notice in notices:
        await _append_msg(state, store, {"role": "system", "content": notice})
    return "ok", seg_start, None, ""


async def run_agent(
    state: RunState,
    *,
    llm: LLMCaller,
    tool_executor: ToolExecutor,
    store: CheckpointStore,
    hooks: Iterable[RuntimeHook] = (),
    on_event: EventSink | None = None,
    max_rounds: int = 20,
    read_only_tools: Iterable[str] | None = None,
    max_parallel_tools: int = 4,
) -> RunState:
    """Execute the minimal agent loop until completion, pause, or stop."""
    await store.create_run(state)
    if state.last_msg_seq < len(state.messages):
        recs = await store.append_messages(state.run_id, state.messages[state.last_msg_seq :])
        if recs:
            state.last_msg_seq = recs[-1].seq
    state.status, state.pause_payload = RunStatus.RUNNING, None
    ro_tools = frozenset(read_only_tools) if read_only_tools is not None else DEFAULT_READ_ONLY_TOOLS
    chain, seg_start = HookChain(hooks), time.perf_counter()

    while True:
        if state.pending_tool_calls:
            outcome, seg_start, payload, reason = await _drain_pending_tools(
                state,
                chain=chain,
                tool_executor=tool_executor,
                store=store,
                on_event=on_event,
                seg_start=seg_start,
                read_only_tools=ro_tools,
                max_parallel_tools=max_parallel_tools,
            )
            if outcome == "pause":
                return await _pause_run(state, store, on_event, payload)
            if outcome == "stop":
                return await _finish_run(state, store, on_event, status=RunStatus.COMPLETED, reason=reason)
            continue

        if state.round_index >= max_rounds:
            _flush_elapsed(state, seg_start)
            return await _finish_run(state, store, on_event, status=RunStatus.COMPLETED, reason="max_rounds")

        state.round_index += 1
        await _emit(on_event, state, "round_start", {"round_index": state.round_index})
        seg_start = _flush_elapsed(state, seg_start)
        pre_dec = await chain.run_before_llm(state)
        if pre_dec.force_answer:
            state.force_answer = True
        if pre_dec.model_notice:
            await _append_msg(state, store, {"role": "system", "content": pre_dec.model_notice})
        if pre_dec.action == "pause":
            return await _pause_run(state, store, on_event, pre_dec.payload)
        if pre_dec.action == "stop":
            return await _finish_run(state, store, on_event, status=RunStatus.COMPLETED, reason=pre_dec.reason or "stopped")

        override_msgs = (pre_dec.payload or {}).get("messages")
        if isinstance(override_msgs, list) and override_msgs:
            llm_messages = list(override_msgs)
            if pre_dec.model_notice:
                llm_messages.append({"role": "system", "content": pre_dec.model_notice})
        else:
            llm_messages = list(state.messages)

        try:
            response = await llm(llm_messages, not state.force_answer)
        except Exception as exc:  # noqa: BLE001
            _flush_elapsed(state, seg_start)
            return await _finish_run(state, store, on_event, status=RunStatus.FAILED, reason=f"llm_error:{type(exc).__name__}")

        state.add_usage(response.usage)
        await _append_msg(state, store, response.to_assistant_message())
        state.pending_tool_calls = list(response.tool_calls)
        seg_start = _flush_elapsed(state, seg_start)
        post_dec = await chain.run_after_llm(state, response)
        if post_dec.force_answer:
            state.force_answer = True
        if post_dec.model_notice and (not state.pending_tool_calls or post_dec.action == "stop"):
            await _append_msg(state, store, {"role": "system", "content": post_dec.model_notice})
        await store.save_checkpoint(state)
        await _emit(on_event, state, "llm_response", {"content": response.content, "tool_calls": len(state.pending_tool_calls)})
        if post_dec.action == "stop":
            return await _finish_run(state, store, on_event, status=RunStatus.COMPLETED, reason=post_dec.reason or "stopped")
        if post_dec.action == "pause":
            return await _pause_run(state, store, on_event, post_dec.payload)
        if state.pending_tool_calls:
            continue

        finish_dec = await chain.run_before_finish(state, response.content)
        if finish_dec.action == "retry":
            await _append_msg(state, store, {"role": "user", "content": finish_dec.model_notice or "请补充修正后重新作答。"})
            continue
        if finish_dec.action == "pause":
            return await _pause_run(state, store, on_event, finish_dec.payload)
        if finish_dec.action == "stop":
            return await _finish_run(state, store, on_event, status=RunStatus.COMPLETED, reason=finish_dec.reason or "stopped")
        final_text = str((finish_dec.payload or {}).get("answer", response.content))
        return await _finish_run(state, store, on_event, status=RunStatus.COMPLETED, reason=finish_dec.reason or "final_answer", answer=final_text)
