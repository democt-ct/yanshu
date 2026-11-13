"""限流服务测试：每用户每日问答额度（A期）。

流式/登录/注册限流因依赖 Redis 滑动窗口，行为由集成环境验证；
此处覆盖额度逻辑本身（超限 429 / 管理员豁免 / 0=不限）。
"""

from unittest.mock import MagicMock

import pytest


class TestDailyChatQuota:
    """每用户每日问答额度（A期）。"""

    @pytest.mark.asyncio
    async def test_blocks_after_limit(self, monkeypatch):
        from fastapi import HTTPException

        from app.config import get_settings
        from app.services import rate_limit_service as svc

        monkeypatch.setattr(get_settings(), "user_daily_chat_limit", 2)
        monkeypatch.setattr(
            svc, "_daily_chat_limiter", svc.MemoryRateLimiter(window_seconds=86400)
        )
        request = MagicMock()
        # 前两次放行，第三次 429
        await svc.check_daily_chat_quota(request, "u-quota")
        await svc.check_daily_chat_quota(request, "u-quota")
        with pytest.raises(HTTPException) as exc:
            await svc.check_daily_chat_quota(request, "u-quota")
        assert exc.value.status_code == 429
        assert "额度已用完" in exc.value.detail

    @pytest.mark.asyncio
    async def test_admin_exempt_and_zero_unlimited(self, monkeypatch):
        from app.config import get_settings
        from app.services import rate_limit_service as svc

        request = MagicMock()
        # 管理员豁免（即使额度 1 也放行）
        monkeypatch.setattr(get_settings(), "user_daily_chat_limit", 1)
        monkeypatch.setattr(
            svc, "_daily_chat_limiter", svc.MemoryRateLimiter(window_seconds=86400)
        )
        await svc.check_daily_chat_quota(request, "u-admin", is_admin=True)
        await svc.check_daily_chat_quota(request, "u-admin", is_admin=True)
        # 0 = 不限制
        monkeypatch.setattr(get_settings(), "user_daily_chat_limit", 0)
        for _ in range(5):
            await svc.check_daily_chat_quota(request, "u-free")
