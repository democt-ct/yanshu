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


class TestPipelineStepMetaRendering:
    def test_renders_agent_details_and_escalation_badge(self, client_with_auth, mock_user):
        """agent 工具步骤显示轮次/参数/结果数；escalation_suggested 出'已建议升级'徽标。"""
        from datetime import datetime

        run = MagicMock(
            id=UUID("550e8400-e29b-41d4-a716-446655440001"),
            kind="agent",
            status="completed",
            total_ms=15000,
            input_summary="这个领域都用了哪些数据集？",
            error_stage=None,
            created_at=datetime.now(),
        )
        steps = [
            MagicMock(
                seq=0, stage="search_knowledge", status="ok", ms=120, error=None,
                meta={"round": 1, "args": "query=小目标检测, top_k=12", "result_count": 6},
            ),
            MagicMock(
                seq=1, stage="llm_validate", status="degraded", ms=4000, error=None,
                meta={"issue_count": 1, "issues": ["论断A缺乏检索资料支持"], "escalation_suggested": True},
            ),
            MagicMock(seq=2, stage="persist", status="ok", ms=5, error=None, meta={}),
        ]
        with patch(
            "app.routers.qa_runs.list_pipeline_runs",
            new=AsyncMock(return_value=[{"run": run, "steps": steps, "slowest_ms": 4000}]),
        ), patch(
            "app.routers.qa_runs.pipeline_summary", new=AsyncMock(return_value=EMPTY_SUMMARY)
        ):
            response = client_with_auth.get("/qa-runs/pipeline")

        assert response.status_code == 200
        # 智能体工具步骤的参数摘要/结果数/轮次（不再裸 dict）
        assert "轮次：1" in response.text
        assert "round_no" not in response.text
        assert "参数：query=小目标检测" in response.text
        assert "结果数：6" in response.text
        # 自评建议升级的徽标 + 证据不足信号的中文化
        assert "已建议升级" in response.text
        assert "问题列表：论断A缺乏检索资料支持" in response.text
        # 裸 dict 痕迹消失（{"issue_count": 之类不应出现）
        assert "'escalation_suggested'" not in response.text

    def test_escalation_signals_rendered_in_chinese(self, client_with_auth, mock_user):
        """escalation 步骤的命中信号翻译成人话（开放式/多文献串行）。"""
        from datetime import datetime

        run = MagicMock(
            id=UUID("550e8400-e29b-41d4-a716-446655440002"),
            kind="qa",
            status="completed",
            total_ms=9000,
            input_summary="q",
            error_stage=None,
            created_at=datetime.now(),
        )
        steps = [
            MagicMock(
                seq=0, stage="escalation", status="ok", ms=0, error=None,
                meta={"signals": "open_ended,cross_doc", "auto_switch": True},
            ),
        ]
        with patch(
            "app.routers.qa_runs.list_pipeline_runs",
            new=AsyncMock(return_value=[{"run": run, "steps": steps, "slowest_ms": 0}]),
        ), patch(
            "app.routers.qa_runs.pipeline_summary", new=AsyncMock(return_value=EMPTY_SUMMARY)
        ):
            response = client_with_auth.get("/qa-runs/pipeline")

        assert response.status_code == 200
        assert "命中信号：开放式,多文献串行" in response.text
        assert "自动切换：是" in response.text


class TestRunDetailTimeline:
    def test_detail_shows_pipeline_timeline(self, client_with_auth, mock_user):
        """详情页按 request_id 关联时间线：步骤区渲染（含智能体参数/结果数）。"""
        from datetime import datetime

        run = MagicMock(request_id="req-detail-1")
        timeline_run = MagicMock(
            id=UUID("550e8400-e29b-41d4-a716-446655440003"),
            kind="agent",
            status="completed",
            total_ms=22000,
            created_at=datetime.now(),
        )
        steps = [
            MagicMock(
                seq=0, stage="search_knowledge", status="ok", ms=350, error=None,
                meta={"round_no": 1, "args": "query=小目标检测", "result_count": 6},
            ),
            MagicMock(seq=1, stage="persist", status="ok", ms=5, error=None, meta={}),
        ]
        with patch(
            "app.routers.qa_runs.get_qa_run", new=AsyncMock(return_value=run)
        ), patch(
            "app.routers.qa_runs.get_pipeline_timeline_by_request",
            new=AsyncMock(return_value={"run": timeline_run, "steps": steps}),
        ):
            response = client_with_auth.get(
                f"/qa-runs/{UUID('550e8400-e29b-41d4-a716-446655440009')}"
            )

        assert response.status_code == 200
        assert "执行时间线" in response.text
        assert "参数：query=小目标检测" in response.text
        assert "结果数：6" in response.text

    def test_detail_without_timeline_omits_section(self, client_with_auth, mock_user):
        """无关联时间线（历史记录/迁移前）→ 不渲染该区，页面正常。"""
        run = MagicMock(request_id=None)
        with patch(
            "app.routers.qa_runs.get_qa_run", new=AsyncMock(return_value=run)
        ), patch(
            "app.routers.qa_runs.get_pipeline_timeline_by_request", new=AsyncMock()
        ) as mock_tl:
            response = client_with_auth.get(
                f"/qa-runs/{UUID('550e8400-e29b-41d4-a716-446655440009')}"
            )

        assert response.status_code == 200
        assert "执行时间线" not in response.text
        mock_tl.assert_not_called()
