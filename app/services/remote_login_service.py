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

# 登录完成检测（6a-2）：URL 出现登录特征 / 密码框可见 → 认为"到过登录页"；
# 之后离开登录页且鉴权类 cookie 有变化，或出现新的鉴权 cookie → 判定登录成功。
LOGIN_URL_HINTS = ("login", "signin", "sign-in", "passport", "auth")
AUTH_COOKIE_HINTS = (
    "session", "sess", "token", "auth", "login", "uid",
    "user", "member", "account", "ticket", "jwt",
)
NON_AUTH_COOKIE_PREFIXES = (
    "_ga", "_gid", "_gat", "hm_", "cnzz", "bd_", "sd_",
    "sensor", "hjsdk", "ssxmod", "acw",
)
_PASSWORD_CHECK_INTERVAL_S = 1.0

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _looks_like_login_url(url: str) -> bool:
    lowered = (url or "").lower()
    return any(hint in lowered for hint in LOGIN_URL_HINTS)


def _is_auth_cookie(name: str) -> bool:
    lowered = (name or "").lower()
    if lowered.startswith(NON_AUTH_COOKIE_PREFIXES):
        return False
    return any(hint in lowered for hint in AUTH_COOKIE_HINTS)


def evaluate_login_state(
    *,
    url: str,
    cookies: list[dict[str, Any]],
    baseline: dict[str, str],
    saw_login_page: bool,
    on_login_page: bool,
) -> dict[str, Any]:
    """纯函数：根据 URL / cookie 变化判断是否完成登录。

    返回 logged_in、reason（cookie / left_login / 空）与更新后的 saw_login_page。
    规则保守：只有"新出现的鉴权 cookie"或"离开登录页且鉴权 cookie 值变化"才算成功，
    避免用户只是浏览登录页再返回也被误判。
    """
    current = {
        str(c.get("name") or ""): str(c.get("value") or "")
        for c in cookies
        if str(c.get("name") or "")
    }
    new_auth = any(
        value and _is_auth_cookie(name) and name not in baseline
        for name, value in current.items()
    )
    changed_auth = any(
        value and _is_auth_cookie(name) and name in baseline
        and value != baseline[name]
        for name, value in current.items()
    )
    left_login = saw_login_page and not on_login_page

    if new_auth:
        return {"logged_in": True, "reason": "cookie", "saw_login_page": True}
    if left_login and changed_auth:
        return {
            "logged_in": True,
            "reason": "left_login",
            "saw_login_page": True,
        }
    return {
        "logged_in": False,
        "reason": "",
        "saw_login_page": saw_login_page or on_login_page,
    }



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
        # 登录检测基线：匿名访问时已有的 cookie 名称/值
        self._baseline_cookies: dict[str, str] = {}
        self._saw_login_page = False
        self._last_password_check = 0.0
        # 站点接口登录确认缓存（时间戳, 结果），限频避免每帧都打接口
        self._last_confirm_check: tuple[float, bool | None] | None = None
        # 诊断日志限频（绑定失败时能从日志看出卡在哪个判定）
        self._last_poll_log = 0.0

    async def start(self) -> None:
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        self._context = await self._browser.new_context(
            viewport=VIEWPORT, locale="zh-CN", user_agent=_UA
        )
        # 与浏览器检索同一套基础指纹伪装：滑块验证会检查 webdriver 标记
        await self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        self.page = await self._context.new_page()
        await self.page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
        try:
            cookies = await self._context.cookies()
            self._baseline_cookies = {
                str(c.get("name") or ""): str(c.get("value") or "")
                for c in cookies
                if c.get("name")
            }
        except Exception:
            self._baseline_cookies = {}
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

    async def _site_login_confirmed(self) -> bool | None:
        """站点自身接口确认登录（X-MOL：getLoginUser）。

        匿名访问也会拿到普通会话 cookie（x-sessionId-u 名称含 "session"），
        仅靠 cookie 名启发式会把匿名态误判成登录成功——2026-11-14 实测：
        绑定提示成功，但 X-MOL 接口返回"用户未登录"、检索结果恒为 0。
        命中允许域名时用站点接口做权威确认；其他站点或请求异常返回 None
        （回退到原有启发式判定）。
        """
        page = self.page
        if page is None:
            return None
        now = time.monotonic()
        if self._last_confirm_check and now - self._last_confirm_check[0] < 2.0:
            return self._last_confirm_check[1]
        result: bool | None = None
        try:
            from urllib.parse import urlparse

            host = (urlparse(page.url).hostname or "").lower()
            if host.endswith("x-mol.com"):
                value = await page.evaluate(
                    """async () => {
                        try {
                            const r = await fetch('/spaceApi/next/user/getLoginUser',
                                                  {credentials: 'include'});
                            const data = await r.json();
                            return !!(data && data.success === true);
                        } catch (e) { return null; }
                    }"""
                )
                if value is not None:
                    result = bool(value)
        except Exception:
            result = None
        self._last_confirm_check = (now, result)
        return result

    async def login_state(self) -> dict[str, Any]:
        """检测当前页面是否已完成登录（URL/cookie/密码框三路信号）。"""
        if self.expired() or self.page is None:
            return {"logged_in": False, "reason": "closed", "url": ""}
        url = await self.current_url()
        on_login_page = _looks_like_login_url(url)
        now = time.monotonic()
        if not on_login_page and now - self._last_password_check >= _PASSWORD_CHECK_INTERVAL_S:
            # 登录框可能是弹层而非独立页面：低频看一眼密码框，避免拖慢帧推送
            self._last_password_check = now
            try:
                on_login_page = await self.page.locator(
                    "input[type='password']"
                ).first.is_visible(timeout=150)
            except Exception:
                on_login_page = False
        cookies: list[dict[str, Any]] = []
        if self._context is not None:
            try:
                cookies = await self._context.cookies()
            except Exception:
                cookies = []
        outcome = evaluate_login_state(
            url=url,
            cookies=cookies,
            baseline=self._baseline_cookies,
            saw_login_page=self._saw_login_page,
            on_login_page=on_login_page,
        )
        self._saw_login_page = bool(outcome["saw_login_page"])
        logged_in = bool(outcome["logged_in"])
        confirmed: bool | None = None
        if logged_in:
            # 权威确认：cookie 启发式只当触发器，站点接口说没登录就不算成功
            confirmed = await self._site_login_confirmed()
            if confirmed is False:
                logged_in = False
        # 诊断日志（限频 3s）：绑定失败时能看出卡在 URL/cookie 还是站点确认
        now = time.monotonic()
        if now - self._last_poll_log >= 3.0:
            self._last_poll_log = now
            logger.info(
                "remote login poll id=%s url=%s heur=%s confirmed=%s logged_in=%s",
                self.id,
                url[:90],
                outcome["logged_in"],
                confirmed,
                logged_in,
            )
        return {
            "logged_in": logged_in,
            "reason": str(outcome["reason"]),
            "url": url,
        }

    async def storage_state(self) -> dict[str, Any] | None:
        """导出 Playwright storage_state（cookie + localStorage），供加密存库。"""
        if self.expired() or self._context is None:
            return None
        try:
            return await self._context.storage_state()
        except Exception:
            logger.warning("remote login storage_state export failed id=%s", self.id)
            return None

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
                elif kind == "wheel":
                    dx = max(-2000.0, min(float(msg.get("dx", 0)), 2000.0))
                    dy = max(-2000.0, min(float(msg.get("dy", 0)), 2000.0))
                    await self.page.mouse.wheel(dx, dy)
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
