"""远程登录会话（X-MOL 绑定，批次 6a-1）：服务端浏览器截图流 + 用户输入转发。

用途：让用户在网页里"直接操作"一个服务端浏览器（点、打字、拖滑块），
完成 X-MOL 登录后由后续步骤导出 storage_state。本模块只管会话本身：
取证、转发、超时关闭；登录态检测/加密存储/检索接入在 6a-2/6a-3。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any
from uuid import UUID

from playwright.async_api import async_playwright

logger = logging.getLogger(__name__)

SESSION_TTL_S = 300  # 5 分钟未完成自动关闭
FRAME_INTERVAL_S = 0.4
VIEWPORT = {"width": 1280, "height": 800}
MAX_SESSIONS_PER_USER = 1
# SSRF 防护：只允许打开这些主机（按需增补）
ALLOWED_HOSTS = {"www.x-mol.com", "x-mol.com"}

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class RemoteLoginSession:
    """单个用户的远程登录会话（浏览器 + 页面 + 输入串行化）。"""

    def __init__(self, *, user_id: UUID, url: str) -> None:
        self.id = uuid.uuid4().hex
        self.user_id = user_id
        self.url = url
        self.started = time.monotonic()
        self.closed = False
        self.page: Any = None
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=True)
        self._context = await self._browser.new_context(
            viewport=VIEWPORT, locale="zh-CN", user_agent=_UA
        )
        self.page = await self._context.new_page()
        await self.page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
        logger.info("remote login session started user=%s id=%s", self.user_id, self.id)

    def expired(self) -> bool:
        return self.closed or time.monotonic() - self.started > SESSION_TTL_S

    async def frame(self) -> bytes | None:
        """截一帧 JPEG；页面不可用时返回 None。"""
        if self.expired() or self.page is None:
            return None
        try:
            return await self.page.screenshot(type="jpeg", quality=60)
        except Exception:
            return None

    async def current_url(self) -> str:
        try:
            return self.page.url if self.page else ""
        except Exception:
            return ""

    async def _clamp(self, x: Any, y: Any) -> tuple[float, float]:
        cx = max(0.0, min(float(x), VIEWPORT["width"] - 1))
        cy = max(0.0, min(float(y), VIEWPORT["height"] - 1))
        return cx, cy

    async def dispatch(self, msg: dict[str, Any]) -> None:
        """处理一条前端输入事件（click/mouse/type/press）。"""
        if self.page is None or self.expired():
            return
        kind = str(msg.get("type") or "")
        async with self._lock:
            try:
                if kind == "click":
                    x, y = await self._clamp(msg.get("x", 0), msg.get("y", 0))
                    await self.page.mouse.click(x, y)
                elif kind in {"down", "move", "up"}:
                    x, y = await self._clamp(msg.get("x", 0), msg.get("y", 0))
                    if kind == "down":
                        await self.page.mouse.move(x, y)
                        await self.page.mouse.down()
                    elif kind == "move":
                        await self.page.mouse.move(x, y)
                    else:
                        await self.page.mouse.up()
                elif kind == "type":
                    text = str(msg.get("text") or "")[:200]
                    await self.page.keyboard.type(text, delay=20)
                elif kind == "press":
                    await self.page.keyboard.press(str(msg.get("key") or "Enter"))
            except Exception:
                logger.debug("remote login input failed kind=%s", kind, exc_info=True)

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for closer in (self._context, self._browser):
            try:
                if closer is not None:
                    await closer.close()
            except Exception:
                pass
        try:
            if self._pw is not None:
                await self._pw.stop()
        except Exception:
            pass
        logger.info("remote login session closed id=%s", self.id)


class RemoteLoginManager:
    """会话注册表：每用户单会话、超时清理。"""

    def __init__(self) -> None:
        self._sessions: dict[str, RemoteLoginSession] = {}

    def allowed(self, url: str) -> bool:
        from urllib.parse import urlparse

        try:
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"}:
                return False
            host = (parsed.hostname or "").lower()
        except Exception:
            return False
        return any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)

    async def create(self, user_id: UUID, url: str) -> RemoteLoginSession:
        await self.close_user(user_id)  # 单会话：先关旧的
        session = RemoteLoginSession(user_id=user_id, url=url)
        await session.start()
        self._sessions[session.id] = session
        return session

    def get(self, session_id: str, user_id: UUID) -> RemoteLoginSession | None:
        session = self._sessions.get(session_id)
        if session is None or session.user_id != user_id or session.expired():
            return None
        return session

    async def close_session(self, session_id: str) -> None:
        session = self._sessions.pop(session_id, None)
        if session is not None:
            await session.close()

    async def close_user(self, user_id: UUID) -> None:
        for sid in [s.id for s in self._sessions.values() if s.user_id == user_id]:
            await self.close_session(sid)


_manager = RemoteLoginManager()


def get_remote_login_manager() -> RemoteLoginManager:
    return _manager
