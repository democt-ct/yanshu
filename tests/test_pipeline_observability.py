"""

import asyncio
from uuid import uuid4流水线记录器测试：步骤合并、状态判定、落库失败不影响回答。"""

import asyncio
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.services.pipeline_observability import (
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_STOPPED,
    PipelineRecorder,
)
from app.services.stage_timer import STAGE_DEGRADED, record


def _recorder() -> PipelineRecorder:
    return PipelineRecorder(
        user_id=uuid.uuid4(), kind="qa", input_summary="YOLOv8 相比 YOLOv5 有哪些改进？"
    )


class TestCollect:
    def test_order_follows_execution_and_derived_segments_appended(self):
        recorder = _recorder()
        record(recorder.steps, "intent", 3, route="rule")
        record(recorder.steps, "embed", 210)
        record(recorder.steps, "retrieve", 436, chunks=6)
        recorder.attach_run_info(
            {
                "generate_ms": 14185,
                "first_token_ms": 5124,
                "validate_ms": 21000,
                "persist_ms": 120,
                "answer_mode": "rag",
                "issues": [],
            }
        )

        stages = [step["stage"] for step in recorder.collect()]

        assert stages == [
            "intent",
            "embed",
            "retrieve",
            "llm_generate",
            "llm_validate",
            "persist",
        ]

    def test_generate_ms_excludes_validation(self):
        recorder = _recorder()
        recorder.attach_run_info({"generate_ms": 14000, "validate_ms": 20000, "issues": []})

        generate = next(s for s in recorder.collect() if s["stage"] == "llm_generate")
        validate = next(s for s in recorder.collect() if s["stage"] == "llm_validate")
        assert generate["ms"] == 14000
        assert validate["ms"] == 20000
        assert validate["status"] == "ok"

    def test_validation_with_issues_is_degraded_not_failed(self):
        recorder = _recorder()
        recorder.attach_run_info({"validate_ms": 800, "issues": ["引用与资料不符"]})

        validate = next(s for s in recorder.collect() if s["stage"] == "llm_validate")
        assert validate["status"] == STAGE_DEGRADED
        assert validate["meta"]["issue_count"] == 1
        assert validate["meta"]["issues"] == ["引用与资料不符"]

    def test_missing_segments_are_skipped(self):
        recorder = _recorder()
        recorder.attach_run_info({})
        assert recorder.collect() == []


class TestStatus:
    def test_completed(self):
        recorder = _recorder()
        assert recorder._status([]) == RUN_COMPLETED

    def test_stopped(self):
        recorder = _recorder()
        recorder.mark_stopped()
        assert recorder._status([]) == RUN_STOPPED

    def test_failed_wins_over_stopped(self):
        recorder = _recorder()
        recorder.mark_stopped()
        recorder.attach_run_info({"error_stage": "generation"})
        assert recorder._status([]) == RUN_FAILED


class TestFinish:
    async def test_finish_persists_once(self):
        recorder = _recorder()
        record(recorder.steps, "intent", 3)

        with patch(
            "app.services.pipeline_observability._persist", new=AsyncMock()
        ) as persist:
            await recorder.finish()
            await recorder.finish()  # 重复调用不重复落库

        assert persist.await_count == 1
        kwargs = persist.await_args.kwargs
        assert kwargs["kind"] == "qa"
        assert kwargs["status"] == RUN_COMPLETED
        assert kwargs["steps"][0]["stage"] == "intent"

    async def test_persist_failure_never_raises(self):
        recorder = _recorder()

        with patch(
            "app.services.pipeline_observability._persist",
            new=AsyncMock(side_effect=RuntimeError("db down")),
        ):
            # 观测失败必须吞掉：调用方是 SSE 流的 finally
            await recorder.finish()

    async def test_error_stage_recorded(self):
        recorder = _recorder()
        recorder.attach_run_info({"error_stage": "retrieval"})

        with patch(
            "app.services.pipeline_observability._persist", new=AsyncMock()
        ) as persist:
            await recorder.finish()

        assert persist.await_args.kwargs["error_stage"] == "retrieval"
        assert persist.await_args.kwargs["status"] == RUN_FAILED


@pytest.mark.parametrize("kind", ["qa", "deep_search", "doc_gen"])
def test_kind_passthrough(kind):
    assert PipelineRecorder(user_id=uuid.uuid4(), kind=kind, input_summary="x").kind == kind


class TestRequestIdPlumbing:
    def test_finish_persists_request_id_from_run_info(self):
        """request_id 从 attach 的 run_info 取，落进 _persist 参数（详情页关联用）。"""
        from app.services.pipeline_observability import PipelineRecorder

        recorder = PipelineRecorder(user_id=uuid.uuid4(), kind="qa", input_summary="测试")
        recorder.attach_run_info({"request_id": "req-xyz", "generate_ms": 10})
        with patch(
            "app.services.pipeline_observability._persist", new=AsyncMock()
        ) as mock_persist:
            asyncio.run(recorder.finish())

        assert mock_persist.await_args.kwargs["request_id"] == "req-xyz"

    def test_finish_without_run_info_sends_none_request_id(self):
        from app.services.pipeline_observability import PipelineRecorder

        recorder = PipelineRecorder(user_id=uuid.uuid4(), kind="agent", input_summary="测试")
        with patch(
            "app.services.pipeline_observability._persist", new=AsyncMock()
        ) as mock_persist:
            asyncio.run(recorder.finish())

        assert mock_persist.await_args.kwargs["request_id"] is None
