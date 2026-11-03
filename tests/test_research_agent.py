"""Tests for the bounded literature research agent."""

from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_current_user
from app.main import app
from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from app.services import research_agent_service as service


class _FakeSession:
    def __init__(self) -> None:
        self.added = []
        self.commit_count = 0

    def add(self, value) -> None:
        self.added.append(value)

    async def commit(self) -> None:
        self.commit_count += 1

    async def refresh(self, value) -> None:
        if value.id is None:
            value.id = uuid4()

    async def rollback(self) -> None:
        return None


def test_research_plan_is_allow_listed_and_bounded():
    plan = service.build_research_plan(include_web=True, max_steps=2)

    assert [step["tool"] for step in plan] == ["local_retrieve", "write_report"]
    assert "shell" not in str(plan)


def test_evidence_assessment_distinguishes_full_text_abstract_and_metadata():
    document_id = uuid4()
    chunk_a = DocumentChunk(
        document_id=document_id,
        chunk_index=0,
        content="A",
        embedding=[0.0] * 1024,
        chunk_metadata={},
    )
    chunk_b = DocumentChunk(
        document_id=document_id,
        chunk_index=1,
        content="B",
        embedding=[0.0] * 1024,
        chunk_metadata={},
    )
    wiki = WikiPage(title="Wiki", slug="wiki", page_type="analysis", content="summary")
    assessment = service.assess_evidence(
        [chunk_a, chunk_b, wiki],
        [
            {"title": "Paper A", "abstract": "abstract"},
            {"title": "Paper B", "abstract": ""},
        ],
    )

    assert assessment["private_full_text_documents"] == 1
    assert assessment["lab_wiki_pages"] == 1
    assert assessment["public_abstracts"] == 1
    assert assessment["public_metadata_only"] == 1
    assert assessment["usable_sources"] == 3
    assert assessment["level"] == "medium"


def test_research_agent_page_redirects_to_chat():
    """独立研究页已并入聊天深度研究模式，旧链接重定向到 /chat。"""
    mock_user = type("UserStub", (), {"username": "tester", "role": "student", "research_direction": None})()

    async def current_user():
        return mock_user

    app.dependency_overrides[get_current_user] = current_user
    try:
        with TestClient(app, follow_redirects=False) as client:
            response = client.get("/research-agent")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 302
    assert response.headers["location"] == "/chat"


@pytest.mark.asyncio
async def test_research_agent_records_tools_and_evidence(monkeypatch):
    async def fake_retrieve_context(*args, **kwargs):
        return [object()], []

    async def fake_search_academic(*args, **kwargs):
        return {
            "papers": [{"title": "Paper A", "abstract": "evidence"}],
            "source_statuses": [{"source": "openalex"}],
        }

    async def fake_collect_answer(*args, **kwargs):
        return "基于检索证据的综述"

    monkeypatch.setattr(service, "retrieve_context", fake_retrieve_context)
    monkeypatch.setattr(service, "search_academic", fake_search_academic)
    monkeypatch.setattr(service, "_collect_answer", fake_collect_answer)
    monkeypatch.setattr(service, "build_citations_list", lambda *args: [{"number": 1}])

    result = await service.run_research_agent(
        _FakeSession(),
        topic="目标检测方法综述",
        user_id=UUID("550e8400-e29b-41d4-a716-446655440000"),
        research_direction="computer_vision",
        include_web=True,
        max_steps=3,
    )

    assert result.status == service.STATUS_COMPLETED
    assert result.report.endswith("基于检索证据的综述")
    assert "证据说明" in result.report
    assert result.evidence_assessment["public_abstracts"] == 1
    assert [step["tool"] for step in result.steps] == [
        "local_retrieve",
        "academic_search",
        "write_report",
    ]
    assert result.citations == [{"number": 1}]


@pytest.mark.asyncio
async def test_research_agent_degrades_when_local_retrieval_fails(monkeypatch):
    async def failed_local_retrieval(*args, **kwargs):
        raise ConnectionError("embedding unavailable")

    async def fake_search_academic(*args, **kwargs):
        return {"papers": [{"title": "Paper A", "abstract": "evidence"}], "source_statuses": []}

    async def fake_collect_answer(*args, **kwargs):
        return "基于公开论文的综述"

    monkeypatch.setattr(service, "retrieve_context", failed_local_retrieval)
    monkeypatch.setattr(service, "search_academic", fake_search_academic)
    monkeypatch.setattr(service, "_collect_answer", fake_collect_answer)
    monkeypatch.setattr(service, "build_citations_list", lambda *args: [{"number": 1}])

    result = await service.run_research_agent(
        _FakeSession(),
        topic="目标检测方法综述",
        user_id=UUID("550e8400-e29b-41d4-a716-446655440000"),
        research_direction="computer_vision",
        include_web=True,
        max_steps=3,
    )

    assert result.status == service.STATUS_COMPLETED
    assert result.steps[0]["status"] == "failed"
    assert result.steps[1]["status"] == "completed"


@pytest.mark.asyncio
async def test_research_agent_returns_diagnostic_when_all_evidence_fails(monkeypatch):
    async def failed_local_retrieval(*args, **kwargs):
        raise ConnectionError("embedding unavailable")

    async def failed_academic_search(*args, **kwargs):
        raise ConnectionError("academic search unavailable")

    monkeypatch.setattr(service, "retrieve_context", failed_local_retrieval)
    monkeypatch.setattr(service, "search_academic", failed_academic_search)

    result = await service.run_research_agent(
        _FakeSession(),
        topic="目标检测方法综述",
        user_id=UUID("550e8400-e29b-41d4-a716-446655440000"),
        research_direction="computer_vision",
        include_web=True,
        max_steps=3,
    )

    assert result.status == service.STATUS_FAILED
    assert result.error == "本地语义检索和公开学术搜索均不可用，请检查网络与模型配置后重试。"
    assert [step["status"] for step in result.steps] == ["failed", "failed"]


# ---------------------------------------------------------------------------
# Agent 模式（模型自主循环）
# ---------------------------------------------------------------------------


def _loop_result(
    *,
    final_text="综述正文",
    llm_error=None,
    tool_results=None,
    steps=None,
    stopped_reason="final_answer",
):
    from app.services.agent_loop import AgentLoopResult

    return AgentLoopResult(
        final_text=final_text,
        llm_error=llm_error,
        stopped_reason=stopped_reason,
        rounds_used=2,
        steps=steps
        or [
            {"round": 1, "tool": "search_knowledge", "ok": True, "elapsed_ms": 120, "result_count": 3},
            {"round": 2, "tool": "search_web_papers", "ok": True, "elapsed_ms": 200, "result_count": 2},
        ],
        tool_results=tool_results
        or [
            {
                "tool": "search_knowledge",
                "result": {
                    "matches": [
                        {"type": "chunk", "document_id": "d1", "doc_title": "论文A", "content": "..."},
                        {"type": "chunk", "document_id": "d1", "doc_title": "论文A", "content": "..."},
                        {"type": "wiki", "slug": "sa-fpn", "title": "SA-FPN", "content": "..."},
                    ]
                },
            },
            {
                "tool": "search_web_papers",
                "result": {"papers": [{"title": "公开论文B", "url": "https://x/b", "abstract": "..."}]},
            },
        ],
    )


def _run_agent(db=None, include_web=True):
    return service.run_research_agent_loop(
        db or _FakeSession(),
        topic="视觉缺陷检测",
        user_id=UUID("550e8400-e29b-41d4-a716-446655440000"),
        research_direction="computer_vision",
        include_web=include_web,
    )


@pytest.mark.asyncio
async def test_agent_mode_success_persists_trace_and_report(monkeypatch):
    loop = _loop_result()
    monkeypatch.setattr(service, "run_agent_loop", AsyncMock(return_value=loop))

    run = await _run_agent()

    assert run.status == service.STATUS_COMPLETED
    assert run.plan[0]["mode"] == "agent_loop"
    # 引用去重：论文A 两个 chunk 合并为一条，wiki 与公开论文各一条
    assert [c["title"] for c in run.citations] == ["论文A", "SA-FPN", "公开论文B"]
    assert run.citations[0]["number"] == 1
    assert run.report.startswith("> **证据说明：**")
    assert "综述正文" in run.report
    # 轨迹末尾补 write_report 步骤
    assert run.steps[-1]["tool"] == "write_report"
    assert run.steps[-1]["status"] == "completed"
    assert run.evidence_assessment["mode"] == "agent_loop"
    assert run.evidence_assessment["rounds_used"] == 2


@pytest.mark.asyncio
async def test_agent_mode_llm_error_degrades_with_evidence(monkeypatch):
    loop = _loop_result(final_text="", llm_error="HTTP 500")
    monkeypatch.setattr(service, "run_agent_loop", AsyncMock(return_value=loop))

    run = await _run_agent()

    # 有成功检索产出：状态 completed + 降级报告，不丢弃已完成工作
    assert run.status == service.STATUS_COMPLETED
    assert "模型服务中断" in run.report
    assert "论文A" in run.report
    assert run.steps[-1]["tool"] == "write_report"
    assert run.steps[-1]["status"] == "failed"


@pytest.mark.asyncio
async def test_agent_mode_llm_error_without_evidence_fails_cleanly(monkeypatch):
    loop = _loop_result(
        final_text="",
        llm_error="HTTP 503",
        steps=[{"round": 1, "tool": "search_knowledge", "ok": False, "elapsed_ms": 5}],
        tool_results=[],
    )
    monkeypatch.setattr(service, "run_agent_loop", AsyncMock(return_value=loop))

    run = await _run_agent()

    assert run.status == service.STATUS_FAILED
    assert "模型服务调用失败" in run.error
    assert run.report is None


@pytest.mark.asyncio
async def test_agent_mode_budget_exceeded_degrades_with_evidence(monkeypatch):
    """时间到点必须落定：有检索产出 → completed + 证据概览（含时间说明）。"""
    loop = _loop_result(final_text="", stopped_reason="budget_exceeded")
    monkeypatch.setattr(service, "run_agent_loop", AsyncMock(return_value=loop))

    run = await _run_agent()

    assert run.status == service.STATUS_COMPLETED
    assert "时间上限" in run.report
    assert run.steps[-1]["status"] == "degraded"
    assert run.steps[-1].get("reason") == "time_budget"


@pytest.mark.asyncio
async def test_agent_mode_web_tool_whitelisted_by_include_web(monkeypatch):
    captured = {}

    async def spy_loop(ctx, **kwargs):
        captured.update(kwargs)
        return _loop_result()

    monkeypatch.setattr(service, "run_agent_loop", spy_loop)

    run_offline = await _run_agent(include_web=False)
    assert "search_web_papers" not in captured["tool_names"]
    assert run_offline.status == service.STATUS_COMPLETED

    run_online = await _run_agent(include_web=True)
    assert "search_web_papers" in captured["tool_names"]
    assert run_online.status == service.STATUS_COMPLETED


def test_agent_citations_from_tool_results_deduplicates():
    citations = service._citations_from_tool_results(
        _loop_result().tool_results + _loop_result().tool_results
    )

    # 两份相同轨迹合并后仍只有 3 条（按 document_id/slug/url 去重）
    assert len(citations) == 3
    assert [c["number"] for c in citations] == [1, 2, 3]


# ---------------------------------------------------------------------------
# 后台执行与进度轮询
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_execution_persists_steps_incrementally(monkeypatch):
    """每步执行都落库（on_step），前端轮询才能看到实时进度。"""
    db = _FakeSession()
    created = service.ResearchRun(
        user_id=UUID("550e8400-e29b-41d4-a716-446655440000"),
        topic="t",
        include_web=True,
        status=service.STATUS_RUNNING,
        plan=[{"mode": "agent_loop", "tools": ["search_knowledge"], "max_rounds": 6}],
    )
    created.id = uuid4()
    snapshots: list[list[dict]] = []

    async def fake_loop(ctx, *, on_step=None, **kwargs):
        if on_step:
            await on_step([{"round": 1, "tool": "search_knowledge", "status": "running"}])
            await on_step(
                [{"round": 1, "tool": "search_knowledge", "status": "ok", "ok": True, "elapsed_ms": 5}]
            )
        snapshots.append(True)
        return _loop_result()

    monkeypatch.setattr(service, "run_agent_loop", fake_loop)

    run = await service.execute_research_agent_run(
        created.id,
        db=db,
        user_id=created.user_id,
        research_direction=None,
        include_web=True,
        run=created,
    )

    assert run.status == service.STATUS_COMPLETED
    # 两次进度回调 + 收尾提交
    assert db.commit_count >= 3
    assert run.steps[-1]["tool"] == "write_report"


def test_get_run_returns_404_for_foreign_run():
    from app.database import get_db
    from app.main import app as fastapi_app

    mock_user = type("UserStub", (), {"id": uuid4(), "username": "u", "role": "student", "research_direction": None})()
    foreign = service.ResearchRun(user_id=uuid4(), topic="hidden")
    foreign.id = uuid4()

    class _FakeDB:
        async def get(self, model, pk):
            return foreign

    async def current_user():
        return mock_user

    async def fake_db():
        return _FakeDB()

    fastapi_app.dependency_overrides[get_current_user] = current_user
    fastapi_app.dependency_overrides[get_db] = fake_db
    try:
        with TestClient(fastapi_app) as client:
            response = client.get(f"/research-agent/runs/{uuid4()}")
    finally:
        fastapi_app.dependency_overrides.clear()

    assert response.status_code == 404


def test_agent_mode_post_returns_immediately(monkeypatch):
    """agent 模式提交立即返回 running，后台任务异步执行；请求不被长任务占住。"""
    from app.database import get_db
    from app.main import app as fastapi_app
    from app.routers import research_agent as router_module

    mock_user = type("UserStub", (), {"id": uuid4(), "username": "u", "role": "student", "research_direction": None})()
    created = service.ResearchRun(user_id=mock_user.id, topic="t", status=service.STATUS_RUNNING)
    created.id = uuid4()
    spawned: list = []

    async def fake_create(db, **kwargs):
        return created

    async def current_user():
        return mock_user

    async def fake_db():
        class _FakeDB:
            async def get(self, model, pk):
                return None
        return _FakeDB()

    monkeypatch.setattr(router_module, "create_research_agent_run", fake_create)
    monkeypatch.setattr(router_module, "_spawn_research_task", lambda *a, **k: spawned.append(a))

    fastapi_app.dependency_overrides[get_current_user] = current_user
    fastapi_app.dependency_overrides[get_db] = fake_db
    try:
        with TestClient(fastapi_app) as client:
            response = client.post(
                "/research-agent/run",
                json={"topic": "视觉缺陷检测", "include_web": True, "agent_mode": True},
            )
    finally:
        fastapi_app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["status"] == service.STATUS_RUNNING
    assert spawned and spawned[0][0] == created.id  # 后台任务已被调度
