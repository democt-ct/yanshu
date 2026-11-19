"""模型档案（管理员设置页）测试：权限门禁 / 档案解析 / 切换落库 / 回退 / 密钥脱敏。

测试不连真实数据库：set_active 的存储层用假 engine/session 替身拦截，
同时断言"写回配置单例"这一进程内生效机制。测试结束恢复全局配置，
避免污染其他用例。
"""

import asyncio
from unittest.mock import MagicMock
from uuid import UUID

from fastapi.testclient import TestClient

from app.config import get_settings
from app.dependencies import get_current_user
from app.main import app
from app.models.app_setting import AppSetting
from app.models.user import User
from app.services import llm_profile_service

# 一组完整档案 + 一组故意缺 API_KEY 的档案（应被跳过）
PROFILE_ENV = {
    "LLM_PROFILE_ALPHA_LABEL": "测试档案 Alpha",
    "LLM_PROFILE_ALPHA_BASE_URL": "https://alpha.example.com/v1",
    "LLM_PROFILE_ALPHA_API_KEY": "sk-alpha-1234567890abcd",
    "LLM_PROFILE_ALPHA_MODEL": "alpha-chat",
    "LLM_PROFILE_INCOMPLETE_BASE_URL": "https://incomplete.example.com/v1",
    "LLM_PROFILE_INCOMPLETE_MODEL": "incomplete-model",
}


def _enable_alpha_profile(monkeypatch):
    for key, value in PROFILE_ENV.items():
        monkeypatch.setenv(key, value)


def _make_user(role: str):
    user = MagicMock(spec=User)
    user.id = UUID("550e8400-e29b-41d4-a716-446655440010")
    user.email = f"{role}@example.com"
    user.role = role

    async def _override():
        return user

    return _override


def test_parse_profiles_groups_and_skips_incomplete():
    profiles = llm_profile_service.parse_profiles(
        PROFILE_ENV,
        default_api_key="sk-default-key-000000",
        snapshot=("https://default.example.com/v1", "sk-default-key-000000", "default-model"),
    )
    names = [p.name for p in profiles]
    # default 档案永远排第一
    assert names[0] == "default"
    default = profiles[0]
    assert default.model == "default-model"
    alpha = next(p for p in profiles if p.name == "alpha")
    assert alpha.label == "测试档案 Alpha"
    assert alpha.model == "alpha-chat"
    # 缺 API_KEY 的档案整体跳过，不产半截档案
    assert all(p.name != "incomplete" for p in profiles)


def test_default_profile_not_drifted_by_applied_switch():
    """切回 default 必须回到启动时快照，而不是被切换改写后的单例值（回归）。

    注意：期望值取模块导入时的 `_DEFAULT_SNAPSHOT`，不能取当前单例——
    其他测试（如 test_auth 触发应用启动）会应用已保存的档案，把单例改写掉，
    此时单例已不是 .env 原值，拿它当基准会让本用例随执行顺序随机失败。
    """
    settings_obj = get_settings()
    baseline_base, _baseline_key, baseline_model = llm_profile_service._DEFAULT_SNAPSHOT
    original = (settings_obj.llm_base_url, settings_obj.llm_api_key, settings_obj.llm_model)
    try:
        settings_obj.llm_model = "alpha-chat"  # 模拟：单例已被某档案改写
        profiles = {p.name: p for p in llm_profile_service.available_profiles()}
        if "default" in profiles:
            assert profiles["default"].model != "alpha-chat"
            assert profiles["default"].model == baseline_model
            assert profiles["default"].base_url == baseline_base
    finally:
        settings_obj.llm_base_url, settings_obj.llm_api_key, settings_obj.llm_model = original


def test_public_dict_never_contains_key_fragment():
    """前端字典一个 key 字符都不给：只给 has_key 标记。"""
    profile = llm_profile_service.LlmProfile(
        name="alpha",
        label="测试档案 Alpha",
        base_url="https://alpha.example.com/v1",
        api_key="sk-alpha-1234567890abcd",
        model="alpha-chat",
    )
    public = profile.public_dict()
    dumped = str(public)
    assert "sk-alpha-1234567890abcd" not in dumped
    # 连首尾四位也不露（避免投屏/截图泄露片段）
    assert "sk-a" not in dumped
    assert "abcd" not in dumped
    assert public["has_key"] is True


def test_settings_page_view_only_for_normal_user(monkeypatch):
    """普通用户可见设置页（只读）：无操作按钮，写接口 403。"""
    _enable_alpha_profile(monkeypatch)

    async def fake_resolve(force: bool = False):
        return llm_profile_service.LlmProfile(
            name="default",
            label="默认（.env 直配）",
            base_url="https://default.example.com/v1",
            api_key="sk-default-key-000000",
            model="default-model",
        )

    monkeypatch.setattr(llm_profile_service, "resolve_active", fake_resolve)
    app.dependency_overrides[get_current_user] = _make_user("user")
    try:
        with TestClient(app) as client:
            page = client.get("/settings")
            switch = client.post(
                "/settings/llm/active", data={"profile": "alpha"}, follow_redirects=False
            )
        assert page.status_code == 200
        assert "测试档案 Alpha" in page.text
        # 只读：没有切换/测试按钮，也没有 hx-post 端点暴露
        assert "设为生效" not in page.text
        assert "测试连接" not in page.text
        assert '"/settings/llm/active"' not in page.text
        assert "请联系管理员" in page.text
        # 服务端权限独立于页面：写接口对非管理员 403
        assert switch.status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_settings_page_renders_profiles_for_admin(monkeypatch):
    _enable_alpha_profile(monkeypatch)

    async def fake_resolve(force: bool = False):
        return llm_profile_service.LlmProfile(
            name="alpha",
            label="测试档案 Alpha",
            base_url="https://alpha.example.com/v1",
            api_key="sk-alpha-1234567890abcd",
            model="alpha-chat",
        )

    monkeypatch.setattr(llm_profile_service, "resolve_active", fake_resolve)
    app.dependency_overrides[get_current_user] = _make_user("admin")
    try:
        with TestClient(app) as client:
            response = client.get("/settings")
        assert response.status_code == 200
        assert "系统设置" in response.text
        assert "测试档案 Alpha" in response.text
        # key 一个字符都不出现在页面上（只显示"已配置"）
        assert "sk-alpha-1234567890abcd" not in response.text
        assert "sk-a" not in response.text
        assert "已配置" in response.text
        # 管理员才有操作按钮
        assert "设为生效" in response.text
        assert "测试连接" in response.text
        assert "/settings/llm/active" in response.text
    finally:
        app.dependency_overrides.clear()


def test_switch_profile_persists_pointer_and_applies(monkeypatch):
    _enable_alpha_profile(monkeypatch)
    settings_obj = get_settings()
    original = (settings_obj.llm_base_url, settings_obj.llm_api_key, settings_obj.llm_model)
    store: dict = {}

    # 存储层替身：拦截真实数据库，验证"写指针"这个动作本身
    class FakeDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def scalar(self, stmt):
            # 模拟"提交后再读"：指针已写入 alpha（见 fake_read）
            return None

        def add(self, row):
            store["row"] = row

        async def commit(self):
            store["committed"] = True

    class FakeEngine:
        async def dispose(self):
            store["disposed"] = True

    monkeypatch.setattr(llm_profile_service, "create_fresh_engine", lambda: FakeEngine())
    monkeypatch.setattr(
        llm_profile_service, "async_sessionmaker", lambda engine, **kwargs: lambda: FakeDB()
    )

    async def fake_read():
        return "alpha"  # 提交后的落库状态：指针指向 alpha

    monkeypatch.setattr(llm_profile_service, "_read_active_name", fake_read)

    app.dependency_overrides[get_current_user] = _make_user("admin")
    try:
        with TestClient(app) as client:
            response = client.post(
                "/settings/llm/active", data={"profile": "alpha"}, follow_redirects=False
            )
        assert response.status_code == 303
        assert response.headers["location"] == "/settings"

        row = store["row"]
        assert isinstance(row, AppSetting)
        assert row.key == llm_profile_service.ACTIVE_PROFILE_KEY
        assert row.value == "alpha"
        assert row.updated_by == UUID("550e8400-e29b-41d4-a716-446655440010")
        assert store["committed"] is True
        assert store["disposed"] is True

        # 进程内生效：配置单例的三元组立即变成档案值，调用点零改动跟着切换
        assert settings_obj.llm_base_url == "https://alpha.example.com/v1"
        assert settings_obj.llm_model == "alpha-chat"
    finally:
        settings_obj.llm_base_url, settings_obj.llm_api_key, settings_obj.llm_model = original
        llm_profile_service._invalidate_cache()
        llm_profile_service._applied_name = None
        app.dependency_overrides.clear()


def test_switch_unknown_profile_rejected(monkeypatch):
    _enable_alpha_profile(monkeypatch)
    app.dependency_overrides[get_current_user] = _make_user("admin")
    try:
        with TestClient(app) as client:
            plain = client.post("/settings/llm/active", data={"profile": "ghost"})
            htmx = client.post(
                "/settings/llm/active",
                data={"profile": "ghost"},
                headers={"HX-Request": "true"},
            )
        assert plain.status_code == 400
        assert htmx.status_code == 200
        assert "未知模型档案" in htmx.text
    finally:
        app.dependency_overrides.clear()


def test_test_connection_ok_and_never_leaks_key(monkeypatch):
    _enable_alpha_profile(monkeypatch)
    store: dict = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            store["url"] = url
            store["headers"] = kwargs["headers"]
            return FakeResponse()

    monkeypatch.setattr(llm_profile_service.httpx, "AsyncClient", FakeAsyncClient)
    app.dependency_overrides[get_current_user] = _make_user("admin")
    try:
        with TestClient(app) as client:
            response = client.post(
                "/settings/llm/test",
                data={"profile": "alpha"},
                headers={"HX-Request": "true"},
            )
        assert response.status_code == 200
        assert "连通正常" in response.text
        assert "alpha-chat" in response.text
        # 服务端内部请求带真实 key，但响应片段里只有脱敏/无 key
        assert store["headers"]["Authorization"] == "Bearer sk-alpha-1234567890abcd"
        assert "sk-alpha-1234567890abcd" not in response.text
    finally:
        app.dependency_overrides.clear()


def test_resolve_falls_back_to_default_when_pointer_invalid(monkeypatch):
    async def fake_read():
        return "ghost"  # 指针指向不存在的档案

    monkeypatch.setattr(llm_profile_service, "_read_active_name", fake_read)
    profile = asyncio.run(llm_profile_service.resolve_active(force=True))
    profiles = llm_profile_service.available_profiles()
    if not profiles:
        assert profile is None
        return
    expected = next((p for p in profiles if p.name == "default"), profiles[0])
    assert profile is not None
    assert profile.name == expected.name
