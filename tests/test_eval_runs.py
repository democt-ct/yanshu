"""评测路由与服务测试。"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.eval_run import EvalRun
from app.models.user import User


@pytest.fixture
def mock_user():
    """构造一个已认证的测试用户。"""
    user = MagicMock(spec=User)
    user.id = UUID("550e8400-e29b-41d4-a716-446655440000")
    user.email = "teacher@example.com"
    user.role = "teacher"
    user.research_direction = "object_detection"
    user.full_name = "Test Teacher"
    return user


@pytest.fixture
def mock_db():
    """返回 AsyncMock 数据库会话。"""
    return AsyncMock()


@pytest.fixture
def db_client(mock_user, mock_db):
    """返回 mock 认证与数据库的 TestClient。"""
    from app.database import get_db
    from app.dependencies import get_current_user

    async def _mock_get_current_user():
        return mock_user

    async def _mock_get_db():
        yield mock_db

    app.dependency_overrides[get_current_user] = _mock_get_current_user
    app.dependency_overrides[get_db] = _mock_get_db
    client = TestClient(app)
    yield client
    app.dependency_overrides.clear()


def _make_run(**kwargs) -> EvalRun:
    run = EvalRun(
        name="Wiki 对比 v1",
        dataset="retrieval_seed",
        include_qa=False,
        status="completed",
        progress=100,
        total_queries=25,
        created_by=UUID("550e8400-e29b-41d4-a716-446655440000"),
    )
    run.id = UUID("11111111-2222-3333-4444-555555555555")
    run.created_at = datetime(2026, 8, 5, 10, 0, tzinfo=UTC)
    for key, value in kwargs.items():
        setattr(run, key, value)
    return run


def _configure_list(db, runs):
    db.scalar.return_value = len(runs)
    result = MagicMock()
    result.scalars.return_value.all.return_value = runs
    db.execute.return_value = result


class TestEvalPages:
    def test_index_page_lists_datasets_and_runs(self, db_client, mock_db):
        _configure_list(mock_db, [_make_run()])
        response = db_client.get("/eval")
        assert response.status_code == 200
        assert "评测集" in response.text
        assert "retrieval_seed" in response.text
        assert "Wiki 对比 v1" in response.text

    def test_index_requires_login(self):
        client = TestClient(app)
        response = client.get(
            "/eval", follow_redirects=False, headers={"Accept": "text/html"}
        )
        assert response.status_code == 303
        assert "/auth/login" in response.headers.get("location", "")

    def test_create_run_dispatches_task(self, db_client, mock_db):
        _configure_list(mock_db, [])
        run = _make_run()
        run.id = UUID("22222222-3333-4444-5555-666666666666")

        def _attach_id(obj):
            obj.id = run.id

        mock_db.add = MagicMock(side_effect=_attach_id)
        with patch("app.routers.eval.run_evaluation_task") as mock_task:
            response = db_client.post(
                "/eval/runs",
                data={"name": "新评测", "dataset": "retrieval_seed", "include_qa": "on"},
            )
        assert response.status_code == 200
        assert "运行记录" in response.text
        mock_task.delay.assert_called_once_with(str(run.id))

    def test_create_run_with_custom_params(self, db_client, mock_db):
        _configure_list(mock_db, [])
        run = _make_run()
        run.id = UUID("22222222-3333-4444-5555-666666666666")

        def _attach_id(obj):
            obj.id = run.id

        mock_db.add = MagicMock(side_effect=_attach_id)
        with patch("app.routers.eval.run_evaluation_task") as mock_task:
            response = db_client.post(
                "/eval/runs",
                data={
                    "name": "调参对比",
                    "dataset": "retrieval_seed",
                    "top_k": "8",
                    "max_chunks_per_doc": "5",
                },
            )
        assert response.status_code == 200
        mock_task.delay.assert_called_once_with(str(run.id))

    def test_create_run_rejects_invalid_top_k(self, db_client, mock_db):
        response = db_client.post(
            "/eval/runs",
            data={"name": "", "dataset": "retrieval_seed", "top_k": "99"},
        )
        assert response.status_code == 422

    def test_create_run_rejects_unknown_dataset(self, db_client, mock_db):
        response = db_client.post(
            "/eval/runs", data={"name": "", "dataset": "not-exist"}
        )
        assert response.status_code == 400

    def test_detail_page_renders_metrics(self, db_client, mock_db):
        run = _make_run(
            metrics={
                "summary": {"total_queries": 25, "golden_queries": 10},
                "retrieval": {
                    "top_k": 5,
                    "total_queries": 25,
                    "golden_queries": 10,
                    "wiki_usage_rate": 0.6,
                    "avg_items_without": 4.0,
                    "avg_items_with": 5.2,
                    "avg_retrieve_ms_without": 300.0,
                    "avg_retrieve_ms_with": 340.0,
                    "without_wiki": {
                        "chunk_recall_at_k": 0.8,
                        "chunk_mrr_at_k": 0.7,
                        "chunk_ndcg_at_k": 0.75,
                        "context_coverage_at_k": 0.7,
                    },
                    "with_wiki": {
                        "chunk_recall_at_k": 0.8,
                        "chunk_mrr_at_k": 0.7,
                        "chunk_ndcg_at_k": 0.75,
                        "wiki_recall_at_k": 0.9,
                        "context_coverage_at_k": 0.9,
                    },
                    "delta": {"context_coverage_at_k": 0.2},
                    "per_query": [],
                },
            }
        )
        mock_db.get.return_value = run
        response = db_client.get(f"/eval/runs/{run.id}")
        assert response.status_code == 200
        assert "检索质量：文献与 Wiki 对比" in response.text
        assert "综合上下文覆盖率" in response.text

    def test_detail_json_returns_metrics(self, db_client, mock_db):
        run = _make_run(metrics={"summary": {}, "retrieval": {}})
        mock_db.get.return_value = run
        response = db_client.get(f"/eval/runs/{run.id}/json")
        assert response.status_code == 200
        data = response.json()
        assert data["metrics"] == {"summary": {}, "retrieval": {}}

    def test_detail_missing_run_404(self, db_client, mock_db):
        mock_db.get.return_value = None
        response = db_client.get("/eval/runs/00000000-0000-0000-0000-000000000000")
        assert response.status_code == 404


class TestEvalService:
    @pytest.mark.asyncio
    async def test_update_eval_run_fields(self):
        from app.services import eval_service

        db = AsyncMock()
        run = _make_run()
        db.get.return_value = run
        updated = await eval_service.update_eval_run(
            db, run.id, status="completed", progress=100
        )
        assert updated.status == "completed"
        assert updated.progress == 100
        db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_update_eval_run_missing(self):
        from app.services import eval_service

        db = AsyncMock()
        db.get.return_value = None
        result = await eval_service.update_eval_run(
            db, uuid4(), status="completed"
        )
        assert result is None
        db.commit.assert_not_awaited()
