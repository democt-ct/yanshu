"""工具审批事件桥（P2）：内部工具端点 → 聊天 SSE 的进程内通道。

DSH 通过 MCP 调 run_code 时，内部端点不是聊天请求本身，无法直接 yield 帧。
这里按聊天 request_id 注册队列：端点投递"请确认"事件，聊天流轮询取出并推给
前端；用户点允许/拒绝后走现有 confirm_signal_service 唤醒端点。
"""

from __future__ import annotations

import asyncio


class ToolGate:
    def __init__(self) -> None:
        self._queues: dict[str, asyncio.Queue[dict]] = {}
        self._seq: dict[str, int] = {}

    def register(self, request_id: str) -> asyncio.Queue[dict]:
        queue: asyncio.Queue[dict] = asyncio.Queue()
        self._queues[request_id] = queue
        self._seq[request_id] = 0
        return queue

    def unregister(self, request_id: str) -> None:
        self._queues.pop(request_id, None)
        self._seq.pop(request_id, None)

    def next_seq(self, request_id: str) -> int:
        self._seq[request_id] = self._seq.get(request_id, 0) + 1
        return self._seq[request_id]

    def publish(self, request_id: str, event: dict) -> bool:
        queue = self._queues.get(request_id)
        if queue is None:
            return False
        queue.put_nowait(event)
        return True


_gate = ToolGate()


def get_tool_gate() -> ToolGate:
    return _gate
