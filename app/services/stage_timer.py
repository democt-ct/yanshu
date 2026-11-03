"""通用阶段计时器：把一次问答/检索的每个节点耗时记录成可落库、可回看的记录。

用途见 `docs/PLAN-检索提速与Agent划线.md` 阶段 1：没有这层，异步链路就是黑盒，
"12 秒里 S2 退避占 6 秒"这种事只能靠猜。

一条记录的形状（与 `pipeline_steps` 表、`[TRACE]` 事件、前端时间线共用）：

    {"stage": "academic_search", "status": "ok", "ms": 12196,
     "error": None, "meta": {"sources": 4}}

status 四态：`ok` 成功 / `failed` 异常 / `degraded` 有结果但降级 / `timeout` 超时。
降级由调用方在块内显式标注：

    async with stage("academic_search", sink=steps) as item:
        result = await search()
        if result["degraded"]:
            item["status"] = "degraded"

异常不会被吞：计时器只负责记录，然后把异常原样抛出。
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, MutableSequence
from contextlib import asynccontextmanager
from typing import Any

# 与前端时间线、pipeline_steps.status 保持同一套取值。
STAGE_OK = "ok"
STAGE_FAILED = "failed"
STAGE_DEGRADED = "degraded"
STAGE_TIMEOUT = "timeout"

STAGE_STATUSES = frozenset({STAGE_OK, STAGE_FAILED, STAGE_DEGRADED, STAGE_TIMEOUT})

# 错误文案上限：只保留异常类型与简短信息，避免把堆栈或供应商响应带进库和前端。
_ERROR_MAX_CHARS = 200

StageSink = MutableSequence[dict[str, Any]]


def _new_record(name: str, meta: dict[str, Any]) -> dict[str, Any]:
    return {"stage": name, "status": STAGE_OK, "ms": 0, "error": None, "meta": dict(meta)}


def _error_text(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}".strip()
    return text[:_ERROR_MAX_CHARS]


def record(
    sink: StageSink | None,
    name: str,
    ms: float,
    *,
    status: str = STAGE_OK,
    error: str | None = None,
    **meta: Any,
) -> dict[str, Any]:
    """为已经自行计时的节点补一条记录（如 agent_loop 已算好 elapsed_ms）。"""
    item = _new_record(name, meta)
    item["ms"] = max(0, int(ms))
    item["status"] = status if status in STAGE_STATUSES else STAGE_OK
    item["error"] = error[:_ERROR_MAX_CHARS] if error else None
    if sink is not None:
        sink.append(item)
    return item


@asynccontextmanager
async def stage(
    name: str,
    *,
    sink: StageSink | None = None,
    **meta: Any,
) -> AsyncIterator[dict[str, Any]]:
    """记录一个阶段块的耗时与结果。

    ```python
    async with stage("local_retrieve", sink=steps) as item:
        items = await retrieve_context(...)
        item["meta"]["chunks"] = len(items)
    ```

    sink 为 None 时照常计时但不落盘（便于只关心日志的节点）。
    """
    item = _new_record(name, meta)
    started = time.perf_counter()
    try:
        yield item
    except TimeoutError as exc:
        item["status"] = STAGE_TIMEOUT
        item["error"] = _error_text(exc)
        raise
    except Exception as exc:  # noqa: BLE001 - 只记录，异常继续上抛
        item["status"] = STAGE_FAILED
        item["error"] = _error_text(exc)
        raise
    finally:
        item["ms"] = max(0, int((time.perf_counter() - started) * 1000))
        if sink is not None:
            sink.append(item)


def total_ms(steps: list[dict[str, Any]]) -> int:
    """所有阶段之和。用于和端到端耗时对账（差额就是没埋点的地方）。"""
    return sum(int(step.get("ms") or 0) for step in steps)


def failed_stage(steps: list[dict[str, Any]]) -> str | None:
    """第一个失败/超时的阶段名，供 `error_stage` 落库与前端高亮。"""
    for step in steps:
        if step.get("status") in {STAGE_FAILED, STAGE_TIMEOUT}:
            return str(step.get("stage") or "") or None
    return None
