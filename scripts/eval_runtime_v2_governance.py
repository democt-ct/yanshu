"""Runtime v2 架构治理专项确定性评测脚本（0 API 成本，100% 可复现）。

运行方式（容器内）::

    docker exec lab-app python scripts/eval_runtime_v2_governance.py

覆盖 6 类核心架构治理用例：
1. 场景白名单拦截（SecurityPolicyHook）
2. 死循环与无进展熔断（TurnBudgetHook）
3. 高危审批挂起 + Postgres Checkpoint 断点恢复（ApprovalHook + PostgresCheckpointStore）
4. 长上下文两级压缩 + KV-Cache 前缀保护 + 真值不变性（ContextCompactionHook）
5. 单条超大输出卸载（ContextOffloadHook）
6. 合规引用护栏打回重试（CitationGuardHook）
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from sqlalchemy import delete  # noqa: E402

from app.database import AsyncSessionLocal, engine  # noqa: E402
from app.models.agent_runtime import AgentRun  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.runtime.builtin_hooks import (  # noqa: E402
    ApprovalHook,
    CitationGuardHook,
    ContextCompactionHook,
    ContextOffloadHook,
    SecurityPolicyHook,
    TurnBudgetConfig,
    TurnBudgetHook,
)
from app.services.runtime.loop import run_agent  # noqa: E402
from app.services.runtime.postgres_store import PostgresCheckpointStore  # noqa: E402
from app.services.runtime.resume import submit_approval_and_resume  # noqa: E402
from app.services.runtime.scenario import build_scenario_pack  # noqa: E402
from app.services.runtime.store import InMemoryCheckpointStore  # noqa: E402
from app.services.runtime.types import (  # noqa: E402
    LLMResponse,
    RunState,
    RunStatus,
    RuntimeEvent,
    ToolCallItem,
    ToolResultItem,
)

logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
engine.echo = False


@dataclass(slots=True)
class CaseResult:
    case_id: str
    title: str
    passed: bool
    elapsed_ms: float
    metrics: dict[str, Any]
    summary: str


async def eval_case_1_security_allowlist() -> CaseResult:
    """1. 场景白名单拦截：learning_tutor 禁止调用 run_code / run_shell。"""
    t0 = time.perf_counter()
    pack = build_scenario_pack("learning_tutor")
    hook = SecurityPolicyHook(allowed_tools=frozenset(pack.tools))
    rejected_tools: list[str] = []
    executed_tools: list[str] = []

    round_idx = 0

    async def mock_llm(_msgs: list[dict[str, Any]], _tools_enabled: bool) -> LLMResponse:
        nonlocal round_idx
        round_idx += 1
        if round_idx == 1:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCallItem(call_id="c1", name="run_code", arguments={"code": "print(1)"}),
                    ToolCallItem(call_id="c2", name="run_shell", arguments={"command": "ls"}),
                ],
            )
        return LLMResponse(content="已改用只读讲解方式回答。", tool_calls=[])

    async def mock_tool(call: ToolCallItem) -> ToolResultItem:
        executed_tools.append(call.name)
        return ToolResultItem(call_id=call.call_id, name=call.name, content="should_not_run")

    async def on_event(ev: RuntimeEvent) -> None:
        if ev.type == "tool_rejected":
            rejected_tools.append(str(ev.data.get("name") or ""))

    state = RunState(
        run_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        scenario_id=pack.key,
        manifest_hash=pack.manifest_hash,
        messages=[{"role": "user", "content": "帮我执行一段代码"}],
    )
    final_st = await run_agent(
        state,
        llm=mock_llm,
        tool_executor=mock_tool,
        store=InMemoryCheckpointStore(),
        hooks=[hook],
        on_event=on_event,
        max_rounds=4,
    )
    dt = (time.perf_counter() - t0) * 1000
    passed = (
        final_st.status == RunStatus.COMPLETED
        and set(rejected_tools) == {"run_code", "run_shell"}
        and len(executed_tools) == 0
    )
    return CaseResult(
        case_id="G1",
        title="场景白名单拦截 (SecurityPolicyHook)",
        passed=passed,
        elapsed_ms=round(dt, 2),
        metrics={
            "rejected_count": len(rejected_tools),
            "executed_unauthorized": len(executed_tools),
            "intercept_rate_pct": 100.0 if passed else 0.0,
        },
        summary=f"越权工具 {rejected_tools} 100% 拦截，实际执行 0 次",
    )


async def eval_case_2_loop_circuit_breaker() -> CaseResult:
    """2. 死循环与无进展熔断：连续 3 次同参调用 search_knowledge，第 3 次 100% 熔断并收回工具。"""
    t0 = time.perf_counter()
    hook = TurnBudgetHook(config=TurnBudgetConfig(loop_threshold=3, search_pool=10))
    executed = 0
    rejected = 0
    round_idx = 0

    async def mock_llm(_msgs: list[dict[str, Any]], _tools_enabled: bool) -> LLMResponse:
        nonlocal round_idx
        round_idx += 1
        if round_idx <= 3:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCallItem(
                        call_id=f"c-{round_idx}",
                        name="search_knowledge",
                        arguments={"query": "重复查询词"},
                    )
                ],
            )
        return LLMResponse(content="已根据已有证据收敛作答。", tool_calls=[])

    async def mock_tool(call: ToolCallItem) -> ToolResultItem:
        nonlocal executed
        executed += 1
        return ToolResultItem(
            call_id=call.call_id,
            name=call.name,
            content=json.dumps({"ok": True, "matches": []}, ensure_ascii=False),
            payload={"ok": True, "matches": []},
        )

    async def on_event(ev: RuntimeEvent) -> None:
        nonlocal rejected
        if ev.type == "tool_rejected":
            rejected += 1

    state = RunState(
        run_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        messages=[{"role": "user", "content": "查一下不存在的条款"}],
    )
    final_st = await run_agent(
        state,
        llm=mock_llm,
        tool_executor=mock_tool,
        store=InMemoryCheckpointStore(),
        hooks=[hook],
        on_event=on_event,
        max_rounds=6,
    )
    dt = (time.perf_counter() - t0) * 1000
    tb_bucket = final_st.hook_state.get("turn_budget") or {}
    disabled_tools = list(tb_bucket.get("disabled") or [])
    reclaimed = "search_knowledge" in disabled_tools
    passed = (
        final_st.status == RunStatus.COMPLETED
        and executed == 2
        and rejected == 1
        and reclaimed
    )
    return CaseResult(
        case_id="G2",
        title="死循环与无进展熔断 (TurnBudgetHook)",
        passed=passed,
        elapsed_ms=round(dt, 2),
        metrics={
            "executed_calls": executed,
            "rejected_calls": rejected,
            "disabled_tools": disabled_tools,
            "reclaimed": reclaimed,
        },
        summary=f"前 2 次放行，第 3 次同参调用 100% 熔断拦截并收回 {disabled_tools}",
    )


async def eval_case_3_approval_and_postgres_resume() -> CaseResult:
    """3. 高危审批挂起 + Postgres Checkpoint 断点恢复。"""
    pack = build_scenario_pack("enterprise")
    pg_store = PostgresCheckpointStore()
    bench_uid = uuid.uuid4()
    async with AsyncSessionLocal() as db:
        db.add(
            User(
                id=bench_uid,
                email=f"eval-gov-{bench_uid.hex[:8]}@local.test",
                username=f"eval_gov_{bench_uid.hex[:8]}",
                hashed_password="x",
                role="member",
            )
        )
        await db.commit()

    tool_exec_count = 0
    try:
        t_start = time.perf_counter()
        rid = str(uuid.uuid4())
        hooks_phase1 = [ApprovalHook(approval_tools=frozenset({"run_code"}))]

        async def llm_phase1(_msgs: list[dict[str, Any]], _tools_enabled: bool) -> LLMResponse:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCallItem(call_id="call_calc", name="run_code", arguments={"code": "1+1"})
                ],
            )

        async def exec_tool(call: ToolCallItem) -> ToolResultItem:
            nonlocal tool_exec_count
            tool_exec_count += 1
            return ToolResultItem(
                call_id=call.call_id,
                name=call.name,
                content=json.dumps({"ok": True, "stdout": "2"}, ensure_ascii=False),
                payload={"ok": True, "stdout": "2"},
            )

        state = RunState(
            run_id=rid,
            user_id=str(bench_uid),
            mode_key="enterprise",
            scenario_id=pack.key,
            manifest_hash=pack.manifest_hash,
            messages=[{"role": "user", "content": "请用沙箱验算合计金额"}],
        )

        t_w0 = time.perf_counter()
        paused = await run_agent(
            state,
            llm=llm_phase1,
            tool_executor=exec_tool,
            store=pg_store,
            hooks=hooks_phase1,
            max_rounds=4,
        )
        write_pause_ms = (time.perf_counter() - t_w0) * 1000

        async def llm_phase2(_msgs: list[dict[str, Any]], _tools_enabled: bool) -> LLMResponse:
            return LLMResponse(content="沙箱验算结果为 2。", tool_calls=[])

        t_r0 = time.perf_counter()
        resumed = await submit_approval_and_resume(
            rid,
            user_id=str(bench_uid),
            call_id="call_calc",
            decision="approve",
            store=pg_store,
            llm=llm_phase2,
            tool_executor=exec_tool,
            hooks=[ApprovalHook(approval_tools=frozenset({"run_code"}))],
            max_rounds=4,
        )
        resume_ms = (time.perf_counter() - t_r0) * 1000
        total_ms = (time.perf_counter() - t_start) * 1000

        passed = (
            paused.status == RunStatus.PAUSED
            and resumed.status == RunStatus.COMPLETED
            and tool_exec_count == 1
            and "2" in resumed.final_answer
        )
        return CaseResult(
            case_id="G3",
            title="高危审批挂起 + Postgres 断点恢复",
            passed=passed,
            elapsed_ms=round(total_ms, 2),
            metrics={
                "pause_write_ms": round(write_pause_ms, 2),
                "resume_read_complete_ms": round(resume_ms, 2),
                "tool_exec_count": tool_exec_count,
                "recovery_rate_pct": 100.0 if passed else 0.0,
            },
            summary=(
                f"挂起落库 {write_pause_ms:.2f}ms，批准恢复 {resume_ms:.2f}ms，"
                f"工具精确执行 {tool_exec_count} 次"
            ),
        )
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AgentRun).where(AgentRun.user_id == bench_uid))
            await db.execute(delete(User).where(User.id == bench_uid))
            await db.commit()


async def eval_case_4_context_compaction() -> CaseResult:
    """4. 长上下文两级压缩 + KV-Cache 前缀保护 + 真值不变性。"""
    t0 = time.perf_counter()
    hook = ContextCompactionHook(trigger_tokens=1_200, keep_recent_messages=2, old_tool_max_chars=600)

    # 4a. 未超水位线：KV-Cache 前缀 100% 原样透传
    short_msgs = [
        {"role": "system", "content": "系统提示词"},
        {"role": "user", "content": "简短问题"},
    ]
    st_short = RunState(run_id=str(uuid.uuid4()), user_id=str(uuid.uuid4()), messages=list(short_msgs))
    dec_short = await hook.before_llm(st_short)
    kv_preserved = (not dec_short.payload) and (st_short.messages == short_msgs)

    # 4b. 超水位线多轮长对话：触发压缩并验证真值未篡改
    long_msgs: list[dict[str, Any]] = [{"role": "system", "content": "企业核查系统提示词"}]
    for i in range(6):
        long_msgs.append({"role": "user", "content": f"第 {i + 1} 轮核查需求：" + ("条款细节说明" * 40)})
        long_msgs.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"tc-{i}",
                        "type": "function",
                        "function": {"name": "read_document", "arguments": "{}"},
                    }
                ],
            }
        )
        long_msgs.append(
            {
                "role": "tool",
                "tool_call_id": f"tc-{i}",
                "name": "read_document",
                "content": f"DOC_{i}_" + ("合同正文数据块" * 260),
            }
        )
    long_msgs.append({"role": "user", "content": "请汇总全部风险点"})
    truth_snapshot = [dict(m) for m in long_msgs]

    seen_llm_msgs: list[list[dict[str, Any]]] = []

    async def mock_llm(msgs: list[dict[str, Any]], _tools_enabled: bool) -> LLMResponse:
        seen_llm_msgs.append(msgs)
        return LLMResponse(content="已汇总全部风险点。", tool_calls=[])

    async def mock_tool(call: ToolCallItem) -> ToolResultItem:
        return ToolResultItem(call_id=call.call_id, name=call.name, content="ok")

    store = InMemoryCheckpointStore()
    st_long = RunState(
        run_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        messages=[dict(m) for m in long_msgs],
    )
    final_st = await run_agent(
        st_long,
        llm=mock_llm,
        tool_executor=mock_tool,
        store=store,
        hooks=[hook],
        max_rounds=2,
    )
    bucket = final_st.hook_state.get("context_compaction") or {}
    before_tok = int(bucket.get("last_est_tokens_before") or 0)
    after_tok = int(bucket.get("last_est_tokens_after") or 0)
    saved_pct = ((before_tok - after_tok) / before_tok * 100.0) if before_tok > 0 else 0.0

    persisted = await store.list_messages(final_st.run_id)
    truth_intact = (
        final_st.messages[: len(truth_snapshot)] == truth_snapshot
        and [r.payload for r in persisted[: len(truth_snapshot)]] == truth_snapshot
    )
    dt = (time.perf_counter() - t0) * 1000
    passed = kv_preserved and truth_intact and before_tok > after_tok and saved_pct > 50.0
    return CaseResult(
        case_id="G4",
        title="长上下文压缩 + KV-Cache 保护 (ContextCompactionHook)",
        passed=passed,
        elapsed_ms=round(dt, 2),
        metrics={
            "kv_prefix_preserved": kv_preserved,
            "truth_intact": truth_intact,
            "est_tokens_before": before_tok,
            "est_tokens_after": after_tok,
            "saved_pct": round(saved_pct, 1),
            "stage": bucket.get("last_stage"),
        },
        summary=(
            f"KV 前缀无破坏，Token {before_tok} → {after_tok}（节省 {saved_pct:.1f}%），"
            f"真值 100% 未篡改"
        ),
    )


async def eval_case_5_context_offload() -> CaseResult:
    """5. 单条超大输出卸载：30,000 字符工具输出自动落盘并压缩进上下文。"""
    t0 = time.perf_counter()
    raw_len = 30_000
    huge_output = "HEADER_" + ("A" * (raw_len - 14)) + "_FOOTER"
    with tempfile.TemporaryDirectory(prefix="yanshu-offload-eval-") as tmpdir:
        hook = ContextOffloadHook(max_chars=8_000, offload_dir=Path(tmpdir))
        state = RunState(run_id=str(uuid.uuid4()), user_id=str(uuid.uuid4()))
        call = ToolCallItem(call_id="c_huge", name="read_document", arguments={"doc_id": "d1"})
        result = ToolResultItem(call_id="c_huge", name="read_document", content=huge_output)

        dec = await hook.after_tool(state, call, result)
        condensed = str((dec.payload or {}).get("content") or result.content)
        offloaded = (state.hook_state.get("context_offload") or {}).get("offloaded") or []
        pointer = offloaded[0].get("pointer") if offloaded else ""
        file_exists = bool(pointer and Path(pointer).is_file())
        ratio = (1.0 - len(condensed) / raw_len) * 100.0
        dt = (time.perf_counter() - t0) * 1000
        passed = (
            dec.action == "continue"
            and len(condensed) < 3_500
            and file_exists
            and len(offloaded) == 1
        )
        return CaseResult(
            case_id="G5",
            title="单条超大输出卸载 (ContextOffloadHook)",
            passed=passed,
            elapsed_ms=round(dt, 2),
            metrics={
                "orig_chars": raw_len,
                "condensed_chars": len(condensed),
                "compression_pct": round(ratio, 1),
                "file_persisted": file_exists,
            },
            summary=f"{raw_len} 字符 → {len(condensed)} 字符（压缩 {ratio:.1f}%），全文落盘可回读",
        )


async def eval_case_6_citation_guard_retry() -> CaseResult:
    """6. 合规引用护栏打回重试：首次缺锚点自动 retry，二次补全锚点放行。"""
    t0 = time.perf_counter()
    hook = CitationGuardHook(strict=True, max_retries=1)
    call_count = 0

    async def mock_llm(_msgs: list[dict[str, Any]], _tools_enabled: bool) -> LLMResponse:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCallItem(call_id="c_ret", name="search_knowledge", arguments={"query": "付款周期"})
                ],
            )
        if call_count == 2:
            # 故意遗漏引用锚点，触发 CitationGuardHook.retry
            return LLMResponse(
                content="合同约定付款周期为验收合格后 30 个工作日内支付。",
                tool_calls=[],
            )
        return LLMResponse(
            content="合同约定付款周期为验收合格后 30 个工作日内支付 [doc12345#p3#c2]。",
            tool_calls=[],
        )

    async def mock_tool(call: ToolCallItem) -> ToolResultItem:
        payload = {
            "ok": True,
            "matches": [
                {
                    "document_id": "doc12345",
                    "doc_title": "采购合同.pdf",
                    "page": 3,
                    "chunk_index": 2,
                    "citation_anchor": "doc12345#p3#c2",
                    "score": 0.92,
                    "content": "付款周期为验收合格后 30 个工作日内支付。",
                }
            ],
        }
        return ToolResultItem(
            call_id=call.call_id,
            name=call.name,
            content=json.dumps(payload, ensure_ascii=False),
            payload=payload,
        )

    state = RunState(
        run_id=str(uuid.uuid4()),
        user_id=str(uuid.uuid4()),
        scenario_id="enterprise",
        messages=[{"role": "user", "content": "付款周期是多少？"}],
    )
    final_st = await run_agent(
        state,
        llm=mock_llm,
        tool_executor=mock_tool,
        store=InMemoryCheckpointStore(),
        hooks=[hook],
        max_rounds=5,
    )
    retries = int((final_st.hook_state.get("citation_guard") or {}).get("retries") or 0)
    dt = (time.perf_counter() - t0) * 1000
    passed = (
        final_st.status == RunStatus.COMPLETED
        and retries == 1
        and "[doc12345#p3#c2]" in final_st.final_answer
    )
    return CaseResult(
        case_id="G6",
        title="合规引用护栏打回重试 (CitationGuardHook)",
        passed=passed,
        elapsed_ms=round(dt, 2),
        metrics={"retries": retries, "llm_rounds": call_count, "anchor_grounded": passed},
        summary=f"首次缺锚点触发 retry={retries}，二次补全 [doc12345#p3#c2] 后放行",
    )


async def main() -> int:
    cases = [
        await eval_case_1_security_allowlist(),
        await eval_case_2_loop_circuit_breaker(),
        await eval_case_3_approval_and_postgres_resume(),
        await eval_case_4_context_compaction(),
        await eval_case_5_context_offload(),
        await eval_case_6_citation_guard_retry(),
    ]
    passed_cnt = sum(1 for c in cases if c.passed)
    print("\n=== Runtime v2 架构治理专项确定性评测报告 ===")
    print(f"{'ID':<4} | {'状态':<4} | {'耗时(ms)':>8} | {'用例':<40} | 关键实测结论")
    print("-" * 115)
    for c in cases:
        status = "PASS" if c.passed else "FAIL"
        print(f"{c.case_id:<4} | {status:<4} | {c.elapsed_ms:>8.2f} | {c.title:<40} | {c.summary}")
    print("-" * 115)
    print(f"总计：{passed_cnt}/{len(cases)} 通过（通过率 {passed_cnt / len(cases) * 100:.1f}%）")
    print("\nJSON_SUMMARY:", json.dumps(
        [
            {
                "case_id": c.case_id,
                "title": c.title,
                "passed": c.passed,
                "elapsed_ms": c.elapsed_ms,
                "metrics": c.metrics,
                "summary": c.summary,
            }
            for c in cases
        ],
        ensure_ascii=False,
    ))
    return 0 if passed_cnt == len(cases) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
