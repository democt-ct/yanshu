"""用户回复服务（回路批次4）：ask_user 挂起等待用户点选项，任意文本回填。

与 ConfirmSignalService 同构，但 payload 是用户选择的文本而非布尔。
"""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


class UserReplyService:
    def __init__(self) -> None:
        self._events: dict[str, asyncio.Event] = {}
        self._replies: dict[str, str] = {}

    async def wait(self, key: str, timeout_s: float) -> str | None:
        """等待用户选择；超时返回 None（调用方回喂"用户未响应"）。"""
        event = asyncio.Event()
        self._events[key] = event
        self._replies.pop(key, None)
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout_s)
            return self._replies.get(key)
        except TimeoutError:
            logger.info("user reply timeout key=%s（%ss 未响应）", key, timeout_s)
            return None
        finally:
            self._events.pop(key, None)

    def resolve(self, key: str, choice: str) -> bool:
        event = self._events.get(key)
        if event is None:
            return False
        self._replies[key] = choice
        event.set()
        return True


_user_reply_service = UserReplyService()


def get_user_reply_service() -> UserReplyService:
    return _user_reply_service
