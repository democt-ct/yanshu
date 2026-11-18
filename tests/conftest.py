"""pytest 全局夹具。"""

import os

# 学术来源节流的启动间隔在测试里缩到毫秒级，避免外部调用全 mock 的
# 用例被真实 pacing 拖慢。必须在任何 app 模块导入前生效（conftest 先于
# 测试模块导入）。节流器自身行为由 tests/test_source_throttle.py 单独验证。
os.environ.setdefault("SEARCH_THROTTLE_MIN_INTERVAL_MS", "10")
os.environ.setdefault("SEMANTIC_SCHOLAR_THROTTLE_INTERVAL_MS", "10")
# 测试禁用数据库连接池：TestClient 与异步用例各自事件循环，池化连接会跨循环串用
os.environ.setdefault("DB_NULL_POOL", "true")
# 测试关闭模型档案轮询：轮询会真的连数据库（模型档案方案 A，行为由 test_settings_llm.py 验证）
os.environ.setdefault("LLM_PROFILE_SYNC_INTERVAL_S", "0")


from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _bypass_rate_limits():
    """测试默认绕过接口限流：共享 Redis 的滑动窗口会让批量测试互相污染。

    限流器自身行为由 tests/test_rate_limit_service.py 单独验证。
    """
    with patch("app.routers.chat.check_stream_rate_limit"), patch(
        "app.routers.chat.check_daily_chat_quota"
    ), patch(
        "app.routers.chat.check_stop_rate_limit"
    ), patch("app.routers.library.check_stream_rate_limit", create=True):
        yield
