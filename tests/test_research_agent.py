"""Tests for the bounded literature research agent."""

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


def test_research_agent_page_renders_for_authenticated_user():
    mock_user = type("UserStub", (), {"username": "tester", "role": "student", "research_direction": None})()

    async def current_user():
        return mock_user

    app.dependency_overrides[get_current_user] = current_user
    try:
        with TestClient(app) as client:
            response = client.get("/research-agent")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert "文献研究 Agent" in response.text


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
