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
