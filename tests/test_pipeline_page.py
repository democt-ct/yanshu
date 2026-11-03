"""执行时间线页（1.5）：路由可达、空库有兜底、出错步骤有标记。"""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_current_user
from app.main import app
from app.models.user import User


@pytest.fixture
def mock_user():
    user = MagicMock(spec=User)
    user.id = UUID("550e8400-e29b-41d4-a716-446655440000")
    user.email = "test@example.com"
    user.role = "student"
    user.research_direction = "computer_vision"
    return user


@pytest.fixture
def client_with_auth(mock_user):
    async def _mock_get_current_user():
        return mock_user

    app.dependency_overrides[get_current_user] = _mock_get_current_user
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


EMPTY_SUMMARY = {
    "days": 7,
    "total": 0,
    "failed": 0,
    "stage_avg_ms": {},
    "error_stages": {},
}


class TestPipelinePage:
    def test_renders_empty_state(self, client_with_auth, mock_user):
        with patch(
            "app.routers.qa_runs.list_pipeline_runs", new=AsyncMock(return_value=[])
        ) as mock_list, patch(
            "app.routers.qa_runs.pipeline_summary", new=AsyncMock(return_value=EMPTY_SUMMARY)
        ):
            response = client_with_auth.get("/qa-runs/pipeline")

        assert response.status_code == 200
        assert "执行时间线" in response.text
        assert "还没有任务记录" in response.text
        # 隐私口径：只能看自己的任务（与详情 JSON 一致）
        assert mock_list.await_args.kwargs["user_id"] == mock_user.id

    def test_qa_runs_list_is_user_scoped(self, client_with_auth, mock_user):
        """主列表页同样按用户过滤（PLAN §10-3 的另一半）。"""
        with patch(
            "app.routers.qa_runs.list_qa_runs",
            new=AsyncMock(return_value=([], 0)),
        ) as mock_list:
            response = client_with_auth.get("/qa-runs")

        assert response.status_code == 200
        assert mock_list.await_args.kwargs["user_id"] == mock_user.id

    def test_failed_step_is_highlighted(self, client_with_auth):
        run = MagicMock()
        run.id = UUID("8f0f0b7a-1111-4222-8333-444455556666")
        run.kind = "qa"
        run.status = "failed"
        run.total_ms = 61000
        run.input_summary = "YOLOv8 相比 YOLOv5 有哪些改进？"
        run.error_stage = "llm_validate"
        run.created_at = None

        failed_step = MagicMock()
        failed_step.stage = "llm_validate"
        failed_step.status = "timeout"
        failed_step.ms = 30000
        failed_step.error = "TimeoutError: 30000ms"
        failed_step.meta = {}

        ok_step = MagicMock()
        ok_step.stage = "intent"
        ok_step.status = "ok"
        ok_step.ms = 3
        ok_step.error = None
        ok_step.meta = {"route": "rule"}

        runs = [{"run": run, "steps": [ok_step, failed_step], "slowest_ms": 30000}]

        with patch(
            "app.routers.qa_runs.list_pipeline_runs", new=AsyncMock(return_value=runs)
        ), patch(
            "app.routers.qa_runs.pipeline_summary", new=AsyncMock(return_value=EMPTY_SUMMARY)
        ):
            response = client_with_auth.get("/qa-runs/pipeline")

        assert response.status_code == 200
        body = response.text
        # 阶段名走中文标签，失败步骤整行标红
        assert "答案校验" in body
        assert "table-danger" in body
        assert "TimeoutError" in body
        # 失败任务的摘要行要点出卡在哪一步
        assert "卡在 答案校验" in body
