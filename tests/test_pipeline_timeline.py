"""执行时间线（1.5）：[STEPS] 事件与消息 meta 里都要带每步耗时。"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.routers.chat import _stream_answer_for_conversation
from app.services.pipeline_observability import PipelineRecorder
from app.services.stage_timer import record


def _recorder() -> PipelineRecorder:
    recorder = PipelineRecorder(
        user_id=uuid.uuid4(), kind="qa", input_summary="YOLOv8 有哪些改进？"
    )
    record(recorder.steps, "intent", 3, route="rule")
    record(recorder.steps, "retrieve", 436, chunks=6)
    recorder.attach_run_info(
        {
            "generate_ms": 14000,
            "first_token_ms": 5000,
            "validate_ms": 21000,
            "persist_ms": 120,
            "answer_mode": "rag",
            "issues": [],
        }
    )
    return recorder


async def _fake_stream_answer(*args, **kwargs):
    yield "回答正文"


async def _collect(recorder: PipelineRecorder, run_info: dict) -> tuple[str, dict]:
    saved: dict = {}

    async def _fake_add_message(session, conversation_id, role, content, **kwargs):
        saved.update(kwargs.get("meta") or {})
        return SimpleNamespace(id=uuid.uuid4())

    with patch("app.routers.chat.stream_answer", new=_fake_stream_answer), patch(
        "app.routers.chat.add_message", new=AsyncMock(side_effect=_fake_add_message)
    ):
        chunks = [
            chunk
            async for chunk in _stream_answer_for_conversation(
                uuid.uuid4(),
                "YOLOv8 有哪些改进？",
                [],
                [],
                run_info=run_info,
                pipeline_recorder=recorder,
            )
        ]
    return "".join(chunks), saved


class TestStepsEvent:
    async def test_emits_steps_before_done(self):
        recorder = _recorder()
        output, _ = await _collect(recorder, {"t0": None})

        assert "[STEPS]" in output
        assert output.index("[STEPS]") < output.index("[DONE]")

    async def test_payload_carries_stage_and_ms(self):
        recorder = _recorder()
        output, _ = await _collect(recorder, {"t0": None})

        raw = output.split("[STEPS] ", 1)[1].split("\n\n", 1)[0]
        payload = json.loads(raw)
        stages = [step["stage"] for step in payload["steps"]]

        assert stages == [
            "intent",
            "retrieve",
            "llm_generate",
            "llm_validate",
            "persist",
        ]
        assert payload["steps"][0]["ms"] == 3
        assert payload["total_ms"] >= 0

    async def test_message_meta_keeps_steps_for_history(self):
        recorder = _recorder()
        _, meta = await _collect(recorder, {"t0": None})

        assert meta.get("mode") == "chat"
        assert [s["stage"] for s in meta["pipeline_steps"]][:2] == ["intent", "retrieve"]

    async def test_no_recorder_means_no_steps_event(self):
        output, _ = await _collect_without_recorder()
        assert "[STEPS]" not in output
        assert "[DONE]" in output


async def _collect_without_recorder() -> tuple[str, dict]:
    with patch("app.routers.chat.stream_answer", new=_fake_stream_answer), patch(
        "app.routers.chat.add_message",
        new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
    ):
        chunks = [
            chunk
            async for chunk in _stream_answer_for_conversation(
                uuid.uuid4(), "q", [], [], run_info={"t0": None}
            )
        ]
    return "".join(chunks), {}


@pytest.mark.parametrize("status", ["failed", "timeout", "degraded"])
def test_frontend_labels_cover_all_statuses(status):
    """前端按 status 上色，四种状态都要能在时间线里区分。"""
    from app.services.stage_timer import STAGE_STATUSES

    assert status in STAGE_STATUSES
