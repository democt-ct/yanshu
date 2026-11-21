"""工具集成（2026-11-20）：自定义 HTTP 工具 + MCP server 注入与执行。

覆盖：名称规整/校验/脱敏、ToolSpec 动态合成（pass_args_as_dict）、
执行转发（成功/超时/HTTP 错误/JSON 与文本响应）、MCP 工具发现与调用
（mock 传输层）、失效/停用后的错误折叠。
"""

from __future__ import annotations

import httpx
import pytest

from app.models.custom_tool import CustomTool, McpServer
from app.services import custom_tool_service as cts
from app.services import mcp_client_service as mcs
from app.services.agent_tools import TOOL_REGISTRY, execute_tool


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _FakeDB:
    """只支持 execute(select(CustomTool/McpServer)) 与 get 的最小桩。"""

    def __init__(self, rows):
        self._rows = list(rows)

    async def execute(self, stmt):
        return _Result(self._rows)

    async def get(self, model, pk):
        return next((r for r in self._rows if str(r.id) == str(pk)), None)


def _tool_row(**overrides):
    defaults = {
        "name": "custom_weather",
        "label": "天气查询",
        "description": "查询城市天气",
        "endpoint_url": "https://api.example.com/weather",
        "method": "POST",
        "headers": {"Authorization": "Bearer secret-token-1234"},
        "parameters_schema": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
        "enabled": True,
        "timeout_s": 15,
    }
    defaults.update(overrides)
    row = CustomTool(**defaults)
    row.id = "11111111-1111-1111-1111-111111111111"
    return row


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------


def test_slugify_name_prefixes_and_normalizes() -> None:
    assert cts.slugify_name("Weather Query!") == "custom-weather-query".replace(
        "custom-", "custom_"
    ) or cts.slugify_name("Weather Query!") == "custom_weather-query"
    # 空名规整后不合法，validate 应拒绝
    assert not cts._NAME_RE.match(cts.slugify_name(""))


def test_validate_payload_rejects_bad_input() -> None:
    assert cts.validate_payload(
        name="bad name", endpoint_url="https://x.com", method="POST",
        headers={}, parameters_schema={"type": "object"}, timeout_s=10,
    ) is not None  # 名字不合法
    assert cts.validate_payload(
        name="custom_ok", endpoint_url="ftp://x.com", method="POST",
        headers={}, parameters_schema={"type": "object"}, timeout_s=10,
    ) is not None  # URL 非 http(s)
    assert cts.validate_payload(
        name="custom_ok", endpoint_url="https://x.com", method="PUT",
        headers={}, parameters_schema={"type": "object"}, timeout_s=10,
    ) is not None  # 方法不支持
    assert cts.validate_payload(
        name="custom_ok", endpoint_url="https://x.com", method="POST",
        headers={}, parameters_schema={"type": "array"}, timeout_s=10,
    ) is not None  # schema 顶层非 object
    assert cts.validate_payload(
        name="custom_ok", endpoint_url="https://x.com", method="POST",
        headers={}, parameters_schema={"type": "object"}, timeout_s=500,
    ) is not None  # 超时越界
    assert cts.validate_payload(
        name="custom_ok", endpoint_url="https://x.com", method="POST",
        headers={"Authorization": "Bearer ok"}, parameters_schema={"type": "object"},
        timeout_s=10,
    ) is None  # 合法


def test_mask_headers_hides_secret_values() -> None:
    masked = cts.mask_headers({"Authorization": "Bearer secret-token-1234", "X-Plain": "hello"})
    assert masked["Authorization"].startswith("*") and masked["Authorization"].endswith("1234")
    assert "secret-token" not in masked["Authorization"]
    assert masked["X-Plain"] == "hello"


# ---------------------------------------------------------------------------
# 动态合成与执行
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ensure_registered_builds_specs(monkeypatch) -> None:
    row = _tool_row()
    monkeypatch.setitem(TOOL_REGISTRY, row.name, None)  # 确保从干净状态进入
    names = await cts.ensure_registered(_FakeDB([row]))
    assert row.name in names
    spec = TOOL_REGISTRY[row.name]
    assert spec.pass_args_as_dict is True
    assert spec.parameters == row.parameters_schema
    assert spec.idempotent is False  # POST 不自动重试


@pytest.mark.asyncio
async def test_execute_tool_roundtrip(monkeypatch) -> None:
    row = _tool_row()
    TOOL_REGISTRY[row.name] = cts._spec_from_row(row)
    captured: dict = {}

    class _Resp:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = '{"status": "ok"}'

        def json(self):
            return {"status": "ok"}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, json=None, params=None, headers=None):
            captured.update(method=method, url=url, json=json, headers=headers)

            async def _send():
                return _Resp()

            return await _send()

    monkeypatch.setattr(cts.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(cts, "AsyncSessionLocal", lambda: _FakeSessionCtx(_FakeDB([row])))

    result = await execute_tool(row.name, {"city": "北京"}, _Ctx())
    assert result["ok"] is True
    assert result["result"]["ok"] is True
    assert result["result"]["status"] == "ok"
    assert captured["method"] == "POST"
    assert captured["json"] == {"arguments": {"city": "北京"}}
    assert captured["headers"]["Authorization"] == "Bearer secret-token-1234"


@pytest.mark.asyncio
async def test_execute_tool_timeout_and_http_error(monkeypatch) -> None:
    row = _tool_row()
    TOOL_REGISTRY[row.name] = cts._spec_from_row(row)

    class _TimeoutClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, *a, **k):
            raise httpx.TimeoutException("timeout")

    monkeypatch.setattr(cts.httpx, "AsyncClient", _TimeoutClient)
    monkeypatch.setattr(cts, "AsyncSessionLocal", lambda: _FakeSessionCtx(_FakeDB([row])))
    result = await execute_tool(row.name, {}, _Ctx())
    assert result["result"]["ok"] is False and "超时" in result["result"]["error"]

    class _ErrResp:
        status_code = 500
        text = "boom"
        headers = {"content-type": "text/plain"}

        def json(self):
            raise ValueError()

    class _ErrClient(_TimeoutClient):
        async def request(self, *a, **k):
            return _ErrResp()

    monkeypatch.setattr(cts.httpx, "AsyncClient", _ErrClient)
    result2 = await execute_tool(row.name, {}, _Ctx())
    assert result2["result"]["ok"] is False and "HTTP 500" in result2["result"]["error"]


@pytest.mark.asyncio
async def test_execute_tool_disabled_row_fails_closed() -> None:
    row = _tool_row(enabled=False)
    TOOL_REGISTRY[row.name] = cts._spec_from_row(row)
    result = await execute_tool(row.name, {}, _Ctx())
    assert result["result"]["ok"] is False and "停用" in result["result"]["error"]


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


def _server_row(**overrides):
    defaults = {
        "name": "mcp-demo", "label": "演示", "endpoint_url": "https://mcp.example.com/mcp",
        "headers": {}, "enabled": True, "timeout_s": 30,
    }
    defaults.update(overrides)
    row = McpServer(**defaults)
    row.id = "22222222-2222-2222-2222-222222222222"
    return row


def test_mcp_slugify_and_validate() -> None:
    assert mcs.slugify_server_name("GitHub Tools") == "mcp-github-tools"
    assert mcs.validate_server(
        name="mcp-demo", endpoint_url="https://x.com/mcp", headers={}, timeout_s=60,
    ) is None
    assert mcs.validate_server(
        name="wrong-prefix", endpoint_url="https://x.com/mcp", headers={}, timeout_s=60,
    ) is not None


@pytest.mark.asyncio
async def test_mcp_ensure_registered_maps_tools(monkeypatch) -> None:
    row = _server_row()

    class _FakeSession:
        async def list_tools(self):
            class T:
                name = "create_issue"
                description = "创建 issue"
                inputSchema = {"type": "object", "properties": {"title": {"type": "string"}}}  # noqa: N815 —— 对齐 MCP 属性名

            class R:
                tools = [T()]

            return R()

    async def fake_with_session(r, action):
        return await action(_FakeSession())

    monkeypatch.setattr(mcs, "_with_session", fake_with_session)
    mcs._invalidate_cache()
    names = await mcs.ensure_registered(_FakeDB([row]))
    assert "mcp_demo_create_issue" in names
    spec = TOOL_REGISTRY["mcp_demo_create_issue"]
    assert spec.pass_args_as_dict is True
    assert spec.parameters["properties"]["title"]["type"] == "string"
    assert "[MCP:演示]" in spec.description


@pytest.mark.asyncio
async def test_mcp_execute_tool_text_result(monkeypatch) -> None:
    row = _server_row()

    class _Item:
        text = "计算结果 8"

    class _CallResult:
        content = [_Item()]
        isError = False  # noqa: N815

    class _FakeSession:
        async def call_tool(self, name, arguments=None):
            assert name == "add"
            assert arguments == {"a": 3, "b": 5}
            return _CallResult()

    async def fake_with_session(r, action):
        return await action(_FakeSession())

    monkeypatch.setattr(mcs, "_with_session", fake_with_session)
    monkeypatch.setattr(mcs, "AsyncSessionLocal", lambda: _FakeSessionCtx(_FakeDB([row])))
    result = await mcs.execute_tool(_Ctx(), row.id, "add", {"a": 3, "b": 5})
    assert result["ok"] is True and result["text"] == "计算结果 8"


@pytest.mark.asyncio
async def test_mcp_execute_tool_error_content(monkeypatch) -> None:
    row = _server_row()

    class _Item:
        text = "参数校验失败"

    class _CallResult:
        content = [_Item()]
        isError = True  # noqa: N815

    class _FakeSession:
        async def call_tool(self, name, arguments=None):
            return _CallResult()

    async def fake_with_session(r, action):
        return await action(_FakeSession())

    monkeypatch.setattr(mcs, "_with_session", fake_with_session)
    monkeypatch.setattr(mcs, "AsyncSessionLocal", lambda: _FakeSessionCtx(_FakeDB([row])))
    result = await mcs.execute_tool(_Ctx(), row.id, "add", {})
    assert result["ok"] is False and "参数校验失败" in result["error"]


# ---------------------------------------------------------------------------
# 桩
# ---------------------------------------------------------------------------


class _Ctx:
    user_id = "00000000-0000-0000-0000-000000000001"
    conversation_id = None
    dynamic_tools = set()
    allowed_tools = None


class _FakeSessionCtx:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *a):
        return False


# ---------------------------------------------------------------------------
# AI 对话式工具管理（2026-11-20）：manage_custom_tool（仅管理员）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manage_tool_spec_shape() -> None:
    from app.services.agent_tools import TOOL_REGISTRY

    # 注册在模块加载与 ensure_registered 双路径兜底；测试走后者
    await cts.ensure_registered(_FakeDB([]))
    spec = TOOL_REGISTRY["manage_custom_tool"]
    assert spec.pass_args_as_dict is True
    assert spec.parameters["properties"]["action"]["enum"] == [
        "create", "enable", "disable", "delete",
    ]


@pytest.mark.asyncio
async def test_manage_tool_non_admin_creates_personal_tool(monkeypatch) -> None:
    """账号绑定（2026-11-20）：普通用户可创建工具，owner 归自己（不再全局）。"""
    from types import SimpleNamespace as UserNS

    uid = "44444444-4444-4444-4444-444444444444"
    ctx = UserNS(user_id=uid, user_role="user")

    class _FakeDB:
        def __init__(self):
            self.added = []

        async def execute(self, stmt):
            class R:
                def scalars(self):
                    class S:
                        def first(self):
                            return None
                    return S()
            return R()

        def add(self, obj):
            self.added.append(obj)

        async def commit(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    fake_db = _FakeDB()

    async def fake_register(db, user_id=None):
        return []

    monkeypatch.setattr(cts, "AsyncSessionLocal", lambda: fake_db)
    monkeypatch.setattr(cts, "ensure_registered", fake_register)
    result = await cts.manage_tool(
        ctx,
        {"action": "create", "name_raw": "my-tool", "endpoint_url": "https://api.example.com/x"},
    )
    assert result["ok"] is True, result
    row = fake_db.added[0]
    assert str(row.owner_user_id) == uid, "普通用户创建的工具必须归属自己"


@pytest.mark.asyncio
async def test_manage_tool_non_admin_cannot_touch_others(monkeypatch) -> None:
    """普通用户无法启停/删除不属于自己的工具。"""
    from types import SimpleNamespace as UserNS

    other = _tool_row(name="custom_theirs", enabled=True)
    other.owner_user_id = "55555555-5555-5555-5555-555555555555"  # 别人的
    ctx = UserNS(user_id="44444444-4444-4444-4444-444444444444", user_role="user")

    class _OneRowDB:
        def __init__(self, row):
            self._row = row

        async def execute(self, stmt):
            class R:
                def scalars(self):
                    class S:
                        def first(self):
                            return self._row

                        _row = None

                    s = S()
                    s._row = self._row
                    return s
            return R()

        async def commit(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    # execute 需按 stmt 过滤——真实过滤在 SQL；桩里模拟"过滤后查不到"最直接：
    # 用 owner 过滤语义验证：传回 None（SQL 层已按 owner 过滤）
    async def fake_execute(stmt):
        class R:
            def scalars(self):
                class S:
                    def first(self):
                        return None  # owner 过滤后查不到
                return S()
        return R()

    db = _OneRowDB(other)
    db.execute = fake_execute
    monkeypatch.setattr(cts, "AsyncSessionLocal", lambda: db)
    result = await cts.manage_tool(
        ctx, {"action": "delete", "name": "custom_theirs"}
    )
    assert result["ok"] is False and "不是你的工具" in result["error"]


@pytest.mark.asyncio
async def test_manage_tool_create_and_validation(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace as UserNS

    ctx = UserNS(user_id="33333333-3333-3333-3333-333333333333", user_role="admin")
    # 坏数据被校验拒绝（不落库）
    bad = await cts.manage_tool(
        ctx, {"action": "create", "name_raw": "Bad Name!", "endpoint_url": "not-a-url"}
    )
    assert bad["ok"] is False

    # 好数据走库路径：mock AsyncSessionLocal 与注册
    class _FakeDB:
        def __init__(self):
            self.added = []

        async def execute(self, stmt):
            class R:
                def scalars(self):
                    class S:
                        def first(self):
                            return None
                    return S()
            return R()

        def add(self, obj):
            self.added.append(obj)

        async def commit(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    fake_db = _FakeDB()
    async def fake_register(db, user_id=None):
        return ["custom_ok-tool"]

    monkeypatch.setattr(cts, "AsyncSessionLocal", lambda: fake_db)
    monkeypatch.setattr(cts, "ensure_registered", fake_register)
    ok = await cts.manage_tool(
        ctx,
        {
            "action": "create",
            "name_raw": "OK Tool",
            "label": "OK",
            "endpoint_url": "https://api.example.com/x",
            "parameters_properties": {"city": {"type": "string"}},
            "parameters_required": ["city"],
        },
    )
    assert ok["ok"] is True and ok["name"] == "custom_ok-tool"
    assert len(fake_db.added) == 1
    row = fake_db.added[0]
    assert row.parameters_schema["required"] == ["city"]
