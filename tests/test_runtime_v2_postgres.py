"""PostgreSQL 三表持久化与真实断点续跑 / Fork 集成测试（Phase B）。"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select

from app.database import AsyncSessionLocal
from app.models.agent_runtime import AgentCheckpoint, AgentRun, AgentRunMessage
from app.models.user import User
from app.services.runtime import (
    ApprovalHook,
    LLMResponse,
    PostgresCheckpointStore,
    RunState,
    RunStatus,
    RuntimeHook,
    SecurityPolicyHook,
    ToolCallItem,
    ToolResultItem,
    TurnBudgetHook,
    fork_and_resume,
    resume_run,
    run_agent,
    submit_approval_and_resume,
)


async def _create_temp_user() -> uuid.UUID:
    uid = uuid.uuid4()
    tag = uid.hex[:10]
    async with AsyncSessionLocal() as db:
        user = User(
            id=uid,
            email=f"runtime_v2_{tag}@example.com",
            username=f"runtime_v2_{tag}",
            hashed_password="not-a-real-password-hash",
            role="user",
            is_active=True,
        )
        db.add(user)
        await db.commit()
    return uid


async def _delete_temp_user(uid: uuid.UUID) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(delete(User).where(User.id == uid))
        await db.commit()


def _make_hooks() -> list[RuntimeHook]:
    return [
        SecurityPolicyHook(),
        TurnBudgetHook(),
        ApprovalHook(approval_tools=frozenset({"run_code"})),
    ]


@pytest.mark.asyncio
async def test_postgres_pause_destroy_memory_approve_and_resume_no_rerun():
    uid = await _create_temp_user()
    run_id = str(uuid.uuid4())
    llm_calls = 0
    executed_calls: list[str] = []

    async def llm(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        nonlocal llm_calls
        llm_calls += 1
        if llm_calls == 1:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCallItem(
                        call_id="call_01",
                        name="search_knowledge",
                        arguments={"query": "履约保函比例"},
                    ),
                    ToolCallItem(
                        call_id="call_02",
                        name="run_code",
                        arguments={"code": "print(500 * 0.1)"},
                    ),
                ],
                usage={"prompt_tokens": 40, "completion_tokens": 18},
            )
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == ["call_01", "call_02"]
        return LLMResponse(
            content="核查完成：履约保函金额为 50.0。",
            usage={"prompt_tokens": 70, "completion_tokens": 12},
        )

    async def executor(call: ToolCallItem) -> ToolResultItem:
        executed_calls.append(call.call_id)
        if call.call_id == "call_01":
            return ToolResultItem(
                call_id="call_01",
                name="search_knowledge",
                ok=True,
                content="命中 1 条：比例 10%",
                result_count=1,
            )
        return ToolResultItem(
            call_id="call_02",
            name="run_code",
            ok=True,
            content="50.0",
        )

    try:
        store_before = PostgresCheckpointStore()
        state = RunState(
            run_id=run_id,
            user_id=str(uid),
            mode_key="enterprise",
            messages=[{"role": "user", "content": "核查履约保函金额"}],
        )
        paused = await run_agent(
            state,
            llm=llm,
            tool_executor=executor,
            store=store_before,
            hooks=_make_hooks(),
        )

        assert paused.status == RunStatus.PAUSED
        assert paused.pause_payload is not None
        assert paused.pause_payload["call_id"] == "call_02"
        assert executed_calls == ["call_01"]
        assert llm_calls == 1

        # 验证三表真实落库状态
        async with AsyncSessionLocal() as db:
            run_row = (
                await db.execute(select(AgentRun).where(AgentRun.id == uuid.UUID(run_id)))
            ).scalar_one()
            msg_rows = (
                await db.execute(
                    select(AgentRunMessage)
                    .where(AgentRunMessage.run_id == uuid.UUID(run_id))
                    .order_by(AgentRunMessage.seq.asc())
                )
            ).scalars().all()
            cp_rows = (
                await db.execute(
                    select(AgentCheckpoint)
                    .where(AgentCheckpoint.run_id == uuid.UUID(run_id))
                    .order_by(AgentCheckpoint.step_seq.asc())
                )
            ).scalars().all()

        assert run_row.status == "PAUSED"
        assert [m.role for m in msg_rows] == ["user", "assistant", "tool"]
        assert len(cp_rows) == 3  # A(LLM) + B(call_01) + C(PAUSED)
        assert cp_rows[-1].status == "PAUSED"
        assert cp_rows[-1].last_msg_seq == 3
        assert [item["call_id"] for item in cp_rows[-1].pending_tool_calls] == ["call_02"]

        # 彻底销毁内存态（模拟容器重启）
        del state, paused, store_before

        store_after = PostgresCheckpointStore()
        resumed = await submit_approval_and_resume(
            run_id,
            user_id=str(uid),
            call_id="call_02",
            decision="approve",
            store=store_after,
            llm=llm,
            tool_executor=executor,
            hooks=_make_hooks(),
        )

        assert resumed.status == RunStatus.COMPLETED
        assert resumed.final_answer == "核查完成：履约保函金额为 50.0。"
        assert executed_calls == ["call_01", "call_02"]  # call_01 仅执行 1 次
        assert llm_calls == 2  # Round 1 LLM 绝不重复调用
        assert resumed.total_tokens() == 140

        async with AsyncSessionLocal() as db:
            final_run = (
                await db.execute(select(AgentRun).where(AgentRun.id == uuid.UUID(run_id)))
            ).scalar_one()
            final_cp = (
                await db.execute(
                    select(AgentCheckpoint)
                    .where(AgentCheckpoint.run_id == uuid.UUID(run_id))
                    .order_by(AgentCheckpoint.step_seq.desc())
                    .limit(1)
                )
            ).scalar_one()
        assert final_run.status == "COMPLETED"
        assert final_cp.final_answer == "核查完成：履约保函金额为 50.0。"
    finally:
        await _delete_temp_user(uid)


@pytest.mark.asyncio
async def test_postgres_pause_reject_on_resume():
    uid = await _create_temp_user()
    run_id = str(uuid.uuid4())
    llm_calls = 0
    executed_calls: list[str] = []

    async def llm(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        nonlocal llm_calls
        llm_calls += 1
        if llm_calls == 1:
            return LLMResponse(
                tool_calls=[
                    ToolCallItem(call_id="call_01", name="search_knowledge", arguments={"query": "a"}),
                    ToolCallItem(call_id="call_02", name="run_code", arguments={"code": "exit()"}),
                ]
            )
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        assert len(tool_msgs) == 2
        assert json.loads(tool_msgs[1]["content"])["rejected"] is True
        return LLMResponse(content="已按要求跳过代码执行。")

    async def executor(call: ToolCallItem) -> ToolResultItem:
        executed_calls.append(call.call_id)
        return ToolResultItem(call_id=call.call_id, name=call.name, ok=True, content="ok", result_count=1)

    try:
        paused = await run_agent(
            RunState(
                run_id=run_id,
                user_id=str(uid),
                messages=[{"role": "user", "content": "测试拒绝续跑"}],
            ),
            llm=llm,
            tool_executor=executor,
            store=PostgresCheckpointStore(),
            hooks=_make_hooks(),
        )
        assert paused.status == RunStatus.PAUSED
        assert executed_calls == ["call_01"]

        del paused
        resumed = await submit_approval_and_resume(
            run_id,
            user_id=str(uid),
            call_id="call_02",
            decision="reject",
            reason="禁止执行脚本",
            store=PostgresCheckpointStore(),
            llm=llm,
            tool_executor=executor,
            hooks=_make_hooks(),
        )
        assert resumed.status == RunStatus.COMPLETED
        assert resumed.final_answer == "已按要求跳过代码执行。"
        assert executed_calls == ["call_01"]
        assert llm_calls == 2
    finally:
        await _delete_temp_user(uid)


@pytest.mark.asyncio
async def test_postgres_multi_tenant_ownership_isolation():
    owner_id = await _create_temp_user()
    other_id = await _create_temp_user()
    run_id = str(uuid.uuid4())

    async def llm(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        return LLMResponse(
            tool_calls=[ToolCallItem(call_id="c_auth", name="run_code", arguments={"code": "1"})]
        )

    async def executor(call: ToolCallItem) -> ToolResultItem:
        raise AssertionError("Should not execute while paused")

    try:
        store = PostgresCheckpointStore()
        paused = await run_agent(
            RunState(
                run_id=run_id,
                user_id=str(owner_id),
                messages=[{"role": "user", "content": "隔离测试"}],
            ),
            llm=llm,
            tool_executor=executor,
            store=store,
            hooks=_make_hooks(),
        )
        assert paused.status == RunStatus.PAUSED

        with pytest.raises(PermissionError):
            await submit_approval_and_resume(
                run_id,
                user_id=str(other_id),
                call_id="c_auth",
                decision="approve",
                store=store,
                llm=llm,
                tool_executor=executor,
                hooks=_make_hooks(),
            )
        with pytest.raises(PermissionError):
            await resume_run(
                run_id,
                user_id=str(other_id),
                store=store,
                llm=llm,
                tool_executor=executor,
            )
        with pytest.raises(PermissionError):
            await fork_and_resume(
                run_id,
                user_id=str(other_id),
                from_step_seq=1,
                store=store,
                llm=llm,
                tool_executor=executor,
            )

        reloaded = await store.load_run(run_id)
        assert reloaded.status == RunStatus.PAUSED
    finally:
        await _delete_temp_user(owner_id)
        await _delete_temp_user(other_id)


@pytest.mark.asyncio
async def test_postgres_fork_and_resume_preserves_parent_and_skips_completed_tools():
    uid = await _create_temp_user()
    parent_id = str(uuid.uuid4())
    child_id = str(uuid.uuid4())
    executed: list[str] = []

    async def llm(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        if any(m["role"] == "tool" for m in messages):
            return LLMResponse(content=f"回答[{messages[0]['content']}]")
        return LLMResponse(
            tool_calls=[ToolCallItem(call_id="c1", name="search_knowledge", arguments={"query": "原词"})]
        )

    async def executor(call: ToolCallItem) -> ToolResultItem:
        executed.append(call.call_id)
        return ToolResultItem(
            call_id=call.call_id,
            name=call.name,
            ok=True,
            content="工具原始证据",
            result_count=1,
        )

    try:
        store = PostgresCheckpointStore()
        parent_done = await run_agent(
            RunState(
                run_id=parent_id,
                user_id=str(uid),
                messages=[{"role": "user", "content": "原始问题"}],
            ),
            llm=llm,
            tool_executor=executor,
            store=store,
        )
        assert parent_done.status == RunStatus.COMPLETED
        assert executed == ["c1"]

        parent_cps_before = await store.list_checkpoints(parent_id)
        parent_msgs_before = await store.list_messages(parent_id)
        # step_seq=2 为 c1 工具执行完毕后的存档（last_msg_seq=3，pending_tool_calls=[]）
        assert len(parent_cps_before) == 4

        child_done = await fork_and_resume(
            parent_id,
            user_id=str(uid),
            from_step_seq=2,
            new_run_id=child_id,
            override_prompt="分叉新问题",
            store=store,
            llm=llm,
            tool_executor=executor,
        )
        assert child_done.status == RunStatus.COMPLETED
        assert child_done.final_answer == "回答[分叉新问题]"
        assert executed == ["c1"]  # 分叉后 c1 绝不重跑

        child_rec = await store.get_run(child_id)
        assert child_rec is not None
        assert child_rec.parent_run_id == parent_id
        assert child_rec.forked_from_seq == 2

        parent_cps_after = await store.list_checkpoints(parent_id)
        parent_msgs_after = await store.list_messages(parent_id)
        assert len(parent_cps_after) == len(parent_cps_before)
        assert len(parent_msgs_after) == len(parent_msgs_before)
    finally:
        await _delete_temp_user(uid)


@pytest.mark.asyncio
async def test_postgres_rejects_non_serializable_hook_state():
    uid = await _create_temp_user()
    run_id = str(uuid.uuid4())
    store = PostgresCheckpointStore()

    try:
        bad_state = RunState(
            run_id=run_id,
            user_id=str(uid),
            messages=[{"role": "user", "content": "不可序列化拦截"}],
        )
        await store.create_run(bad_state)
        bad_state.hook_state["bad"] = {"queue": asyncio.Queue()}

        with pytest.raises(TypeError, match="JSON-serializable"):
            await store.save_checkpoint(bad_state)

        assert await store.list_checkpoints(run_id) == []
    finally:
        await _delete_temp_user(uid)
