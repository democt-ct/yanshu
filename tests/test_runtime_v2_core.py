"""Tests for Runtime v2 micro-kernel, stateless hooks, checkpoint store, and guardrails."""

from __future__ import annotations

import ast
import asyncio
import json
import pathlib
from typing import Any

import pytest

from app.services.runtime import (
    AgentLensHook,
    ApprovalHook,
    CitationGuardHook,
    ContextOffloadHook,
    HookDecision,
    InMemoryCheckpointStore,
    LLMResponse,
    RunState,
    RunStatus,
    RuntimeEvent,
    RuntimeHook,
    SecurityPolicyHook,
    ToolCallItem,
    ToolResultItem,
    TurnBudgetConfig,
    TurnBudgetHook,
    build_default_hooks,
    build_scenario_pack,
    run_agent,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
RUNTIME_DIR = REPO_ROOT / "app" / "services" / "runtime"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _initial_state(*, prompt: str = "请帮我分析", run_id: str | None = None) -> RunState:
    kwargs: dict[str, Any] = {
        "user_id": "u-1",
        "conversation_id": "c-1",
        "mode_key": "agent",
        "messages": [{"role": "user", "content": prompt}],
    }
    if run_id is not None:
        kwargs["run_id"] = run_id
    return RunState(**kwargs)


# ---------------------------------------------------------------------------
# 1. Minimal loop & 3 checkpoint milestones
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_minimal_loop_direct_answer_and_bookmark_checkpoints():
    store = InMemoryCheckpointStore()
    events: list[RuntimeEvent] = []

    async def llm(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        assert tools_enabled is True
        assert messages[-1]["content"] == "你好"
        return LLMResponse(
            content="你好，这是直接回答。",
            usage={"prompt_tokens": 12, "completion_tokens": 8},
        )

    async def tool_executor(call: ToolCallItem) -> ToolResultItem:
        raise AssertionError(f"Unexpected tool execution: {call.name}")

    state = _initial_state(prompt="你好", run_id="run-direct")
    result = await run_agent(
        state,
        llm=llm,
        tool_executor=tool_executor,
        store=store,
        on_event=events.append,
    )

    assert result.status == RunStatus.COMPLETED
    assert result.final_answer == "你好，这是直接回答。"
    assert result.stopped_reason == "final_answer"
    assert result.round_index == 1
    assert result.total_tokens() == 20

    # Milestone A (after LLM) + Milestone C (completed)
    checkpoints = await store.list_checkpoints("run-direct")
    assert len(checkpoints) == 2
    assert checkpoints[0].last_msg_seq == 2  # user + assistant
    assert checkpoints[1].status == RunStatus.COMPLETED
    assert checkpoints[1].last_msg_seq == 2
    # Bookmark-only: checkpoint does not duplicate messages
    assert not hasattr(checkpoints[0], "messages")

    msgs = await store.list_messages("run-direct")
    assert [m.seq for m in msgs] == [1, 2]
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert [e.type for e in events] == ["round_start", "llm_response", "completed"]


@pytest.mark.asyncio
async def test_minimal_loop_tool_round_exception_containment_and_max_rounds():
    store = InMemoryCheckpointStore()
    llm_calls = 0

    async def llm(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        nonlocal llm_calls
        llm_calls += 1
        if llm_calls == 1:
            return LLMResponse(
                content="",
                tool_calls=[ToolCallItem(call_id="c1", name="echo", arguments={"x": 1})],
            )
        return LLMResponse(
            content="",
            tool_calls=[ToolCallItem(call_id=f"c{llm_calls}", name="echo", arguments={"x": llm_calls})],
        )

    async def failing_tool(call: ToolCallItem) -> ToolResultItem:
        if call.call_id == "c1":
            raise RuntimeError("boom")
        return ToolResultItem(call_id=call.call_id, name=call.name, ok=True, content="ok")

    state = _initial_state(run_id="run-max-rounds")
    res = await run_agent(
        state,
        llm=llm,
        tool_executor=failing_tool,
        store=store,
        max_rounds=2,
    )

    assert res.status == RunStatus.COMPLETED
    assert res.stopped_reason == "max_rounds"
    assert res.round_index == 2
    msgs = await store.list_messages("run-max-rounds")
    tool_msgs = [m for m in msgs if m.role == "tool"]
    assert len(tool_msgs) == 2
    assert "RuntimeError: boom" in tool_msgs[0].payload["content"]
    assert tool_msgs[1].payload["content"] == "ok"


# ---------------------------------------------------------------------------
# 2. before_tool priority ordering & short-circuiting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_before_tool_priority_ordering_and_short_circuit():
    trace: list[str] = []

    class ProbeHook(RuntimeHook):
        def __init__(self, name: str, priority: int, decision: HookDecision | None = None) -> None:
            super().__init__(name=name, priority=priority)
            self._decision = decision or HookDecision.allow()

        async def before_tool(self, state: RunState, call: ToolCallItem) -> HookDecision:
            trace.append(f"{self.priority}:{self.name}")
            return self._decision

    # Case A: Scrambled registration order -> executes 10 -> 20 -> 30
    store = InMemoryCheckpointStore()
    executed: list[str] = []

    async def llm_one_tool(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        if len(messages) == 1:
            return LLMResponse(
                tool_calls=[ToolCallItem(call_id="c1", name="read_document", arguments={})]
            )
        return LLMResponse(content="done")

    async def executor(call: ToolCallItem) -> ToolResultItem:
        executed.append(call.call_id)
        return ToolResultItem(call_id=call.call_id, name=call.name, ok=True, content="ok")

    hooks_ordered = [
        ProbeHook("approval_probe", 30),
        ProbeHook("security_probe", 10),
        ProbeHook("budget_probe", 20),
    ]
    await run_agent(
        _initial_state(run_id="order-1"),
        llm=llm_one_tool,
        tool_executor=executor,
        store=store,
        hooks=hooks_ordered,
    )
    assert trace == ["10:security_probe", "20:budget_probe", "30:approval_probe"]
    assert executed == ["c1"]

    # Case B: Security(10) reject short-circuits Budget(20) and Approval(30)
    trace.clear()
    executed.clear()
    hooks_sec_reject = [
        ProbeHook("approval_probe", 30),
        ProbeHook("budget_probe", 20),
        SecurityPolicyHook(blocked_tools=frozenset({"run_code"})),
    ]

    async def llm_run_code(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        if len(messages) == 1:
            return LLMResponse(
                tool_calls=[ToolCallItem(call_id="c1", name="run_code", arguments={"code": "1+1"})]
            )
        return LLMResponse(content="rejected")

    res_sec = await run_agent(
        _initial_state(run_id="order-2"),
        llm=llm_run_code,
        tool_executor=executor,
        store=store,
        hooks=hooks_sec_reject,
    )
    assert res_sec.status == RunStatus.COMPLETED
    assert trace == []  # 20 and 30 never ran
    assert executed == []

    # Case C: Budget(20) reject short-circuits Approval(30)
    trace.clear()
    budget_hook = TurnBudgetHook(config=TurnBudgetConfig(per_tool_limits={"run_code": 0}))
    hooks_budget_reject = [
        ProbeHook("approval_probe", 30),
        budget_hook,
        SecurityPolicyHook(),
    ]
    res_budget = await run_agent(
        _initial_state(run_id="order-3"),
        llm=llm_run_code,
        tool_executor=executor,
        store=store,
        hooks=hooks_budget_reject,
    )
    assert res_budget.status == RunStatus.COMPLETED
    assert trace == []  # 30 never prompted user for a budget-rejected call
    assert executed == []

    # Case D: Approval(30) pause short-circuits priority 40+
    trace.clear()
    hooks_pause = [
        ProbeHook("post_approval_probe", 40),
        ApprovalHook(approval_tools=frozenset({"run_code"})),
        SecurityPolicyHook(),
    ]
    res_pause = await run_agent(
        _initial_state(run_id="order-4"),
        llm=llm_run_code,
        tool_executor=executor,
        store=store,
        hooks=hooks_pause,
    )
    assert res_pause.status == RunStatus.PAUSED
    assert trace == []


# ---------------------------------------------------------------------------
# 3. TurnBudgetHook statelessness, rules, and clock continuity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_turn_budget_hook_stateless_isolation_and_rules():
    # Single shared TurnBudgetHook instance across two interleaved RunStates
    shared_hook = TurnBudgetHook(
        config=TurnBudgetConfig(
            search_pool=2,
            per_tool_limits={"search_knowledge": 2},
            loop_threshold=3,
            fetch_domain_limit=2,
            no_progress_limit=2,
        )
    )
    state_a = _initial_state(run_id="run-a")
    state_b = _initial_state(run_id="run-b")

    # Run A uses 1 search with positive results
    call_a1 = ToolCallItem(call_id="a1", name="search_knowledge", arguments={"query": "GraphRAG"})
    assert (await shared_hook.before_tool(state_a, call_a1)).action == "continue"
    await shared_hook.after_tool(
        state_a,
        call_a1,
        ToolResultItem(call_id="a1", name="search_knowledge", ok=True, content="hit", result_count=3),
    )

    # Duplicate normalized query with prior > 0 results is rejected and does NOT burn budget
    call_a2 = ToolCallItem(call_id="a2", name="search_knowledge", arguments={"query": " graphrag! "})
    dec_dup = await shared_hook.before_tool(state_a, call_a2)
    assert dec_dup.action == "reject"
    assert "已经搜过" in (dec_dup.reason or "")
    assert state_a.hook_state["turn_budget"]["tool_counts"]["search_knowledge"] == 1
    assert state_a.hook_state["turn_budget"]["searches_used"] == 1
    assert state_a.hook_state["turn_budget"]["denied"] == 1

    # Run B is completely isolated from Run A
    assert "turn_budget" not in state_b.hook_state
    call_b1 = ToolCallItem(call_id="b1", name="search_knowledge", arguments={"query": "GraphRAG"})
    assert (await shared_hook.before_tool(state_b, call_b1)).action == "continue"
    # Zero-result query in Run B CAN be retried
    await shared_hook.after_tool(
        state_b,
        call_b1,
        ToolResultItem(call_id="b1", name="search_knowledge", ok=True, content="empty", result_count=0),
    )
    call_b2 = ToolCallItem(call_id="b2", name="search_knowledge", arguments={"query": "GraphRAG"})
    assert (await shared_hook.before_tool(state_b, call_b2)).action == "continue"

    # Run A hits per-tool limit (2) and search_pool (2) with a different query
    call_a3 = ToolCallItem(call_id="a3", name="search_knowledge", arguments={"query": "RAG 综述"})
    assert (await shared_hook.before_tool(state_a, call_a3)).action == "continue"
    await shared_hook.after_tool(
        state_a,
        call_a3,
        ToolResultItem(call_id="a3", name="search_knowledge", ok=True, content="hit2", result_count=1),
    )
    call_a4 = ToolCallItem(call_id="a4", name="search_web", arguments={"query": "新词"})
    dec_pool = await shared_hook.before_tool(state_a, call_a4)
    assert dec_pool.action == "reject"
    assert "检索次数已用完" in (dec_pool.reason or "")

    # Fetch domain limit (2)
    for idx in range(2):
        f_call = ToolCallItem(
            call_id=f"f{idx}", name="fetch_web_page", arguments={"url": f"https://example.com/{idx}"}
        )
        assert (await shared_hook.before_tool(state_b, f_call)).action == "continue"
        await shared_hook.after_tool(
            state_b, f_call, ToolResultItem(call_id=f"f{idx}", name="fetch_web_page", ok=True, content="ok")
        )
    f_over = ToolCallItem(
        call_id="f2", name="fetch_web_page", arguments={"url": "https://example.com/2"}
    )
    dec_dom = await shared_hook.before_tool(state_b, f_over)
    assert dec_dom.action == "reject"
    assert "同一域名 example.com" in (dec_dom.reason or "")


@pytest.mark.asyncio
async def test_turn_budget_elapsed_clock_excludes_pause_and_survives_restart():
    store = InMemoryCheckpointStore()
    cfg = TurnBudgetConfig(deadline_s=100.0, force_answer_remaining_s=20.0)
    hook_v1 = TurnBudgetHook(config=cfg)
    state = _initial_state(run_id="run-clock")
    state.elapsed_s = 75.0

    # Before force threshold (remaining = 25s > 20s)
    dec1 = await hook_v1.before_llm(state)
    assert dec1.action == "continue"
    assert dec1.force_answer is False

    # Simulate long human pause (e.g. 1000s wall-clock offline) — elapsed_s stays 75s!
    await store.create_run(state)
    await store.append_messages(state.run_id, state.messages)
    state.last_msg_seq = 1
    state.status = RunStatus.PAUSED
    await store.save_checkpoint(state)

    # Simulate process restart: load RunState + instantiate brand new TurnBudgetHook
    del state, hook_v1
    resumed = await store.load_run("run-clock")
    hook_v2 = TurnBudgetHook(config=cfg)
    assert resumed.elapsed_s == 75.0
    dec2 = await hook_v2.before_llm(resumed)
    assert dec2.action == "continue"
    assert dec2.force_answer is False

    # Advance active execution time to 85s (remaining = 15s <= 20s) -> force_answer
    resumed.elapsed_s = 85.0
    dec3 = await hook_v2.before_llm(resumed)
    assert dec3.action == "continue"
    assert dec3.force_answer is True

    # Advance active execution time past deadline (100s) -> stop
    resumed.elapsed_s = 100.0
    dec4 = await hook_v2.before_llm(resumed)
    assert dec4.action == "stop"
    assert dec4.reason == "budget_exceeded"


# ---------------------------------------------------------------------------
# 4. Partial multi-tool completion -> pause -> destroy memory -> resume
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_partial_multi_tool_pause_and_resume_without_rerun():
    store = InMemoryCheckpointStore()
    events: list[RuntimeEvent] = []
    llm_call_count = 0
    tool_calls_log: list[str] = []

    async def llm(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        nonlocal llm_call_count
        llm_call_count += 1
        if llm_call_count == 1:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCallItem(
                        call_id="call_01",
                        name="search_knowledge",
                        arguments={"query": "投标保证金"},
                    ),
                    ToolCallItem(
                        call_id="call_02",
                        name="run_code",
                        arguments={"code": "print(100 * 0.02)"},
                    ),
                ],
                usage={"prompt_tokens": 50, "completion_tokens": 20},
            )
        # Round 2 sees BOTH tool outputs in order without re-running Round 1
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in tool_msgs] == ["call_01", "call_02"]
        return LLMResponse(
            content="核查完成：保证金上限为 2%。",
            usage={"prompt_tokens": 80, "completion_tokens": 15},
        )

    async def executor(call: ToolCallItem) -> ToolResultItem:
        tool_calls_log.append(call.call_id)
        if call.call_id == "call_01":
            return ToolResultItem(
                call_id="call_01",
                name="search_knowledge",
                ok=True,
                content="找到 1 条记录",
                result_count=1,
            )
        return ToolResultItem(
            call_id="call_02",
            name="run_code",
            ok=True,
            content="2.0",
        )

    def make_hooks() -> list[RuntimeHook]:
        return [
            SecurityPolicyHook(),
            TurnBudgetHook(),
            ApprovalHook(approval_tools=frozenset({"run_code"})),
        ]

    state = _initial_state(prompt="核查投标保证金", run_id="run-partial-pause")
    paused_state = await run_agent(
        state,
        llm=llm,
        tool_executor=executor,
        store=store,
        hooks=make_hooks(),
        on_event=events.append,
    )

    assert paused_state.status == RunStatus.PAUSED
    assert paused_state.pause_payload is not None
    assert paused_state.pause_payload["call_id"] == "call_02"
    assert [tc.call_id for tc in paused_state.pending_tool_calls] == ["call_02"]
    assert tool_calls_log == ["call_01"]
    assert llm_call_count == 1
    assert paused_state.hook_state["approval"]["waiting_call_id"] == "call_02"

    # Simulate complete memory loss (container restart)
    del state, paused_state
    await asyncio.sleep(0.01)

    reloaded = await store.load_run("run-partial-pause")
    assert reloaded.status == RunStatus.PAUSED
    assert [tc.call_id for tc in reloaded.pending_tool_calls] == ["call_02"]

    ApprovalHook.apply_decision(reloaded, call_id="call_02", decision="approve")
    final_state = await run_agent(
        reloaded,
        llm=llm,
        tool_executor=executor,
        store=store,
        hooks=make_hooks(),
        on_event=events.append,
    )

    assert final_state.status == RunStatus.COMPLETED
    assert final_state.final_answer == "核查完成：保证金上限为 2%。"
    # call_01 ran once before pause, call_02 ran once after resume; LLM ran twice total
    assert tool_calls_log == ["call_01", "call_02"]
    assert llm_call_count == 2
    assert final_state.pending_tool_calls == []
    assert final_state.total_tokens() == 165


@pytest.mark.asyncio
async def test_partial_multi_tool_pause_reject_on_resume():
    store = InMemoryCheckpointStore()
    tool_calls_log: list[str] = []
    llm_call_count = 0

    async def llm(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        nonlocal llm_call_count
        llm_call_count += 1
        if llm_call_count == 1:
            return LLMResponse(
                tool_calls=[
                    ToolCallItem(call_id="call_01", name="search_knowledge", arguments={"query": "x"}),
                    ToolCallItem(call_id="call_02", name="run_code", arguments={"code": "rm"}),
                ]
            )
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        assert len(tool_msgs) == 2
        assert json.loads(tool_msgs[1]["content"])["rejected"] is True
        return LLMResponse(content="用户拒绝执行代码，已跳过。")

    async def executor(call: ToolCallItem) -> ToolResultItem:
        tool_calls_log.append(call.call_id)
        return ToolResultItem(call_id=call.call_id, name=call.name, ok=True, content="ok", result_count=1)

    hooks = [ApprovalHook(approval_tools=frozenset({"run_code"}))]
    paused = await run_agent(
        _initial_state(run_id="run-reject-resume"),
        llm=llm,
        tool_executor=executor,
        store=store,
        hooks=hooks,
    )
    assert paused.status == RunStatus.PAUSED
    assert tool_calls_log == ["call_01"]

    reloaded = await store.load_run("run-reject-resume")
    ApprovalHook.apply_decision(reloaded, call_id="call_02", decision="reject", reason="禁止执行")
    final_state = await run_agent(
        reloaded,
        llm=llm,
        tool_executor=executor,
        store=store,
        hooks=[ApprovalHook(approval_tools=frozenset({"run_code"}))],
    )
    assert final_state.status == RunStatus.COMPLETED
    assert tool_calls_log == ["call_01"]  # call_02 never executed
    assert llm_call_count == 2


# ---------------------------------------------------------------------------
# 5. Fork & JSON serializability guardrail
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fork_run_and_non_serializable_state_rejected():
    store = InMemoryCheckpointStore()
    state = _initial_state(prompt="原始问题", run_id="run-parent")

    async def llm(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        if any(m["role"] == "tool" for m in messages):
            return LLMResponse(content=f"基于：{messages[0]['content']}")
        return LLMResponse(tool_calls=[ToolCallItem(call_id="c1", name="echo", arguments={"a": 1})])

    async def executor(call: ToolCallItem) -> ToolResultItem:
        return ToolResultItem(call_id=call.call_id, name=call.name, ok=True, content="tool-out")

    await run_agent(state, llm=llm, tool_executor=executor, store=store)
    cps = await store.list_checkpoints("run-parent")
    # R1 LLM (A) + R1 tool (B) + R2 LLM (A) + COMPLETED (C)
    assert len(cps) == 4

    # Fork from step_seq=2 (right after tool completion) with overridden prompt
    forked = await store.fork_run(
        "run-parent",
        from_step_seq=2,
        new_run_id="run-child",
        override_prompt="分叉新问题",
    )
    assert forked.parent_run_id == "run-parent"
    assert forked.forked_from_seq == 2
    assert forked.messages[0]["content"] == "分叉新问题"

    child_done = await run_agent(forked, llm=llm, tool_executor=executor, store=store)
    assert child_done.final_answer == "基于：分叉新问题"

    # Pitfall #2: non-JSON-serializable resource in hook_state fails fast on checkpoint save
    bad_state = _initial_state(run_id="run-bad")
    await store.create_run(bad_state)
    bad_state.hook_state["bad"] = {"queue": asyncio.Queue()}
    with pytest.raises(TypeError, match="JSON-serializable"):
        await store.save_checkpoint(bad_state)


# ---------------------------------------------------------------------------
# 6. Built-in hooks (Offload, CitationGuard, AgentLens) & ScenarioPack
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_builtin_offload_citation_guard_and_agentlens_hooks(tmp_path: pathlib.Path):
    store = InMemoryCheckpointStore()
    llm_rounds = 0

    async def llm(messages: list[dict[str, Any]], tools_enabled: bool) -> LLMResponse:
        nonlocal llm_rounds
        llm_rounds += 1
        if llm_rounds == 1:
            return LLMResponse(
                tool_calls=[
                    ToolCallItem(call_id="c1", name="search_knowledge", arguments={"query": "条款"}),
                    ToolCallItem(call_id="c2", name="read_document", arguments={"doc": "d1"}),
                ]
            )
        if llm_rounds == 2:
            # First answer lacks citation anchor -> CitationGuardHook triggers retry
            return LLMResponse(content="保证金不得超过 2%。")
        return LLMResponse(content="保证金不得超过 2% [doc123#p2#c1]。")

    async def executor(call: ToolCallItem) -> ToolResultItem:
        if call.name == "search_knowledge":
            return ToolResultItem(
                call_id=call.call_id,
                name=call.name,
                ok=True,
                content="命中 1 条",
                result_count=1,
                payload={
                    "matches": [
                        {
                            "citation_anchor": "[doc123#p2#c1]",
                            "score": 0.91,
                            "doc_title": "招标文件",
                        }
                    ]
                },
            )
        return ToolResultItem(
            call_id=call.call_id,
            name=call.name,
            ok=True,
            content="A" * 500,  # exceeds max_chars=100
        )

    def broken_observer(event_name: str, state: RunState, extra: dict[str, Any]) -> None:
        raise RuntimeError("agentlens down")

    hooks = [
        ContextOffloadHook(max_chars=100, head_chars=20, tail_chars=20, offload_dir=tmp_path),
        CitationGuardHook(strict=True, min_score=0.35, max_retries=1),
        AgentLensHook(observer=broken_observer),
    ]
    res = await run_agent(
        _initial_state(run_id="run-builtins"),
        llm=llm,
        tool_executor=executor,
        store=store,
        hooks=hooks,
    )

    assert res.status == RunStatus.COMPLETED
    assert "[doc123#p2#c1]" in res.final_answer
    assert llm_rounds == 3
    offloaded_file = tmp_path / "run-builtins" / "c2.txt"
    assert offloaded_file.is_file()
    assert offloaded_file.read_text(encoding="utf-8") == "A" * 500
    assert res.hook_state["agentlens"]["llm_calls"] == 3
    assert res.hook_state["agentlens"]["tool_calls"] == 2
    assert res.hook_state["citation_guard"]["retries"] == 1


def test_scenario_pack_domain_isolation_and_default_hooks():
    ent = build_scenario_pack("enterprise")
    res = build_scenario_pack("agent")

    assert ent.skill_domain == "enterprise"
    assert res.skill_domain == "research"
    assert "citation_guard" in ent.post_guards
    assert ent.max_rounds == 10
    assert ent.budget_s == 300

    hooks = build_default_hooks(ent)
    priorities = [h.priority for h in hooks]
    assert priorities == sorted(priorities)
    assert [h.name for h in hooks] == [
        "tenant_quota",
        "security_policy",
        "context_compaction",
        "turn_budget",
        "approval",
        "prompt_injection_guard",
        "context_offload",
        "citation_guard",
        "agentlens",
    ]


# ---------------------------------------------------------------------------
# 7. Runtime v2 architecture guardrails
# ---------------------------------------------------------------------------


def test_runtime_kernel_has_no_business_coupling_or_bloat():
    forbidden_terms = (
        "科研",
        "论文",
        "标书",
        "招投标",
        "合同",
        "学生",
        "导师",
        "文献",
        "citation",
        "bidding",
        "contract",
    )
    for filename in ("loop.py", "hooks.py", "types.py", "store.py"):
        src = (RUNTIME_DIR / filename).read_text(encoding="utf-8")
        lowered = src.lower()
        for term in forbidden_terms:
            assert term not in lowered, f"Forbidden domain term {term!r} found in {filename}"

        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app."):
                assert node.module.startswith("app.services.runtime"), (
                    f"{filename} must not import app module {node.module}"
                )

    loop_tree = ast.parse((RUNTIME_DIR / "loop.py").read_text(encoding="utf-8"))
    run_agent_node = next(
        n for n in loop_tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_agent"
    )
    assert run_agent_node.end_lineno is not None
    line_span = run_agent_node.end_lineno - run_agent_node.lineno + 1
    assert line_span <= 120, f"run_agent grew to {line_span} lines (limit 120)"
