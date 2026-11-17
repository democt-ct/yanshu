"""认证模块测试。"""

from contextlib import contextmanager
from uuid import uuid4

from jose import jwt

from app.config import get_settings
from app.services.auth_service import (
    create_access_token,
    get_password_hash,
    verify_password,
)

settings = get_settings()


class TestPasswordUtils:
    """密码工具测试。"""

    def test_password_hash(self):
        """测试密码哈希与校验。"""
        password = "password123"
        hashed = get_password_hash(password)
        assert verify_password(password, hashed)
        assert not verify_password("wrongpassword", hashed)


class TestJWT:
    """JWT 测试。"""

    def test_create_access_token(self):
        """测试 JWT 生成与解析。"""
        user_id = str(uuid4())
        token = create_access_token(user_id, "test@example.com", "student")
        assert isinstance(token, str)
        assert "." in token

        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        assert payload["sub"] == user_id
        assert payload["email"] == "test@example.com"
        assert payload["role"] == "student"


class TestCaptchaService:
    """图形验证码服务：生成/校验/一次性。"""

    def test_generate_returns_svg_and_id(self):
        from app.services.captcha_service import CAPTCHA_LENGTH, generate_captcha

        captcha_id, svg = generate_captcha()
        assert len(captcha_id) >= 16
        assert svg.startswith("<svg") and svg.endswith("</svg>")
        # SVG 中应包含 4 个字符 text 元素
        assert svg.count("<text") == CAPTCHA_LENGTH

    def test_verify_roundtrip_memory(self, monkeypatch):
        """进程内兜底存储的往返校验。"""
        from app.services import captcha_service

        monkeypatch.setattr(captcha_service, "_get_redis", lambda: None)
        monkeypatch.setattr(captcha_service, "_memory_store", {})
        captcha_id, svg = captcha_service.generate_captcha()
        # 从内存存储取答案模拟正确输入
        answer = captcha_service._memory_store[f"captcha:{captcha_id}"][0]
        assert captcha_service.verify_captcha(captcha_id, answer.upper()) is True
        # 一次性：二次校验失败
        assert captcha_service.verify_captcha(captcha_id, answer) is False

    def test_verify_rejects_missing(self):
        from app.services.captcha_service import verify_captcha

        assert verify_captcha(None, None) is False
        assert verify_captcha("", "") is False

    def test_verify_roundtrip_redis_sync_client(self, monkeypatch):
        """回归：验证码必须用同步 Redis 客户端真实写入/读取。

        历史 bug：复用异步客户端并以同步方式调用，setex/get 返回的协程
        从未被 await——写入静默丢失、校验永远失败（跑过一次搜索后全站
        无法登录）。stub 只提供同步语义：若实现再次返回协程会直接失败。
        """
        from app.services import captcha_service

        class _StubSyncRedis:
            def __init__(self):
                self.store = {}
                self.coroutines_leaked = 0

            def setex(self, key, ttl, value):
                self.store[key] = value

            def get(self, key):
                value = self.store.get(key)
                if value is None:
                    return None
                return value

            def delete(self, key):
                self.store.pop(key, None)

        stub = _StubSyncRedis()
        monkeypatch.setattr(captcha_service, "_get_redis", lambda: stub)
        monkeypatch.setattr(captcha_service, "_memory_store", {})

        captcha_id, _ = captcha_service.generate_captcha()
        # 关键断言：答案必须真实落到 Redis stub（而不是只进进程内存）
        assert f"captcha:{captcha_id}" in stub.store
        answer = stub.store[f"captcha:{captcha_id}"]
        assert captcha_service.verify_captcha(captcha_id, answer.upper()) is True
        assert f"captcha:{captcha_id}" not in stub.store  # 一次性消费

    def test_bypass_flag_skips_verification(self, monkeypatch):
        """LOGIN_CAPTCHA_DISABLED=true 时任意输入直接通过（评测专用）。"""
        from app.config import get_settings
        from app.services.captcha_service import verify_captcha

        settings = get_settings()
        monkeypatch.setattr(settings, "login_captcha_disabled", True)
        assert verify_captcha("any-id", "any-answer") is True
        assert verify_captcha(None, None) is True


class TestDemoLoginEndpoint:
    """一键体验（演示账号）登录端点：/auth/demo-login。"""

    @contextmanager
    def _client_with_demo_user(self, monkeypatch, user):
        from unittest.mock import AsyncMock, MagicMock

        from fastapi.testclient import TestClient

        from app.database import get_db
        from app.main import app
        from app.routers import auth as auth_router

        mock_db = MagicMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = user
        mock_db.execute = AsyncMock(return_value=result)

        async def _mock_get_db():
            yield mock_db

        async def _no_rate_limit(request, email=""):
            return None

        app.dependency_overrides[get_db] = _mock_get_db
        monkeypatch.setattr(auth_router, "check_login_rate_limit", _no_rate_limit)
        try:
            yield TestClient(app)
        finally:
            app.dependency_overrides.clear()

    def test_disabled_by_default_returns_unavailable(self, monkeypatch):
        """默认未开启：返回可展示提示，不种 cookie。"""
        from app.config import get_settings

        settings = get_settings()
        monkeypatch.setattr(settings, "demo_login_enabled", False)
        with self._client_with_demo_user(monkeypatch, None) as client:
            resp = client.post("/auth/demo-login")
        assert resp.status_code == 200
        assert "未开启" in resp.text
        assert "access_token" not in resp.cookies

    def test_success_sets_cookie_and_redirect(self, monkeypatch):
        """开启且账号有效：种与正常登录一致的 cookie，HX-Redirect 到工作台。"""
        from unittest.mock import MagicMock

        from app.config import get_settings

        settings = get_settings()
        monkeypatch.setattr(settings, "demo_login_enabled", True)
        monkeypatch.setattr(settings, "demo_login_email", "demo@example.com")

        user = MagicMock()
        user.id = uuid4()
        user.email = "demo@example.com"
        user.role = "user"
        user.is_active = True

        with self._client_with_demo_user(monkeypatch, user) as client:
            resp = client.post("/auth/demo-login")
        assert resp.status_code == 200
        assert resp.headers["HX-Redirect"] == "/dashboard"
        token = resp.cookies.get("access_token")
        assert token and token.count(".") == 2  # JWT 三段结构

    def test_missing_account_returns_unavailable(self, monkeypatch):
        """开启但演示账号不存在/停用：可展示提示，不种 cookie。"""
        from app.config import get_settings

        settings = get_settings()
        monkeypatch.setattr(settings, "demo_login_enabled", True)
        monkeypatch.setattr(settings, "demo_login_email", "demo@example.com")
        with self._client_with_demo_user(monkeypatch, None) as client:
            resp = client.post("/auth/demo-login")
        assert resp.status_code == 200
        assert "未开启" in resp.text
        assert "access_token" not in resp.cookies

    def test_login_page_button_follows_config(self, monkeypatch):
        """登录页按钮随配置出现/隐藏。"""
        from fastapi.testclient import TestClient

        from app.config import get_settings
        from app.main import app

        settings = get_settings()
        monkeypatch.setattr(settings, "demo_login_enabled", False)
        with TestClient(app) as client:
            assert "一键体验" not in client.get("/auth/login").text

            monkeypatch.setattr(settings, "demo_login_enabled", True)
            assert "一键体验（演示账号）" in client.get("/auth/login").text
