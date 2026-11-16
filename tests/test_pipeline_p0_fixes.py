"""P0 修复回归：深度研究不写假记录 + 观测数据保留策略。"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from app.routers.chat import _sync_deep_phases_to_recorder
from app.services.pipeline_observability import PipelineRecorder


class TestDeepPhaseSync:
    def test_phases_become_steps_with_real_ms(self):
        recorder = PipelineRecorder(user_id=uuid.uuid4(), kind="deep_search", input_summary="q")
        phases = [
            {"phase": "planning", "elapsed_ms": 5124, "queries": ["a", "b"], "fallback": False},
            {"phase": "retrieving", "elapsed_ms": 12000, "sources": [{"id": "openalex"}]},
            {"phase": "writing", "elapsed_ms": 14185},
        ]

        _sync_deep_phases_to_recorder(recorder, phases)

        assert [s["stage"] for s in recorder.steps] == ["plan", "retrieve", "write"]
        assert [s["ms"] for s in recorder.steps] == [5124, 12000, 14185]
        assert recorder.steps[0]["meta"] == {"fallback": False}
        assert recorder.steps[1]["meta"] == {"sources": 1}

    def test_degraded_writing_keeps_status(self):
        recorder = PipelineRecorder(user_id=uuid.uuid4(), kind="deep_search", input_summary="q")
        phases = [{"phase": "writing", "elapsed_ms": 900, "status": "degraded"}]

        _sync_deep_phases_to_recorder(recorder, phases)

        assert recorder.steps[0]["status"] == "degraded"

    def test_none_recorder_is_noop(self):
        _sync_deep_phases_to_recorder(None, [{"phase": "planning", "elapsed_ms": 1}])

    def test_resync_does_not_duplicate(self):
        """取消后重试同步：clear 先行，不会叠出两份步骤。"""
        recorder = PipelineRecorder(user_id=uuid.uuid4(), kind="deep_search", input_summary="q")
        phases = [{"phase": "planning", "elapsed_ms": 10}]

        _sync_deep_phases_to_recorder(recorder, phases)
        _sync_deep_phases_to_recorder(recorder, phases)

        assert len(recorder.steps) == 1


class TestKindSelection:
    def test_deep_mode_uses_deep_search_kind(self):
        """外层按 mode 选 kind——深度研究不再被记成"问答"。"""
        import inspect

        from app.routers.chat import _qa_event_stream

        source = inspect.getsource(_qa_event_stream)
        # 模块 C 起改为映射表：deep_search / agent 各归其位，默认 qa
        assert '"deep": "deep_search"' in source
        assert '"agent": "agent"' in source


class TestPipelineRetention:
    async def test_purge_deletes_only_expired_runs(self):
        from app.tasks.pipeline_tasks import _purge_async

        cutoff_holder: dict = {}

        async def _scalar(stmt):
            return 3

        result = MagicMock()
        result.rowcount = 3

        async def _execute(stmt):
            # 捕获 delete 语句里的 cutoff，验证保留期边界
            cutoff_holder["where"] = str(stmt)
            return result

        session = MagicMock()
        session.scalar = AsyncMock(side_effect=_scalar)
        session.execute = AsyncMock(side_effect=_execute)
        session.commit = AsyncMock()

        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=session)
        cm.__aexit__ = AsyncMock(return_value=False)

        engine = MagicMock()
        engine.dispose = AsyncMock()
        with (
            patch(
                "app.tasks.pipeline_tasks.create_fresh_engine",
                return_value=engine,
            ),
            patch(
                "app.tasks.pipeline_tasks.async_sessionmaker",
                return_value=MagicMock(return_value=cm),
            ),
        ):
            stats = await _purge_async()

        assert stats == {"runs": 3}
        assert "created_at" in cutoff_holder["where"]
        session.commit.assert_awaited_once()
        engine.dispose.assert_awaited_once()

    def test_beat_schedule_registered(self):
        from app.tasks.celery_app import celery_app

        entry = celery_app.conf.beat_schedule.get("purge-pipeline-history-daily")
        assert entry is not None
        assert entry["task"] == "app.tasks.pipeline_tasks.purge_pipeline_history"
