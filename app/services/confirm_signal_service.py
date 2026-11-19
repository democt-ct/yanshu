"""工具执行确认服务（PLAN-PPT 批次2）：重型工具（run_code）执行前等用户批准。

机制与 stop_signal_service 同构：按 request_id 登记/触发，进程内事件。
- wait(request_id, timeout_s)：agent 循环在调 run_code 前挂起等待；
  超时（默认 120s）视为拒绝，返回 False——不中断循环，工具记"未确认跳过"。
- resolve(request_id, allow)：SSE 确认接口调用，用户点了允许/拒绝。
- 等待时长由调用方测量并计入 pause_tracker，从 180s 执行预算中扣除
  （用户思考不该烧执行预算）。
"""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)

DEFAULT_CONFIRM_TIMEOUT_S = 120.0


class ConfirmSignalService:
    """一次 agent 任务内若干"待确认工具调用"的登记簿。"""

    def __init__(self) -> None:
        self._events: dict[str, asyncio.Event] = {}
        self._results: dict[str, bool] = {}

    async def wait(self, request_id: str, timeout_s: float = DEFAULT_CONFIRM_TIMEOUT_S) -> bool:
        """等待用户对 request_id 的确认；超时视为拒绝。"""
        event = asyncio.Event()
        self._events[request_id] = event
        self._results.pop(request_id, None)
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout_s)
            return self._results.get(request_id, False)
        except TimeoutError:
            logger.info("confirm timeout request_id=%s（%ss 未响应，按拒绝处理）", request_id, timeout_s)
            return False
        finally:
            self._events.pop(request_id, None)

    def resolve(self, request_id: str, allow: bool) -> bool:
        """用户点击允许/拒绝；没有对应等待时返回 False（重复点击/过期请求）。"""
        event = self._events.get(request_id)
        if event is None:
            return False
        self._results[request_id] = allow
        event.set()
        return True

    def resolve_any(self, request_id: str, allow: bool) -> str | None:
        """按 request_id 前缀兜底解析（序号缺失/不一致时用）。

        仅当该请求下恰好只有一个待确认项时生效，避免误确认；返回命中的完整 key。
        """
        keys = [
            key
            for key in self._events
            if key == request_id or key.startswith(request_id + ":")
        ]
        if len(keys) != 1:
            return None
        key = keys[0]
        event = self._events.get(key)
        if event is None:
            return None
        self._results[key] = allow
        event.set()
        return key


_confirm_service = ConfirmSignalService()


def get_confirm_signal_service() -> ConfirmSignalService:
    return _confirm_service
