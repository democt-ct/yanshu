"""阶段计时器测试：记录形状、四态、异常不被吞、对账辅助。"""

import asyncio

import pytest

from app.services.stage_timer import (
    STAGE_DEGRADED,
    STAGE_FAILED,
    STAGE_TIMEOUT,
    failed_stage,
    record,
    stage,
    total_ms,
)


class TestStageContext:
    async def test_ok_records_ms_and_meta(self):
        sink: list[dict] = []
        async with stage("intent", sink=sink, route="rule"):
            await asyncio.sleep(0.01)

        assert len(sink) == 1
        item = sink[0]
        assert item["stage"] == "intent"
        assert item["status"] == "ok"
        assert item["error"] is None
        assert item["meta"] == {"route": "rule"}
        assert item["ms"] >= 9

    async def test_caller_can_mark_degraded(self):
        sink: list[dict] = []
        async with stage("embed", sink=sink) as item:
            item["status"] = STAGE_DEGRADED
            item["meta"]["fallback"] = "keyword"

        assert sink[0]["status"] == STAGE_DEGRADED
        assert sink[0]["meta"]["fallback"] == "keyword"

    async def test_exception_marks_failed_and_propagates(self):
        sink: list[dict] = []
        with pytest.raises(RuntimeError):
            async with stage("academic_search", sink=sink):
                raise RuntimeError("upstream 502")

        # 异常必须继续上抛，计时器只负责记录
        assert sink[0]["status"] == STAGE_FAILED
        assert "RuntimeError" in sink[0]["error"]
        assert "upstream 502" in sink[0]["error"]

    async def test_timeout_has_its_own_status(self):
        sink: list[dict] = []
        with pytest.raises(TimeoutError):
            async with stage("browser_search", sink=sink):
                raise TimeoutError("budget exceeded")

        assert sink[0]["status"] == STAGE_TIMEOUT

    async def test_no_sink_still_times(self):
        async with stage("persist") as item:
            pass

        assert item["stage"] == "persist"
        assert item["ms"] >= 0

    async def test_error_text_is_truncated(self):
        sink: list[dict] = []
        with pytest.raises(ValueError):
            async with stage("llm_generate", sink=sink):
                raise ValueError("x" * 500)

        assert len(sink[0]["error"]) <= 200


class TestRecord:
    def test_record_appends_pre_measured_stage(self):
        sink: list[dict] = []
        record(sink, "llm_generate", 1204.6, first_token_ms=512, tokens=88)

        assert sink[0]["stage"] == "llm_generate"
        assert sink[0]["ms"] == 1204
        assert sink[0]["status"] == "ok"
        assert sink[0]["meta"]["first_token_ms"] == 512

    def test_record_normalizes_unknown_status(self):
        sink: list[dict] = []
        record(sink, "x", 1, status="weird")

        assert sink[0]["status"] == "ok"


class TestAccounting:
    def test_total_ms_and_first_failed_stage(self):
        steps = [
            {"stage": "intent", "status": "ok", "ms": 3},
            {"stage": "academic_search", "status": "timeout", "ms": 4000},
            {"stage": "llm_generate", "status": "ok", "ms": 12000},
        ]

        assert total_ms(steps) == 16003
        assert failed_stage(steps) == "academic_search"

    def test_failed_stage_none_when_all_ok(self):
        assert failed_stage([{"stage": "a", "status": "ok", "ms": 1}]) is None
