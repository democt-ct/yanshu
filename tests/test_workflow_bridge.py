"""聊天工作流桥接测试：触发匹配/目录/预算覆盖/确认映射/快照事件流。"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services import chat_workflow_bridge as bridge
from app.services import workflow_engine as engine
from app.services.chat_workflow_bridge import (
    CHAT_FLOW_BUDGET_S,
    flow_catalog,
    list_chat_flows,
    match_flow,
    start_flow_run,
    stream_flow_events,
)

# ---------------------------------------------------------------------------
# 触发匹配
# ---------------------------------------------------------------------------


class TestMatchFlow:
    def test_slash_command_strips_prefix(self):
        match = match_flow("/综述 小目标检测十年进展")
        assert match is not None
        assert match.definition.key == "multi_agent_review"
        assert match.task == "小目标检测十年进展"
        assert match.matched_by == "command"

    def test_slash_command_bare(self):
        match = match_flow("/综述")
        assert match is not None
        assert match.task == ""

    def test_slash_literature_compare(self):
        match = match_flow("/文献对比 对比这两篇缺陷检测论文")
        assert match is not None
        assert match.definition.key == "literature_compare"
        assert match.task == "对比这两篇缺陷检测论文"

    def test_trigger_words_hit(self):
        match = match_flow("帮我写个综述，主题是 PCB 缺陷检测")
        assert match is not None
        assert match.definition.key == "multi_agent_review"
        assert match.matched_by == "trigger"
        # 自然语言命中：整句就是任务
        assert match.task == "帮我写个综述，主题是 PCB 缺陷检测"

    def test_trigger_literature_compare(self):
        match = match_flow("对比这几篇 YOLO 系列论文")
        assert match is not None
        assert match.definition.key == "literature_compare"

    def test_normal_query_not_hijacked(self):
        assert match_flow("小目标检测有哪些主流方法？") is None
        assert match_flow("") is None
        assert match_flow(None) is None
        # 精读卡触发词归 prompt 级注册表，桥接不接管
        assert match_flow("帮我精读这篇文献") is None


class TestCatalog:
    def test_catalog_shape(self):
        flows = flow_catalog()
        names = {f["name"] for f in flows}
        assert {"综述", "文献对比"} <= names
        for item in flows:
            assert item["kind"] == "flow"
            assert item["key"] and item["title"]

    def test_list_chat_flows_all_have_command(self):
        assert list_chat_flows()
        assert all(d.command for d in list_chat_flows())


# ---------------------------------------------------------------------------
# final 节点与引擎字段
# ---------------------------------------------------------------------------


class TestFinalNodeId:
    def test_explicit_final_flag(self):
        definition = engine.get_definition("multi_agent_review")
        assert definition is not None
        assert definition.final_node_id == "revise"

    def test_fallback_last_non_confirm_node(self):
        data = {
            "key": "demo",
            "name": "演示",
            "nodes": [
                {"id": "plan", "type": "llm", "prompt": "p"},
                {"id": "approve", "type": "confirm", "depends_on": ["plan"]},
                {"id": "write", "type": "llm", "prompt": "w", "depends_on": ["approve"]},
            ],
        }
        definition = engine.parse_definition(data, source="test.yaml")
        assert definition.final_node_id == "write"


# ---------------------------------------------------------------------------
# 启动与预算覆盖
# ---------------------------------------------------------------------------


class TestStartFlowRun:
    @pytest.mark.asyncio
    async def test_budget_capped_to_chat_limit(self, monkeypatch):
        created = {}

        class FakeStore:
            async def create_run(self, **kwargs):
                created["kwargs"] = kwargs
                return uuid4()

        captured = {}

        def fake_launch(run_id, definition, user_id, **kwargs):
            captured["definition"] = definition
            captured["on_node_output"] = kwargs.get("on_node_output")

        monkeypatch.setattr(bridge, "WorkflowStore", FakeStore)
        monkeypatch.setattr(engine, "launch_run", fake_launch)

        match = match_flow("/综述 测试任务")
        _, effective = await start_flow_run(uuid4(), match)

        assert created["kwargs"]["workflow_key"] == "multi_agent_review"
        # 两个输入 key 都带（multi_agent_review 用 task，literature_compare 用 query）
        assert created["kwargs"]["input_data"]["task"] == "测试任务"
        assert created["kwargs"]["input_data"]["query"] == "测试任务"
        # 预算被砍到聊天上限
        assert effective.budget_s == CHAT_FLOW_BUDGET_S
        assert captured["definition"].budget_s == CHAT_FLOW_BUDGET_S
        # 多智能体挂黑板回调；原定义不受影响（冻结 dataclass）
        assert captured["on_node_output"] is bridge.multi_agent_service.write_blackboard
        assert match.definition.budget_s == 1500

    @pytest.mark.asyncio
    async def test_budget_kept_when_below_limit(self, monkeypatch):
        class FakeStore:
            async def create_run(self, **kwargs):
                return uuid4()

        monkeypatch.setattr(bridge, "WorkflowStore", FakeStore)
        monkeypatch.setattr(engine, "launch_run", lambda *a, **k: None)

        # 低于上限的内联定义：预算保持原样（literature_compare 的 900s 本就
        # 超上限会被砍，所以这里用小定义覆盖"不覆盖"分支）
        small = engine.parse_definition(
            {
                "key": "small",
                "name": "小流程",
                "budget_s": 300,
                "nodes": [{"id": "plan", "type": "llm", "prompt": "p"}],
            },
            source="test.yaml",
        )
        from app.services.chat_workflow_bridge import FlowMatch

        _, effective = await start_flow_run(uuid4(), FlowMatch(small, "任务", "command"))
        assert effective.budget_s == 300


# ---------------------------------------------------------------------------
# 确认映射
# ---------------------------------------------------------------------------


class TestConfirmMapping:
    def test_register_pop(self):
        chat_key = f"req-{uuid4()}:1"
        bridge.register_flow_confirm(chat_key, "run-123:approve")
        assert bridge.pop_flow_confirm_target(chat_key) == "run-123:approve"
        assert bridge.pop_flow_confirm_target(chat_key) is None  # 弹出即删

    def test_discard_by_run(self):
        run_id = uuid4()
        bridge.register_flow_confirm("req-a:1", f"{run_id}:approve")
        bridge.register_flow_confirm("req-b:2", f"{run_id}:approve")
        bridge.register_flow_confirm("req-c:3", "other-run:approve")
        bridge.discard_flow_confirms(run_id)
        assert bridge.pop_flow_confirm_target("req-a:1") is None
        assert bridge.pop_flow_confirm_target("req-b:2") is None
        assert bridge.pop_flow_confirm_target("req-c:3") == "other-run:approve"


# ---------------------------------------------------------------------------
# 快照轮询事件流
# ---------------------------------------------------------------------------


def _definition():
    return engine.parse_definition(
        {
            "key": "demo",
            "name": "演示流程",
            "command": "演示",
            "budget_s": 600,
            "nodes": [
                {"id": "plan", "type": "llm", "prompt": "p"},
                {
                    "id": "approve",
                    "type": "confirm",
                    "depends_on": ["plan"],
                    "label": "人工确认",
                },
                {
                    "id": "write",
                    "type": "llm",
                    "prompt": "w",
                    "depends_on": ["approve"],
                    "final": True,
                },
            ],
        },
        source="test.yaml",
    )


def _run(run_id, status, error=None, degraded=False):
    return SimpleNamespace(
        id=run_id,
        workflow_key="demo",
        status=status,
        degraded=degraded,
        error=error,
        input_data={},
        context={},
        started_at=None,
        finished_at=None,
    )


def _step(node_id, status, output=None, error=None):
    return SimpleNamespace(
        node_id=node_id,
        status=status,
        output=output,
        attempts=1,
        error=error,
        started_at=None,
        finished_at=None,
    )


class RoutedStore:
    """按轮次返回快照的假 store：每次 get_run 推进一轮，get_steps 用同轮快照。"""

    def __init__(self, rounds):
        self.rounds = rounds
        self._calls = 0

    def _current(self):
        return self.rounds[min(self._calls, len(self.rounds) - 1)]

    async def get_run(self, run_id):
        snapshot = self._current()
        self._calls += 1
        return snapshot["run"]

    async def get_steps(self, run_id):
        return self._current()["steps"]


class TestStreamFlowEvents:
    @pytest.mark.asyncio
    async def test_step_events_and_final_text(self, monkeypatch):
        definition = _definition()
        run_id = uuid4()
        rounds = [
            {
                "run": _run(run_id, "running"),
                "steps": [
                    _step("plan", "ok", {"text": "计划"}),
                    _step("approve", "pending"),
                    _step("write", "pending"),
                ],
            },
            {
                "run": _run(run_id, "succeeded"),
                "steps": [
                    _step("plan", "ok", {"text": "计划"}),
                    _step("approve", "ok", {}),
                    _step("write", "ok", {"text": "最终稿"}),
                ],
            },
        ]
        store = RoutedStore(rounds)
        monkeypatch.setattr(bridge, "WorkflowStore", lambda: store)
        monkeypatch.setattr(bridge, "SNAPSHOT_POLL_INTERVAL_S", 0.01)

        events = []
        async for event in stream_flow_events(run_id, definition):
            events.append(event)

        node_ids = [(e["node_id"], e["status"]) for e in events if e["kind"] == "step"]
        assert ("plan", "ok") in node_ids
        assert ("approve", "ok") in node_ids
        assert ("write", "ok") in node_ids
        final = [e for e in events if e["kind"] == "final"]
        assert len(final) == 1
        assert final[0]["status"] == "succeeded"
        assert final[0]["text"] == "最终稿"
        assert final[0]["detail_url"].endswith(str(run_id))
        assert final[0]["tokens"] == {"prompt_tokens": 0, "completion_tokens": 0}

    @pytest.mark.asyncio
    async def test_confirm_wait_emitted_once(self, monkeypatch):
        definition = _definition()
        run_id = uuid4()
        rounds = [
            {
                "run": _run(run_id, "succeeded"),
                "steps": [
                    _step("plan", "ok", {"text": "计划"}),
                    _step("approve", "running"),
                    _step("write", "pending"),
                ],
            }
        ]
        store = RoutedStore(rounds)
        monkeypatch.setattr(bridge, "WorkflowStore", lambda: store)
        monkeypatch.setattr(bridge, "SNAPSHOT_POLL_INTERVAL_S", 0.01)

        events = []
        async for event in stream_flow_events(run_id, definition):
            events.append(event)
            if event["kind"] == "final":
                break

        confirm_events = [e for e in events if e["kind"] == "confirm_wait"]
        assert len(confirm_events) == 1
        assert confirm_events[0]["workflow_key"] == f"{run_id}:approve"
        assert "人工确认" in confirm_events[0]["detail"]

    @pytest.mark.asyncio
    async def test_failed_run_no_final_text_and_mapping_discarded(self, monkeypatch):
        definition = _definition()
        run_id = uuid4()
        bridge.register_flow_confirm("req-x:1", f"{run_id}:approve")
        rounds = [
            {
                "run": _run(run_id, "failed", error="节点 plan 失败"),
                "steps": [
                    _step("plan", "failed", error="boom"),
                    _step("approve", "pending"),
                    _step("write", "pending"),
                ],
            }
        ]
        store = RoutedStore(rounds)
        monkeypatch.setattr(bridge, "WorkflowStore", lambda: store)
        monkeypatch.setattr(bridge, "SNAPSHOT_POLL_INTERVAL_S", 0.01)

        events = []
        async for event in stream_flow_events(run_id, definition):
            events.append(event)
            if event["kind"] == "final":
                break
        final = events[-1]
        assert final["status"] == "failed"
        assert final["text"] == ""  # 失败不取最终稿
        # 终态后确认映射被回收
        assert bridge.pop_flow_confirm_target("req-x:1") is None

    @pytest.mark.asyncio
    async def test_succeeded_degraded_flag_propagates(self, monkeypatch):
        definition = _definition()
        run_id = uuid4()
        rounds = [
            {
                "run": _run(run_id, "succeeded", degraded=True),
                "steps": [_step("plan", "ok", {"text": "降级稿"})],
            }
        ]
        store = RoutedStore(rounds)
        monkeypatch.setattr(bridge, "WorkflowStore", lambda: store)
        monkeypatch.setattr(bridge, "SNAPSHOT_POLL_INTERVAL_S", 0.01)

        events = []
        async for event in stream_flow_events(run_id, definition):
            events.append(event)
            if event["kind"] == "final":
                break
        final = events[-1]
        assert final["degraded"] is True
        # final 节点未执行：兜底取最后一个有文本的节点输出
        assert final["text"] == "降级稿"
