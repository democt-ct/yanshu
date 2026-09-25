"""pytest 全局夹具。"""

from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _bypass_rate_limits():
    """测试默认绕过接口限流：共享 Redis 的滑动窗口会让批量测试互相污染。

    限流器自身行为由 tests/test_rate_limit_service.py 单独验证。
    """
    with patch("app.routers.chat.check_stream_rate_limit"), patch(
        "app.routers.chat.check_stop_rate_limit"
    ), patch("app.routers.library.check_stream_rate_limit", create=True):
        yield
