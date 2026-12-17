"""后台解耦 SSE 流式代理（支持切页面不断连 + 多会话并行运行）。

核心职责：
1. 将聊天流生成器（_qa_event_stream / _agent_event_stream）托管到独立后台
   asyncio.Task 中执行，彻底解除与单次 HTTP 连接生命周期的绑定；
   - 用户切换页面、切去其他会话或刷新浏览器时，仅关闭前端 SSE 订阅连接，
     后台任务继续运行直到完成并落库；
   - 只有用户显式点击「停止」触发 StopSignal 时才中止后台任务。
2. 每个事件帧同时写入内存缓冲与 Redis sse_replay，支持同进程零延迟实时订阅
   与断线/切回后按 last_event_id 无损续播。
3. 维护每用户当前活跃后台任务表（默认单用户最多 5 个会话同时并行），
   供前端展示左侧会话运行中状态点与切回自动续接。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any

from app.services.sse_replay import append_frame, read_after

logger = logging.getLogger(__name__)

MAX_CONCURRENT_RUNS_PER_USER = 5
_MAX_MEM_FRAMES = 4000
_FINISHED_TTL_S = 180.0


@dataclass
class ActiveStreamRun:
    request_id: str
    user_id: str
    conversation_id: str
    mode: str
    started_at: float = field(default_factory=time.time)
    frames: deque[tuple[int, str]] = field(default_factory=lambda: deque(maxlen=_MAX_MEM_FRAMES))
    seq: int = 0
    done: bool = False
    finished_at: float | None = None
    notify: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None


_runs: dict[str, ActiveStreamRun] = {}


def _gc_finished() -> None:
    """清理已结束超过 _FINISHED_TTL_S 的内存缓冲（Redis 仍保留 15 分钟）。"""
    now = time.time()
    expired = [
        rid
        for rid, run in _runs.items()
        if run.done and run.finished_at is not None and (now - run.finished_at) > _FINISHED_TTL_S
    ]
    for rid in expired:
        _runs.pop(rid, None)


def count_user_active_runs(user_id: str) -> int:
    _gc_finished()
    uid = str(user_id)
    return sum(1 for r in _runs.values() if r.user_id == uid and not r.done)


def list_active_runs(user_id: str) -> list[dict[str, Any]]:
    """返回指定用户当前正在后台运行的全部会话列表。"""
    _gc_finished()
    uid = str(user_id)
    items = [
        {
            "request_id": r.request_id,
            "conversation_id": r.conversation_id,
            "mode": r.mode,
            "started_at": r.started_at,
            "last_seq": r.seq,
        }
        for r in _runs.values()
        if r.user_id == uid and not r.done
    ]
    items.sort(key=lambda x: x["started_at"], reverse=True)
    return items


def get_active_run_for_conversation(user_id: str, conversation_id: str) -> ActiveStreamRun | None:
    _gc_finished()
    uid = str(user_id)
    cid = str(conversation_id)
    for r in _runs.values():
        if r.user_id == uid and r.conversation_id == cid and not r.done:
            return r
    return None


def start_detached_stream(
    *,
    request_id: str,
    user_id: str,
    conversation_id: str,
    mode: str,
    generator: AsyncGenerator[str, None],
) -> ActiveStreamRun:
    """启动独立后台协程消费 generator 并广播事件帧。"""
    _gc_finished()
    run = ActiveStreamRun(
        request_id=request_id,
        user_id=str(user_id),
        conversation_id=str(conversation_id),
        mode=str(mode or "chat"),
    )
    _runs[request_id] = run

    async def _pump() -> None:
        try:
            async for chunk in generator:
                if not chunk:
                    continue
                redis_seq = append_frame(request_id, chunk)
                run.seq = redis_seq if redis_seq is not None else (run.seq + 1)
                run.frames.append((run.seq, chunk))
                run.notify.set()
                run.notify = asyncio.Event()
        except asyncio.CancelledError:
            logger.info("后台流任务被取消 request_id=%s", request_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("后台流任务异常 request_id=%s", request_id)
            err_frame = f"data: [ERROR] 生成中断：{exc}\n\n"
            done_frame = "data: [DONE]\n\n"
            for f in (err_frame, done_frame):
                redis_seq = append_frame(request_id, f)
                run.seq = redis_seq if redis_seq is not None else (run.seq + 1)
                run.frames.append((run.seq, f))
            run.notify.set()
            run.notify = asyncio.Event()
        finally:
            run.done = True
            run.finished_at = time.time()
            run.notify.set()

    run.task = asyncio.create_task(_pump(), name=f"chat-stream-{request_id[:8]}")
    return run


async def subscribe(
    request_id: str,
    last_event_id: int = 0,
    *,
    idle_timeout_s: float = 30.0,
) -> AsyncGenerator[str, None]:
    """订阅某次后台运行的事件流（客户端断开仅退出订阅，绝不中断后台任务）。"""
    cursor = max(0, int(last_event_id))
    run = _runs.get(request_id)

    if run is not None:
        while True:
            batch = [(seq, frame) for seq, frame in list(run.frames) if seq > cursor]
            for seq, frame in batch:
                cursor = seq
                yield f"id: {seq}\n{frame}"
                if "[DONE]" in frame or "[ERROR]" in frame:
                    return
            if run.done:
                return
            wait_ev = run.notify
            try:
                await asyncio.wait_for(wait_ev.wait(), timeout=15.0)
            except TimeoutError:
                # 发送 SSE 注释心跳，防止代理/浏览器静默断开
                yield ": keepalive\n\n"
        return

    # 内存里未命中（如进程重启后或已过期）：回退读 Redis sse_replay
    last_growth = time.monotonic()
    deadline = time.monotonic() + 600.0
    while True:
        frames = read_after(request_id, cursor)
        for seq, frame in frames:
            cursor = seq
            last_growth = time.monotonic()
            yield f"id: {seq}\n{frame}"
            if "[DONE]" in frame or "[ERROR]" in frame:
                return
        if time.monotonic() > deadline or (time.monotonic() - last_growth) > idle_timeout_s:
            return
        await asyncio.sleep(0.3)
