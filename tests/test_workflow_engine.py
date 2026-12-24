"""DAG 工作流引擎测试：定义校验/拓扑/模板/执行/重试/续跑/预算/取消。"""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services import workflow_engine as engine
from app.services.workflow_engine import (
    WorkflowDefinitionError,
    execute_run,
    load_definitions,
    parse_definition,
    render_template,
)


def _node(node_id, node_type="llm", **extra):
    data = {"id": node_id, "type": node_type, "prompt": "任务"}
    if node_type == "tool":
        data["tool"] = "list_documents"
    data.update(extra)
    return data


def _definition(nodes, **extra):
    data = {"key": "demo", "name": "演示", "nodes": nodes}
    data.update(extra)
    return parse_definition(data, source="test.yaml")


class FakeStore:
    """内存版 WorkflowStore：记录所有状态写入，便于断言。"""

    def __init__(self, statuses=None):
        run_id = uuid4()
        self.run = SimpleNamespace(id=run_id, input_data={"query": "对比缺陷检测"}, status="pending")
        self.steps = {}
        for node_id, status in (statuses or {}).items():
            self.steps[node_id] = SimpleNamespace(
                node_id=node_id, status=status, output=None, attempts=0
            )
        self.run_updates = []
        self.step_updates = []

    async def get_run(self, run_id):
        return self.run

    async def get_steps(self, run_id):
        return list(self.steps.values())

    async def update_run(self, run_id, **fields):
        self.run_updates.append(fields)

    async def mark_step_running(self, run_id, node_id, attempt):
        self.step_updates.append((node_id, "running", attempt))
        self.steps[node_id].status = "running"
        self.steps[node_id].attempts = attempt

    async def mark_step_ok(self, run_id, node_id, output):
        self.step_updates.append((node_id, "ok", output))
        self.steps[node_id].status = "ok"
        self.steps[node_id].output = output

    async def mark_step_failed(self, run_id, node_id, error):
        self.step_updates.append((node_id, "failed", error))
        self.steps[node_id].status = "failed"
        self.steps[node_id].error = error

    @property
    def final_status(self):
        return self.run_updates[-1].get("status")


class _DummySession:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *args):
        return False


@pytest.fixture
def dummy_session(monkeypatch):
    monkeypatch.setattr(engine, "AsyncSessionLocal", lambda: _DummySession())


def test_parse_definition_orders_nodes_topologically():
    definition = _definition(
        [
            _node("write", depends_on=["read"]),
            _node("read", "tool", depends_on=["plan"]),
            _node("plan"),
        ]
    )
    assert definition.order == ("plan", "read", "write")
    assert [node.id for node in definition.ordered_nodes] == ["plan", "read", "write"]


def test_parse_definition_rejects_cycle():
    with pytest.raises(WorkflowDefinitionError, match="环"):
        _definition([_node("a", depends_on=["b"]), _node("b", depends_on=["a"])])


def test_parse_definition_rejects_unknown_dependency():
    with pytest.raises(WorkflowDefinitionError, match="不存在"):
        _definition([_node("a", depends_on=["ghost"])])


def test_parse_definition_requires_prompt_and_tool():
    with pytest.raises(WorkflowDefinitionError, match="prompt"):
        _definition([{"id": "a", "type": "llm"}])
    with pytest.raises(WorkflowDefinitionError, match="tool"):
        _definition([{"id": "a", "type": "tool"}])


def test_parse_definition_rejects_duplicate_ids():
    with pytest.raises(WorkflowDefinitionError, match="重复"):
        _definition([_node("a"), _node("a")])


def test_topological_order_is_deterministic_for_independent_nodes():
    definition = _definition([_node("b"), _node("a")])
    assert definition.order == ("b", "a")


def test_render_template_reads_input_and_node_output():
    context = {
        "input": {"query": "缺陷检测"},
        "nodes": {"plan": {"text": "维度A"}, "locate": {"result": [{"title": "论文1"}]}},
    }
    assert render_template("任务：{{ input.query }}", context) == "任务：缺陷检测"
    assert render_template("{{ nodes.plan.text }}", context) == "维度A"
    assert "论文1" in render_template("{{ nodes.locate.result }}", context)
    assert render_template("{{ input.missing }}", context) == ""


def test_load_definitions_reads_literature_compare():
    definitions = load_definitions()
    assert "literature_compare" in definitions
    definition = definitions["literature_compare"]
    assert definition.order == ("plan", "locate", "read_each", "approve", "write")


@pytest.mark.asyncio
async def test_execute_run_happy_path_records_outputs(monkeypatch, dummy_session):
    definition = _definition(
        [_node("plan"), _node("write", depends_on=["plan"])]
    )
    store = FakeStore({node.id: "pending" for node in definition.nodes})
    calls = []

    async def fake_execute(node, context, user_id, run_id, remaining_s, token_budget=None):
        calls.append(node.id)
        return {"text": f"{node.id}-out", "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    monkeypatch.setattr(engine, "_execute_node", fake_execute)
    await execute_run(store.run.id, definition, uuid4(), store=store)

    assert calls == ["plan", "write"]
    assert store.final_status == "succeeded"
    context = store.run_updates[-1]["context"]
    assert context["nodes"]["plan"]["text"] == "plan-out"
    assert context["nodes"]["write"]["text"] == "write-out"


@pytest.mark.asyncio
async def test_execute_run_retries_then_succeeds(monkeypatch, dummy_session):
    definition = _definition([_node("plan", retry={"max": 1})])
    store = FakeStore({"plan": "pending"})
    attempts = []

    async def flaky(node, context, user_id, run_id, remaining_s, token_budget=None):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("临时失败")
        return {"text": "ok"}

    monkeypatch.setattr(engine, "_execute_node", flaky)
    monkeypatch.setattr(engine, "RETRY_BACKOFF_S", 0)
    await execute_run(store.run.id, definition, uuid4(), store=store)

    assert len(attempts) == 2
    assert store.steps["plan"].status == "ok"
    assert store.steps["plan"].attempts == 2
    assert store.final_status == "succeeded"


@pytest.mark.asyncio
async def test_execute_run_marks_failed_and_keeps_finished_nodes(monkeypatch, dummy_session):
    definition = _definition([_node("plan"), _node("write", depends_on=["plan"])])
    store = FakeStore({"plan": "pending", "write": "pending"})

    async def failing(node, context, user_id, run_id, remaining_s, token_budget=None):
        if node.id == "write":
            raise RuntimeError("模型超时")
        return {"text": "plan-out"}

    monkeypatch.setattr(engine, "_execute_node", failing)
    await execute_run(store.run.id, definition, uuid4(), store=store)

    assert store.steps["plan"].status == "ok"
    assert store.steps["write"].status == "failed"
    assert store.final_status == "failed"
    assert "write" in store.run_updates[-1]["error"]


@pytest.mark.asyncio
async def test_execute_run_resume_skips_ok_nodes(monkeypatch, dummy_session):
    definition = _definition(
        [_node("plan"), _node("read", "tool", depends_on=["plan"]), _node("write", depends_on=["read"])]
    )
    store = FakeStore({"plan": "ok", "read": "failed", "write": "pending"})
    store.steps["plan"].output = {"text": "已有结果"}
    executed = []

    async def fake_execute(node, context, user_id, run_id, remaining_s, token_budget=None):
        executed.append(node.id)
        return {"text": f"{node.id}-out"}

    monkeypatch.setattr(engine, "_execute_node", fake_execute)
    await execute_run(store.run.id, definition, uuid4(), store=store)

    assert executed == ["read", "write"]
    context = store.run_updates[-1]["context"]
    assert context["nodes"]["plan"]["text"] == "已有结果"
    assert store.final_status == "succeeded"


@pytest.mark.asyncio
async def test_execute_run_fails_when_budget_exhausted(monkeypatch, dummy_session):
    definition = _definition([_node("plan")], budget_s=0)
    store = FakeStore({"plan": "pending"})

    async def fake_execute(*args, **kwargs):
        raise AssertionError("预算为 0 时不应执行节点")

    monkeypatch.setattr(engine, "_execute_node", fake_execute)
    await execute_run(store.run.id, definition, uuid4(), store=store)

    assert store.final_status == "failed"
    assert "预算" in store.run_updates[-1]["error"]


@pytest.mark.asyncio
async def test_execute_run_marks_canceled_on_task_cancel(monkeypatch, dummy_session):
    definition = _definition([_node("plan")])
    store = FakeStore({"plan": "pending"})

    async def canceled(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(engine, "_execute_node", canceled)
    with pytest.raises(asyncio.CancelledError):
        await execute_run(store.run.id, definition, uuid4(), store=store)

    assert store.final_status == "canceled"


@pytest.mark.asyncio
async def test_confirm_node_rejection_fails_run(monkeypatch, dummy_session):
    definition = _definition([_node("approve", "confirm")])
    store = FakeStore({"approve": "pending"})

    class DeniedConfirm:
        async def wait(self, key, timeout_s):
            return False

    monkeypatch.setattr(engine, "get_confirm_signal_service", lambda: DeniedConfirm())
    await execute_run(store.run.id, definition, uuid4(), store=store)

    assert store.final_status == "failed"
    assert "确认" in store.steps["approve"].error


@pytest.mark.asyncio
async def test_literature_compare_end_to_end_with_mocked_llm(monkeypatch, dummy_session):
    """真实 demo 定义 + mock LLM/工具/子 agent：五节点全部流转到 ok。"""
    definition = load_definitions()["literature_compare"]
    store = FakeStore({node.id: "pending" for node in definition.nodes})

    llm_calls = []

    async def fake_chat(messages, **kwargs):
        llm_calls.append(messages[-1]["content"])
        return {"role": "assistant", "content": "生成的文本"}

    async def fake_tool(name, params, ctx):
        return {"tool": name, "ok": True, "result": [{"title": "论文A"}, {"title": "论文B"}]}

    async def fake_agent(*args, **kwargs):
        return (
            SimpleNamespace(
                final_answer="论文A：方法X；论文B：方法Y",
                usage_totals={"prompt_tokens": 100, "completion_tokens": 50},
                stopped_reason="final_answer",
            ),
            [{"tool": "read_document"}],
        )

    class AllowConfirm:
        async def wait(self, key, timeout_s):
            return True

    monkeypatch.setattr(engine, "chat_complete", fake_chat)
    monkeypatch.setattr(engine, "execute_tool", fake_tool)
    monkeypatch.setattr(engine, "run_agent_v2", fake_agent)
    monkeypatch.setattr(engine, "get_confirm_signal_service", lambda: AllowConfirm())

    await execute_run(store.run.id, definition, uuid4(), store=store)

    assert store.final_status == "succeeded"
    assert all(step.status == "ok" for step in store.steps.values())
    # 下游节点确实拿到了上游输出
    assert any("生成的文本" in content for content in llm_calls[1:])
    context = store.run_updates[-1]["context"]
    assert context["nodes"]["write"]["text"] == "生成的文本"


def test_sanitize_control_chars_strips_nul_for_postgres():
    """\x00 会让 PostgreSQL 拒绝入库（实测两篇 PDF 因此失败）——解析后必须剥掉。"""
    from app.services.document_parser import sanitize_control_chars

    dirty = "方法A\x00方法B\x07标题\x1f\n正常\x7f行"
    cleaned = sanitize_control_chars(dirty)
    assert "\x00" not in cleaned and "\x07" not in cleaned and "\x1f" not in cleaned
    assert "\x7f" not in cleaned
    assert "方法A方法B标题" in cleaned and "正常" in cleaned and "\n" in cleaned
    assert sanitize_control_chars(None) == ""
