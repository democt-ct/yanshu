"""流水线运行记录：把一次问答的阶段耗时写进 `pipeline_runs` / `pipeline_steps`。

与 `app.services.stage_timer` 的分工：
- `stage_timer` 只负责"量"（产出 `{stage, status, ms, error, meta}`）；
- 本模块负责"存"（一次任务一条 run、每个节点一条 step）。

设计约束：
- **观测永远不能影响回答**：任何写库异常只记 warning，不向上抛；
- 只在任务结束时一次性落库（一个事务），避免请求中途多开事务与连接；
  代价是进程被强杀时这次任务不留记录（留待后续做心跳）。

入口：`PipelineRecorder`。问答链路的用法见 `app/routers/chat.py::_qa_event_stream`。
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from app.database import AsyncSessionLocal
from app.models.pipeline import PipelineRun, PipelineStep
from app.services.stage_timer import (
    STAGE_DEGRADED,
    STAGE_FAILED,
    STAGE_OK,
    failed_stage,
    record,
    total_ms,
)

logger = logging.getLogger(__name__)

# run_status 取值（与 qa_runs.status 对齐，少一个 retrieval_failed → failed + error_stage）
RUN_COMPLETED = "completed"
RUN_STOPPED = "stopped"
RUN_FAILED = "failed"


class PipelineRecorder:
    """一次任务的阶段收集器：随时 add，结束时 finish 落库。

    ```python
    recorder = PipelineRecorder(user_id=..., kind="qa", input_summary=query)
    async with stage("intent", sink=recorder.steps) as item:
        ...
    await recorder.finish()
    ```
    """

    def __init__(self, *, user_id: uuid.UUID, kind: str, input_summary: str | None) -> None:
        self.user_id = user_id
        self.kind = kind
        self.input_summary = (input_summary or "")[:200]
        self.steps: list[dict[str, Any]] = []
        # 问答链路把 run_info 挂上来，finish 时从里面补生成/校验/落库三段
        self.run_info: dict[str, Any] | None = None
        self.started = time.perf_counter()
        self.stopped = False
        self._finished = False

    def attach_run_info(self, run_info: dict[str, Any]) -> None:
        self.run_info = run_info

    def mark_stopped(self) -> None:
        self.stopped = True

    def _steps_from_run_info(self) -> list[dict[str, Any]]:
        """补齐在 rag_service/落库层测得的三个节点。

        这些耗时已经在 `run_info` 里（生成循环、校验调用、消息落库），
        再穿一层 sink 会改动 rag_service 的签名，所以在这里统一转成 step。
        """
        info = self.run_info or {}
        derived: list[dict[str, Any]] = []

        generate_ms = info.get("generate_ms")
        if generate_ms is not None:
            status = STAGE_FAILED if info.get("error_stage") == "generation" else STAGE_OK
            derived.append(
                {
                    "stage": "llm_generate",
                    "status": status,
                    "ms": int(generate_ms),
                    "error": None,
                    "meta": {
                        "first_token_ms": info.get("first_token_ms"),
                        "answer_mode": info.get("answer_mode"),
                        "model": info.get("model"),
                        "answer_chars": info.get("answer_chars"),
                    },
                }
            )

        validate_ms = info.get("validate_ms")
        if validate_ms is not None:
            issues = info.get("issues") or []
            derived.append(
                {
                    "stage": "llm_validate",
                    "status": STAGE_DEGRADED if issues else STAGE_OK,
                    "ms": int(validate_ms),
                    "error": None,
                    # 校验不通过不算失败，但要在时间线上看得见并可展开看问题列表；
                    # escalation_suggested 是升级评测第四桶（该升级未升级）的数据来源
                    "meta": {
                        "issue_count": len(issues),
                        "issues": issues,
                        "escalation_suggested": bool(info.get("escalation_suggested")),
                    },
                }
            )

        persist_ms = info.get("persist_ms")
        if persist_ms is not None:
            derived.append(
                {
                    "stage": "persist",
                    "status": STAGE_FAILED if info.get("error_stage") == "persist" else STAGE_OK,
                    "ms": int(persist_ms),
                    "error": None,
                    "meta": {},
                }
            )
        return derived

    def collect(self) -> list[dict[str, Any]]:
        return [*self.steps, *self._steps_from_run_info()]

    def _status(self, steps: list[dict[str, Any]]) -> str:
        info = self.run_info or {}
        if info.get("error_stage"):
            return RUN_FAILED
        if self.stopped:
            return RUN_STOPPED
        return RUN_COMPLETED

    async def finish(self) -> None:
        """落库并在状态上标明失败环节；重复调用安全，异常一律吞掉。"""
        if self._finished:
            return
        self._finished = True
        try:
            steps = self.collect()
            status = self._status(steps)
            error_stage = (self.run_info or {}).get("error_stage") or failed_stage(steps)
            total = int((time.perf_counter() - self.started) * 1000)
            await _persist(
                user_id=self.user_id,
                kind=self.kind,
                status=status,
                total_ms=total,
                input_summary=self.input_summary,
                error_stage=error_stage,
                steps=steps,
                request_id=(self.run_info or {}).get("request_id"),
            )
            logger.info(
                "pipeline_run kind=%s status=%s total_ms=%d steps=%d sum_ms=%d",
                self.kind,
                status,
                total,
                len(steps),
                total_ms(steps),
            )
        except Exception:  # noqa: BLE001 - 观测失败绝不打断回答
            logger.warning("pipeline_run 落库失败（不影响回答）", exc_info=True)


def add_measured_step(
    sink: list[dict[str, Any]], name: str, ms: float, **meta: Any
) -> dict[str, Any]:
    """把一个已在别处计时的节点补进 sink（如投机 embedding）。"""
    return record(sink, name, ms, **meta)


async def _persist(
    *,
    user_id: uuid.UUID,
    kind: str,
    status: str,
    total_ms: int,
    input_summary: str,
    error_stage: str | None,
    steps: list[dict[str, Any]],
    request_id: str | None = None,
) -> None:
    async with AsyncSessionLocal() as session:
        run = PipelineRun(
            user_id=user_id,
            kind=kind,
            status=status,
            total_ms=total_ms,
            input_summary=input_summary or None,
            error_stage=error_stage,
            request_id=request_id,
        )
        session.add(run)
        await session.flush()
        for seq, step in enumerate(steps):
            session.add(
                PipelineStep(
                    run_id=run.id,
                    seq=seq,
                    stage=str(step.get("stage") or "unknown"),
                    status=str(step.get("status") or STAGE_OK),
                    ms=int(step.get("ms") or 0),
                    error=step.get("error"),
                    meta=dict(step.get("meta") or {}),
                )
            )
        await session.commit()
