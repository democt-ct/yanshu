"""认证模块测试。"""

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
