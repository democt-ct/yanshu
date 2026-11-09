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
        # run_code 请求级决定："allowed"/"denied"。同一请求内首次询问得到结果后，
        # 后续调用不再重复打扰（自动放行或自动跳过）。
        self._run_code_decisions: dict[str, str] = {}
        # ask_user 次数（单任务上限，防模型反复追问）
        self._ask_counts: dict[str, int] = {}

    def register(self, request_id: str) -> asyncio.Queue[dict]:
        queue: asyncio.Queue[dict] = asyncio.Queue()
        self._queues[request_id] = queue
        self._seq[request_id] = 0
        self._run_code_decisions.pop(request_id, None)
        self._ask_counts.pop(request_id, None)
        return queue

    def unregister(self, request_id: str) -> None:
        self._queues.pop(request_id, None)
        self._seq.pop(request_id, None)
        self._run_code_decisions.pop(request_id, None)
        self._ask_counts.pop(request_id, None)

    def set_run_code_decision(self, request_id: str, decision: str) -> None:
        if decision in ("allowed", "denied"):
            self._run_code_decisions[request_id] = decision

    def get_run_code_decision(self, request_id: str) -> str | None:
        return self._run_code_decisions.get(request_id)

    def bump_ask_count(self, request_id: str) -> int:
        """记一次 ask_user 调用并返回累计次数（超上限由调用方拒绝）。"""
        count = self._ask_counts.get(request_id, 0) + 1
        self._ask_counts[request_id] = count
        return count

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
