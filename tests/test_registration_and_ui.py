"""注册准入管控、独立系统设置子页与全站返回条测试。"""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.database import get_db
from app.dependencies import get_current_user
from app.main import app
from app.models.app_setting import AppSetting
from app.models.user import User
from app.routers import auth as auth_router
from app.services import auth_service, registration_service


class _FakeKVSession:
    """仅模拟 AppSetting 表的轻量内存异步会话。"""

    def __init__(self) -> None:
        self.store: dict[str, AppSetting] = {}

    async def get(self, model, key):
        if model is AppSetting:
            return self.store.get(key)
        return None

    def add(self, obj) -> None:
        if isinstance(obj, AppSetting):
            self.store[obj.key] = obj

    async def commit(self) -> None:
        return None


def _make_user_override(role: str = "admin"):
    user = MagicMock(spec=User)
    user.id = UUID("550e8400-e29b-41d4-a716-446655440099")
    user.email = f"{role}@example.com"
    user.username = f"test_{role}"
    user.role = role
    user.is_active = True

    async def _override():
        return user

    return _override


@pytest.mark.asyncio
async def test_registration_mode_and_invite_lifecycle(monkeypatch):
    """测试注册模式持久化、邀请码生成、校验、消耗与上限拦截。"""
    db = _FakeKVSession()
    settings = get_settings()
    monkeypatch.setattr(settings, "registration_mode", "invite")
    monkeypatch.setattr(settings, "registration_invite_codes", "")

    assert await registration_service.get_registration_mode(db) == "invite"

    await registration_service.set_registration_mode(db, "closed")
    assert await registration_service.get_registration_mode(db) == "closed"

    with pytest.raises(ValueError):
        await registration_service.set_registration_mode(db, "invalid_mode")

    await registration_service.set_registration_mode(db, "invite")

    rec = await registration_service.create_invite_code(
        db, note="课题组新生", max_uses=1, custom_code="LAB-2026"
    )
    assert rec["code"] == "LAB-2026"

    ok, err = await registration_service.check_invite_code(db, "lab-2026")
    assert ok is True and err is None

    # 停用后应拒绝
    enabled = await registration_service.toggle_invite_code(db, "LAB-2026")
    assert enabled is False
    ok, err = await registration_service.check_invite_code(db, "LAB-2026")
    assert ok is False and "停用" in (err or "")

    # 恢复启用并消耗 1 次达到上限
    assert await registration_service.toggle_invite_code(db, "LAB-2026") is True
    assert await registration_service.consume_invite_code(db, "LAB-2026") is True
    ok, err = await registration_service.check_invite_code(db, "LAB-2026")
    assert ok is False and "上限" in (err or "")

    # 删除后不存在
    assert await registration_service.delete_invite_code(db, "LAB-2026") is True
    assert await registration_service.list_invite_codes(db) == []


@pytest.mark.asyncio
async def test_authenticate_user_rejects_inactive_account(monkeypatch):
    """停用账号即使密码正确也必须被拒绝登录。"""
    inactive = MagicMock(spec=User)
    inactive.is_active = False
    inactive.hashed_password = auth_service.get_password_hash("secret123")

    monkeypatch.setattr(auth_service, "get_user_by_email", AsyncMock(return_value=inactive))
    user, err = await auth_service.authenticate_user(MagicMock(), "a@b.com", "secret123")
    assert user is None
    assert err and "停用" in err


@contextmanager
def _register_client(monkeypatch, mode: str, invite_ok: tuple[bool, str | None] = (True, None)):
    mock_db = _FakeKVSession()

    async def _mock_get_db():
        yield mock_db

    async def _no_rate_limit(request, email=""):
        return None

    app.dependency_overrides[get_db] = _mock_get_db
    monkeypatch.setattr(auth_router, "check_register_rate_limit", _no_rate_limit)
    monkeypatch.setattr(auth_router, "verify_captcha", lambda cid, txt: True)
    monkeypatch.setattr(registration_service, "get_registration_mode", AsyncMock(return_value=mode))
    monkeypatch.setattr(
        registration_service, "check_invite_code", AsyncMock(return_value=invite_ok)
    )
    monkeypatch.setattr(registration_service, "consume_invite_code", AsyncMock(return_value=True))
    monkeypatch.setattr(auth_service, "get_user_by_email", AsyncMock(return_value=None))
    monkeypatch.setattr(auth_service, "get_user_by_username", AsyncMock(return_value=None))

    created = MagicMock(spec=User)
    created.id = uuid4()
    created.email = "new@example.com"
    created.username = "newuser"
    created.role = "user"
    created.is_active = True
    monkeypatch.setattr(auth_service, "create_user", AsyncMock(return_value=created))

    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_register_blocked_when_mode_closed(monkeypatch):
    with _register_client(monkeypatch, mode="closed") as client:
        page = client.get("/auth/register")
        assert page.status_code == 200
        assert "暂未开放自助注册" in page.text

        resp = client.post(
            "/auth/register",
            data={
                "email": "new@example.com",
                "username": "newuser",
                "password": "password123",
                "password_confirm": "password123",
            },
        )
        assert resp.status_code == 200
        assert "已关闭自助注册" in resp.text
        assert "access_token" not in resp.cookies


def test_register_requires_valid_invite_code_in_invite_mode(monkeypatch):
    with _register_client(
        monkeypatch, mode="invite", invite_ok=(False, "邀请码无效，请向管理员获取有效邀请码")
    ) as client:
        page = client.get("/auth/register")
        assert page.status_code == 200
        assert 'name="invite_code"' in page.text

        bad = client.post(
            "/auth/register",
            data={
                "email": "new@example.com",
                "username": "newuser",
                "password": "password123",
                "password_confirm": "password123",
                "invite_code": "BAD-CODE",
            },
        )
        assert "邀请码无效" in bad.text
        assert "access_token" not in bad.cookies

    with _register_client(monkeypatch, mode="invite", invite_ok=(True, None)) as client:
        ok = client.post(
            "/auth/register",
            data={
                "email": "new@example.com",
                "username": "newuser",
                "password": "password123",
                "password_confirm": "password123",
                "invite_code": "YS-VALID",
            },
        )
        assert ok.status_code == 200
        assert ok.headers["HX-Redirect"] == "/studio"
        assert "access_token" in ok.cookies


def test_register_rejects_mismatched_password_confirm(monkeypatch):
    with _register_client(monkeypatch, mode="open") as client:
        resp = client.post(
            "/auth/register",
            data={
                "email": "new@example.com",
                "username": "newuser",
                "password": "password123",
                "password_confirm": "different456",
            },
        )
        assert "两次输入的密码不一致" in resp.text
        assert "access_token" not in resp.cookies


def test_settings_split_independent_pages(monkeypatch):
    """验证系统设置已拆分为独立子页面（模型 / 工具 / MCP / 注册与账号），不再同页分块。"""
    from app.routers import settings as settings_router
    from app.services import llm_profile_service

    monkeypatch.setattr(llm_profile_service, "resolve_active", AsyncMock(return_value=None))
    monkeypatch.setattr(settings_router, "_load_custom_tools", AsyncMock(return_value=[]))
    monkeypatch.setattr(settings_router, "_load_mcp_servers", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        settings_router,
        "_load_access_data",
        AsyncMock(
            return_value={
                "registration_mode": "invite",
                "invites": [],
                "env_invites": [],
                "users": [],
            }
        ),
    )

    app.dependency_overrides[get_current_user] = _make_user_override("admin")
    try:
        with TestClient(app) as client:
            models_resp = client.get("/settings")
            assert models_resp.status_code == 200
            assert "返回工作台" in models_resp.text
            assert "/settings/tools" in models_resp.text
            assert "/settings/mcp" in models_resp.text
            assert "/settings/access" in models_resp.text
            # 独立界面：模型页不再内嵌自定义 HTTP 工具表单
            assert "添加自定义 HTTP 工具" not in models_resp.text

            tools_resp = client.get("/settings/tools")
            assert tools_resp.status_code == 200
            assert "自定义 HTTP 工具" in tools_resp.text
            assert "添加自定义 HTTP 工具" in tools_resp.text
            assert "添加 MCP Server" not in tools_resp.text

            mcp_resp = client.get("/settings/mcp")
            assert mcp_resp.status_code == 200
            assert "添加 MCP Server" in mcp_resp.text
            assert "添加自定义 HTTP 工具" not in mcp_resp.text

            access_resp = client.get("/settings/access")
            assert access_resp.status_code == 200
            assert "注册准入策略" in access_resp.text
            assert "生成新邀请码" in access_resp.text
    finally:
        app.dependency_overrides.clear()


def test_login_page_full_bleed_and_mode_aware(monkeypatch):
    """登录页使用全屏分屏结构，且根据注册模式动态控制注册入口。"""
    monkeypatch.setattr(
        registration_service, "get_registration_mode", AsyncMock(return_value="closed")
    )
    with TestClient(app) as client:
        resp_closed = client.get("/auth/login")
        assert resp_closed.status_code == 200
        assert "auth-split" in resp_closed.text
        assert 'href="/auth/register"' not in resp_closed.text

    monkeypatch.setattr(
        registration_service, "get_registration_mode", AsyncMock(return_value="invite")
    )
    with TestClient(app) as client:
        resp_invite = client.get("/auth/login")
        assert resp_invite.status_code == 200
        assert "凭邀请码注册" in resp_invite.text


def test_api_v2_serializes_thinking_segments_and_prose():
    """验证历史消息序列化保留多轮思考分段、耗时与过程说明。"""
    from datetime import UTC, datetime

    from app.routers.api_v2 import _serialize_message

    msg = MagicMock()
    msg.id = uuid4()
    msg.role = "assistant"
    msg.content = "最终答案"
    msg.citations = []
    msg.attachments = []
    msg.request_id = "req-1"
    msg.created_at = datetime.now(UTC)
    msg.meta = {
        "thinking_segments": [
            {"round": 1, "text": "先分析用户意图", "ms": 1200},
            {"round": 2, "text": "汇总检索结果", "ms": 900},
        ],
        "thinking_ms": 2100,
        "trace": [
            {"step": "prose:1", "detail": "先检索知识库", "meta": {"kind": "prose"}},
        ],
    }

    data = _serialize_message(msg)
    assert data["thinking_ms"] == 2100
    assert len(data["thinking_segments"]) == 2
    assert data["thinking_segments"][0]["round"] == 1
    assert "先分析用户意图" in data["thinking"]
    assert "汇总检索结果" in data["thinking"]
    assert data["prose"] == ["先检索知识库"]


def test_general_foundation_skills_and_scenario_inheritance():
    """验证通用基础技能域加载及通用/科研/企业三场景继承关系。"""
    from app.services.runtime.scenario import build_scenario_pack
    from app.services.skill_registry import DOMAIN_GENERAL, SkillRegistry

    reg = SkillRegistry()
    general_names = {item["name"] for item in reg.catalog(domain=DOMAIN_GENERAL)}
    assert general_names == {"ppt-craft", "docx-craft", "data-chart-craft", "structured-brief"}

    loaded = reg.load_with_core("ppt-craft")
    assert loaded["found"] is True
    assert loaded["domain"] == DOMAIN_GENERAL
    assert loaded["adaptation"] == ""
    assert any(c["path"] == "references/layout-cookbook.md" for c in loaded["core"])

    for scenario_id in ("general_agent", "research", "enterprise", "learning_tutor"):
        pack = build_scenario_pack(scenario_id)
        skill_names = {s["name"] for s in pack.skills}
        assert "ppt-craft" in skill_names
        assert "structured-brief" in skill_names
        assert "load_skill" in pack.tools
        assert "read_skill_file" in pack.tools

    # 域隔离验证：企业场景看不到科研技能，科研场景看不到企业技能，通用助手只含底层通用技能
    from app.services.mode_presets import get_mode_preset

    gen = get_mode_preset("general_agent")
    res = get_mode_preset("research")
    ent = get_mode_preset("enterprise")
    tut = get_mode_preset("learning_tutor")

    assert set(gen.allowed_skills) == general_names
    assert "nature-paper2ppt" in res.allowed_skills
    assert "bid-quote-verify" not in res.allowed_skills
    assert "bid-quote-verify" in ent.allowed_skills
    assert "nature-paper2ppt" not in ent.allowed_skills
    assert "feynman-architecture-walkthrough" in tut.allowed_skills
    assert "nature-paper2ppt" not in tut.allowed_skills
    assert "bid-quote-verify" not in tut.allowed_skills
    assert "底层通用技能" in ent.skill_catalog_prompt
    assert "场景专属技能" in ent.skill_catalog_prompt


@pytest.mark.asyncio
async def test_load_skill_enforces_scenario_domain_boundary():
    """运行时 _load_skill 严格拦截跨场景域的技能加载，并支持场景本地技能。"""
    from app.services.agent_tools import ToolContext, _load_skill
    from app.services.mode_presets import get_mode_preset

    ent = get_mode_preset("enterprise")
    ctx_ent = ToolContext(
        db=MagicMock(),
        user_id=uuid4(),
        allowed_skills=set(ent.allowed_skills),
        local_skill_paths=dict(ent.skill_paths),
    )
    # 底层通用技能允许加载
    ok_general = await _load_skill(ctx_ent, "ppt-craft")
    assert ok_general["found"] is True
    # 本场景企业域技能允许加载
    ok_ent = await _load_skill(ctx_ent, "contract-redline-audit")
    assert ok_ent["found"] is True
    # 科研域专属技能必须被拦截
    blocked = await _load_skill(ctx_ent, "nature-reviewer")
    assert blocked["found"] is False
    assert "允许域" in blocked["error"]
    assert "nature-reviewer" not in blocked["installed_skills"]

    # 架构教学可加载自己的本地技能 + 通用底层技能
    tut = get_mode_preset("learning_tutor")
    ctx_tut = ToolContext(
        db=MagicMock(),
        user_id=uuid4(),
        allowed_skills=set(tut.allowed_skills),
        local_skill_paths=dict(tut.skill_paths),
    )
    ok_local = await _load_skill(ctx_tut, "feynman-architecture-walkthrough")
    assert ok_local["found"] is True
    assert ok_local["content"].strip()
