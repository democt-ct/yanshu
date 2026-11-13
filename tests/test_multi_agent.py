"""多智能体流水线测试：定义装配/角色时间线/黑板写入/降级标记。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.services import multi_agent_service as service
from app.services import workflow_engine as engine


class _DummySession:
    def __init__(self):
        self.added = []

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def test_definition_has_five_roles_plus_revision():
    definition = service.get_definition()
    assert definition.key == "multi_agent_review"
    assert [node.id for node in definition.ordered_nodes] == [
        "plan",
        "retrieve",
        "read",
        "write",
        "critic",
        "revise",
    ]
    roles = [node.role for node in definition.nodes]
    assert roles.count("writer") == 2
    assert set(roles) == {"planner", "retriever", "reader", "writer", "critic"}
    shares = sum(node.token_share for node in definition.nodes)
    assert 0 < shares <= 1.0


def test_role_timeline_reports_status_seconds_and_tokens():
    definition = service.get_definition()
    steps = [
        SimpleNamespace(
            node_id="plan",
            status="ok",
            attempts=1,
            error=None,
            started_at=None,
            finished_at=None,
            output={"text": "计划", "usage": {"prompt_tokens": 100, "completion_tokens": 20}},
        ),
        SimpleNamespace(
            node_id="retrieve",
            status="failed",
            attempts=2,
            error="超时",
            started_at=None,
            finished_at=None,
            output=None,
        ),
    ]
    timeline = service.role_timeline(definition, steps)
    plan = timeline[0]
    assert plan["role"] == "planner"
    assert plan["status"] == "ok"
    assert plan["tokens"] == 120
    retrieve = timeline[1]
    assert retrieve["status"] == "failed"
    assert retrieve["attempts"] == 2
    assert retrieve["error"] == "超时"
    # 未执行的节点也要出现在时间线里（pending）
    assert timeline[-1]["status"] == "pending"


def test_final_draft_prefers_revised_version():
    run = SimpleNamespace(
        context={
            "nodes": {
                "write": {"text": "初稿"},
                "revise": {"text": "修订稿"},
            }
        }
    )
    assert service.final_draft(run) == "修订稿"
    run.context = {"nodes": {"write": {"text": "初稿"}}}
    assert service.final_draft(run) == "初稿"


@pytest.mark.asyncio
async def test_write_blackboard_skips_nodes_without_kind(monkeypatch):
    session = _DummySession()
    monkeypatch.setattr(service, "AsyncSessionLocal", lambda: session)
    node = engine.NodeSpec(id="plan", type="agent", role="planner")
    await service.write_blackboard(node, {"text": "x"}, uuid4())
    assert session.added == []


@pytest.mark.asyncio
async def test_write_blackboard_persists_entry(monkeypatch):
    session = _DummySession()
    monkeypatch.setattr(service, "AsyncSessionLocal", lambda: session)
    node = engine.NodeSpec(
        id="plan", type="agent", role="planner", blackboard_kind="plan"
    )
    run_id = uuid4()
    await service.write_blackboard(
        node, {"text": "计划正文", "usage": {"prompt_tokens": 1}}, run_id
    )
    assert len(session.added) == 1
    entry = session.added[0]
    assert entry.run_id == run_id
    assert entry.kind == "plan"
    assert entry.agent == "planner"
    assert entry.content["text"] == "计划正文"


@pytest.mark.asyncio
async def test_start_run_rejects_empty_task():
    with pytest.raises(service.MultiAgentError):
        await service.start_run(uuid4(), "   ")


@pytest.mark.asyncio
async def test_engine_marks_run_degraded_when_role_budget_forced(monkeypatch):
    """角色被预算收工具（token_budget_forced）→ run 成功但 degraded。"""
    definition = service.get_definition()
    store = MagicMock()
    run_id = uuid4()
    store.get_run = AsyncMock(
        return_value=SimpleNamespace(
            id=run_id, input_data={"task": "写综述"}, degraded=False
        )
    )
    store.get_steps = AsyncMock(
        return_value=[
            SimpleNamespace(node_id=node.id, status="pending", output=None)
            for node in definition.nodes
        ]
    )
    store.update_run = AsyncMock()
    store.mark_step_running = AsyncMock()
    store.mark_step_ok = AsyncMock()

    async def fake_execute(node, context, user_id, run_id_, remaining_s, token_budget):
        return {
            "text": f"{node.id}-out",
            "stopped_reason": "token_budget_forced" if node.id == "read" else "final_answer",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    monkeypatch.setattr(engine, "_execute_node", fake_execute)
    await engine.execute_run(run_id, definition, uuid4(), store=store)

    updates = [call.kwargs for call in store.update_run.call_args_list]
    assert any(update.get("degraded") is True for update in updates)
    assert any(update.get("status") == "succeeded" for update in updates)
