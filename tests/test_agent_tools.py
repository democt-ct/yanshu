"""Agent 工具层测试：schema 形状、执行安全网、权限隔离与序列化。"""

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest

from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from app.services import agent_tools
from app.services.agent_tools import (
    ToolContext,
    execute_tool,
    summarize_item,
    to_openai_tools,
)


class _FakeSession:
    def __init__(self) -> None:
        self.added = []
        self.commit_count = 0

    def add(self, value) -> None:
        self.added.append(value)

    async def commit(self) -> None:
        self.commit_count += 1

    async def refresh(self, value) -> None:
        if value.id is None:
            value.id = uuid4()


def _ctx(db=None) -> ToolContext:
    return ToolContext(db=db or _FakeSession(), user_id=uuid4())


@pytest.fixture(autouse=True)
def _reset_agent_tools_globals():
    """沙箱冷却与解析缓存是模块级状态，测试间必须复位防串扰。"""
    from app.services import agent_tools

    agent_tools._sandbox_cooldown_until = 0.0
    agent_tools._doc_cache.clear()
    yield
    agent_tools._sandbox_cooldown_until = 0.0
    agent_tools._doc_cache.clear()


@pytest.fixture(autouse=True)
def _no_artifact_registry(monkeypatch):
    """产物登记（2A）默认打桩：单测不写真实数据库。"""
    from app.services import agent_tools

    class _DB:
        def add(self, _obj):
            return None

        async def commit(self):
            return None

    class _Ctx:
        async def __aenter__(self):
            return _DB()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(agent_tools, "AsyncSessionLocal", lambda: _Ctx())


@pytest.fixture(autouse=True)
def _mock_sandbox_guard():
    """工具单测不写真实 Redis；锁语义由 test_distributed_lock 独立覆盖。"""

    class Guard:
        async def __aenter__(self):
            return SimpleNamespace(backend="test", wait_ms=0, workspace_locked=True)

        async def __aexit__(self, exc_type, exc, tb):
            return None

    with patch(
        "app.services.distributed_lock_service.acquire_sandbox_guard",
        new=lambda *args, **kwargs: Guard(),
    ):
        yield


# ---------------------------------------------------------------------------
# schema 与注册表
# ---------------------------------------------------------------------------


def test_to_openai_tools_schema_shape():
    tools = to_openai_tools()
    names = {t["function"]["name"] for t in tools}
    builtin = {
        "search_knowledge",
        "search_web",
        "search_web_papers",
        "save_note",
        "list_documents",
        "read_document",
        "run_code",
        "run_shell",
        "fetch_web_page",
        "analyze_image",
        "export_citation",
        "read_artifact",
        "list_artifacts",
        "render_preview",
        "manage_custom_tool",
        "job_status",
        "save_to_library",
        "move_documents",
        "ask_user",
        "load_tools",
        "load_skill",
        "read_skill_file",
        "spawn_subagent",
        "search_conversation_history",
    }
    # 动态注入（自定义/MCP 工具）会在运行期注册进同一注册表：内置全在即可，
    # 额外项只允许 custom_/mcp_ 前缀（演示数据或前序测试注册的真库工具）
    assert builtin <= names
    assert all(
        n.startswith(("custom_", "mcp_")) for n in names - builtin
    ), f"意外工具：{names - builtin}"
    for tool in tools:
        assert tool["type"] == "function"
        fn = tool["function"]
        assert fn["description"]
        assert fn["parameters"]["type"] == "object"
        # required 必须是 parameters.properties 的子集
        declared = set(fn["parameters"]["properties"])
        for key in fn["parameters"].get("required", []):
            assert key in declared


def test_registry_has_no_identity_parameters():
    """工具参数中不允许出现身份字段——权限只来自 ToolContext。"""
    for tool in to_openai_tools():
        props = set(tool["function"]["parameters"]["properties"])
        assert "user_id" not in props
        assert "db" not in props


# ---------------------------------------------------------------------------
# execute_tool 安全网
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_tool_unknown_tool():
    out = await execute_tool("rm_rf", {}, _ctx())
    assert out["ok"] is False
    assert "unknown tool" in out["error"]


@pytest.mark.asyncio
async def test_execute_tool_missing_required_argument():
    out = await execute_tool("save_note", {}, _ctx())
    assert out["ok"] is False
    assert "title" in out["error"]


@pytest.mark.asyncio
async def test_execute_tool_captures_handler_exception():
    async def boom(ctx, title: str):
        raise RuntimeError("upstream down")

    with patch(
        "app.services.agent_tools.TOOL_REGISTRY",
        {"boom": type("S", (), {
            "name": "boom",
            "description": "d",
            "parameters": {"type": "object", "properties": {}},
            "handler": staticmethod(boom),
            "timeout": 5.0,
            "required": ["title"],
            "idempotent": False,
            "pass_args_as_dict": False,
        })()},
    ):
        out = await execute_tool("boom", {"title": "x"}, _ctx())
    assert out["ok"] is False
    assert "RuntimeError" in out["error"]


@pytest.mark.asyncio
async def test_execute_tool_timeout_is_captured():
    async def slow(ctx, title: str):
        await asyncio.sleep(5)

    with patch(
        "app.services.agent_tools.TOOL_REGISTRY",
        {"slow": type("S", (), {
            "name": "slow",
            "description": "d",
            "parameters": {"type": "object", "properties": {}},
            "handler": staticmethod(slow),
            "timeout": 0.05,
            "required": ["title"],
            "idempotent": False,
            "pass_args_as_dict": False,
        })()},
    ):
        out = await execute_tool("slow", {"title": "x"}, _ctx())
    assert out["ok"] is False
    assert "超时" in out["error"]


# ---------------------------------------------------------------------------
# 工具行为与权限隔离
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_knowledge_uses_ctx_identity():
    ctx = _ctx()
    chunk = DocumentChunk(
        document_id=uuid4(),
        chunk_index=0,
        content="SA-FPN 检索增强内容",
        embedding=[0.0] * 1024,
        chunk_metadata={},
    )
    wiki = WikiPage(title="Wiki", slug="wiki", page_type="analysis", content="摘要" * 500)
    with patch(
        "app.services.agent_tools.retrieve_context",
        new=AsyncMock(return_value=([chunk, wiki], [])),
    ) as mock_rc:
        out = await execute_tool(
            "search_knowledge", {"query": "SA-FPN", "top_k": 5}, ctx
        )

    assert out["ok"] is True
    # user_id 来自 ctx，不是参数
    assert mock_rc.call_args.args[2] == ctx.user_id
    assert mock_rc.call_args.kwargs["include_web"] is False
    matches = out["result"]["matches"]
    assert matches[0]["type"] == "chunk"
    assert "SA-FPN" in matches[0]["content"]
    assert matches[1]["type"] == "wiki"
    assert len(matches[1]["content"]) < 1000  # 长文被截断


@pytest.mark.asyncio
async def test_search_web_papers_summarizes_results():
    with patch(
        "app.services.agent_tools.search_academic",
        new=AsyncMock(
            return_value={
                "papers": [
                    {
                        "title": "Paper A",
                        "year": 2026,
                        "venue": "CVPR",
                        "abstract": "长摘要" * 400,
                        "url": "https://example.com/a",
                    }
                ]
            }
        ),
    ) as mock_search:
        out = await execute_tool(
            "search_web_papers", {"query": "attention", "limit": 3}, _ctx()
        )

    assert out["ok"] is True
    assert mock_search.call_args.args[1] == 3
    paper = out["result"]["papers"][0]
    assert paper["title"] == "Paper A"
    assert len(paper["abstract"]) < 400


def _note_session() -> tuple[MagicMock, type]:
    """save_note 的独立会话桩：commit/refresh 为 AsyncMock，可断言事务行为。"""
    session = MagicMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()

    class _SessionCtx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return None

    return session, _SessionCtx


@pytest.mark.asyncio
async def test_save_note_binds_ctx_user_only():
    """笔记归属只取 ctx.user_id——隔离的关键回归；且用独立会话提交。"""
    ctx = _ctx(db=_FakeSession())
    session, session_ctx = _note_session()
    with patch(
        "app.services.agent_tools.AsyncSessionLocal", return_value=session_ctx()
    ):
        out = await execute_tool(
            "save_note",
            {"title": "  要点  ", "content": "正文", "tags": ["a", " ", "b"]},
            ctx,
        )
    assert out["ok"] is True
    note = session.add.call_args.args[0]
    assert note.user_id == ctx.user_id
    assert note.title == "要点"  # strip 生效
    assert note.tags == ["a", "b"]  # 空标签被过滤
    session.commit.assert_awaited_once()
    # 关键回归：工具不再提交 ToolContext.db（外层事务不被打断）
    assert ctx.db.commit_count == 0
    assert ctx.db.added == []


@pytest.mark.asyncio
async def test_save_note_content_is_clamped():
    """正文超长被截断，防止模型把整篇文献塞进一条笔记。"""
    session, session_ctx = _note_session()
    with patch(
        "app.services.agent_tools.AsyncSessionLocal", return_value=session_ctx()
    ):
        out = await execute_tool(
            "save_note", {"title": "t", "content": "x" * 30000}, _ctx()
        )
    assert out["ok"] is True
    note = session.add.call_args.args[0]
    assert len(note.content) <= 20000 + len("\n\n[内容超长已截断]")
    assert note.content.endswith("[内容超长已截断]")


@pytest.mark.asyncio
async def test_save_note_rejects_blank_title():
    out = await execute_tool("save_note", {"title": "   "}, _ctx())
    assert out["ok"] is False
    assert "标题" in out["error"]


@pytest.mark.asyncio
async def test_list_documents_applies_viewer_gate():
    ctx = _ctx()

    class _Doc:
        def __init__(self):
            self.id = uuid4()
            self.title = "Doc"
            self.year = 2025

    with patch(
        "app.services.agent_tools.list_documents",
        new=AsyncMock(return_value=[_Doc()]),
    ) as mock_list:
        out = await execute_tool("list_documents", {"limit": 10}, ctx)

    assert out["ok"] is True
    assert mock_list.call_args.kwargs["viewer_user_id"] == ctx.user_id
    assert out["result"]["count"] == 1
    assert out["result"]["documents"][0]["title"] == "Doc"


@pytest.mark.asyncio
async def test_list_documents_includes_attached_temp_docs():
    """本轮附件（问答区上传的临时文档）必须出现在列表最前，工作模式才看得到。"""
    ctx = _ctx()
    ctx.document_ids = [uuid4()]

    class _Doc:
        def __init__(self, title):
            self.id = uuid4()
            self.title = title
            self.year = 2024

    library_doc = _Doc("库里文献")
    attached_doc = _Doc("附件文献")
    calls = []

    async def fake_list(db, **kwargs):
        calls.append(kwargs)
        if kwargs.get("include_temp"):
            return [attached_doc]
        return [library_doc]

    with patch("app.services.agent_tools.list_documents", new=fake_list):
        out = await execute_tool("list_documents", {"limit": 10}, ctx)

    assert out["ok"] is True
    docs = out["result"]["documents"]
    assert [d["title"] for d in docs] == ["附件文献", "库里文献"]
    assert docs[0]["attached"] is True
    attach_call = next(c for c in calls if c.get("include_temp"))
    assert attach_call["document_ids"] == ctx.document_ids


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------


def test_summarize_item_unknown_type_degrades_gracefully():
    out = summarize_item({"foo": "bar"})
    assert out["type"] == "unknown"


# ---------------------------------------------------------------------------
# run_code：沙箱调用与产物落盘
# ---------------------------------------------------------------------------


def _sandbox_settings(upload_dir=None):
    settings = MagicMock()
    settings.sandbox_url = "http://sandbox.test:8001"
    settings.sandbox_token = "tok-" + "test"
    settings.upload_dir = upload_dir
    return settings


def _sandbox_response(**overrides):
    base = {
        "exit_code": 0,
        "timed_out": False,
        "stdout": "42",
        "stderr": "",
        "duration_ms": 120,
        "artifacts": [
            {
                "filename": "chart.png",
                "size_bytes": 8,
                "content_b64": "aGVsbG8=",  # b"hello"
            }
        ],
    }
    base.update(overrides)
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = base
    return resp


def _stream_404():
    """模拟老沙箱：没有流式接口，实现应自动降级到一次性接口。"""
    resp = MagicMock()
    resp.status_code = 404
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    resp.aread = AsyncMock(return_value=b"")
    return resp


def _sandbox_client(response=None, post_error=None):
    """假 httpx 客户端：流式接口 404，post 返回给定响应或抛指定异常。"""
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.stream = MagicMock(side_effect=lambda *args, **kwargs: _stream_404())
    if post_error is not None:
        client.post = AsyncMock(side_effect=post_error)
    else:
        client.post = AsyncMock(return_value=response)
    return client


@pytest.mark.asyncio
async def test_run_code_saves_artifacts_and_returns_url(tmp_path, monkeypatch):
    from app.services import agent_tools

    ctx = _ctx()
    settings = _sandbox_settings(upload_dir=str(tmp_path))
    monkeypatch.setattr(agent_tools, "get_settings", lambda: settings)
    client = _sandbox_client(_sandbox_response())

    with patch("app.services.agent_tools.httpx.AsyncClient", return_value=client):
        out = await execute_tool(
            "run_code", {"code": "print(6*7)", "timeout_s": 15}, ctx
        )

    assert out["ok"] is True
    result = out["result"]
    assert result["stdout"] == "42"
    assert result["exit_code"] == 0
    # 产物落盘并返回本人鉴权 URL
    artifact = result["artifacts"][0]
    assert artifact["filename"] == "chart.png"
    url_parts = artifact["url"].split("/")  # ['', 'agent', 'artifacts', user, run, file]
    assert url_parts[3] == str(ctx.user_id)
    stored = (
        tmp_path / "sandbox" / str(ctx.user_id) / url_parts[4] / "chart.png"
    ).read_bytes()
    assert stored == b"hello"
    # 请求参数透传超时
    assert client.post.call_args.kwargs["json"]["timeout_s"] == 15


@pytest.mark.asyncio
async def test_run_code_loads_owned_table_into_sandbox(tmp_path, monkeypatch):
    ctx = _ctx()
    document_id = uuid4()
    source = "设备,电压\nA-01,220\n".encode()
    path = tmp_path / "source.csv"
    path.write_bytes(source)
    document = SimpleNamespace(file_type="csv", file_path=str(path))
    settings = _sandbox_settings(upload_dir=str(tmp_path))
    settings.max_upload_size_bytes = 1024
    monkeypatch.setattr(agent_tools, "get_settings", lambda: settings)
    client = _sandbox_client(_sandbox_response())

    with (
        patch(
            "app.services.document_service.get_document_by_id",
            new=AsyncMock(return_value=document),
        ) as get_document,
        patch("app.services.agent_tools.httpx.AsyncClient", return_value=client),
    ):
        out = await execute_tool(
            "run_code",
            {"code": "print('ok')", "document_id": str(document_id)},
            ctx,
        )

    assert out["ok"] is True
    payload = client.post.call_args.kwargs["json"]
    assert payload["input_file"]["filename"] == "input.csv"
    assert base64.b64decode(payload["input_file"]["content_b64"]) == source
    assert out["result"]["input_file"] == "input.csv"
    assert get_document.call_args.kwargs["user_id"] == ctx.user_id


@pytest.mark.asyncio
async def test_run_code_rejects_table_without_permission(tmp_path, monkeypatch):
    settings = _sandbox_settings(upload_dir=str(tmp_path))
    monkeypatch.setattr(agent_tools, "get_settings", lambda: settings)

    with patch(
        "app.services.document_service.get_document_by_id",
        new=AsyncMock(return_value=None),
    ):
        out = await execute_tool(
            "run_code",
            {"code": "print('should not run')", "document_id": str(uuid4())},
            _ctx(),
        )

    assert out["ok"] is False
    assert "无权访问" in out["error"]


@pytest.mark.asyncio
async def test_run_code_reports_timeout_and_errors(tmp_path, monkeypatch):
    from app.services import agent_tools

    settings = _sandbox_settings(upload_dir=str(tmp_path))
    monkeypatch.setattr(agent_tools, "get_settings", lambda: settings)
    resp = _sandbox_response(
        exit_code=None, timed_out=True, stdout="", artifacts=[]
    )
    client = _sandbox_client(resp)

    with patch("app.services.agent_tools.httpx.AsyncClient", return_value=client):
        out = await execute_tool("run_code", {"code": "while True: pass"}, _ctx())

    assert out["ok"] is True
    assert out["result"]["timed_out"] is True
    assert "超过" in out["result"]["error"]


@pytest.mark.asyncio
async def test_run_code_degrades_when_unconfigured(monkeypatch):
    from app.services import agent_tools

    settings = _sandbox_settings()
    settings.sandbox_token = ""
    monkeypatch.setattr(agent_tools, "get_settings", lambda: settings)

    out = await execute_tool("run_code", {"code": "print(1)"}, _ctx())

    assert out["ok"] is False
    assert "未配置" in out["error"]


# ---------------------------------------------------------------------------
# read_document：精读本地文献
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_document_returns_full_text():
    """按页精读（2026-12-10）：直接读库内分块，每段带页码与 [doc#pN#cM] 锚点。"""
    from types import SimpleNamespace

    doc = SimpleNamespace(title="Test Paper")
    rows = [(0, "方法部分内容A", 1), (1, "实验部分内容B", 5)]
    with patch(
        "app.services.agent_tools._fetch_doc_chunks",
        new=AsyncMock(return_value=(doc, rows)),
    ):
        out = await execute_tool(
            "read_document", {"document_id": str(uuid4())}, _ctx()
        )

    assert out["ok"] is True
    assert out["result"]["found"] is True
    assert out["result"]["title"] == "Test Paper"
    assert "#p1#c0" in out["result"]["full_text"]
    assert "#p5#c1" in out["result"]["full_text"]
    assert "方法部分内容A" in out["result"]["full_text"]
    # 锚点清单给引用核查（chat_agent_stream 汇入证据池）
    assert out["result"]["cited_chunks"][0]["page"] == 1


@pytest.mark.asyncio
async def test_read_document_not_found_is_soft_failure():
    with patch(
        "app.services.agent_tools._fetch_doc_chunks",
        new=AsyncMock(return_value=(None, [])),
    ):
        out = await execute_tool(
            "read_document", {"document_id": str(uuid4())}, _ctx()
        )

    assert out["ok"] is True
    assert out["result"]["found"] is False
    assert "未找到" in out["result"]["error"]


@pytest.mark.asyncio
async def test_read_document_empty_chunks_is_soft_failure():
    """文档在库但解析零分块（扫描件）——按可读失败返回，不抛异常。"""
    from types import SimpleNamespace

    with patch(
        "app.services.agent_tools._fetch_doc_chunks",
        new=AsyncMock(return_value=(SimpleNamespace(title="扫描合同"), [])),
    ):
        out = await execute_tool(
            "read_document", {"document_id": str(uuid4())}, _ctx()
        )

    assert out["ok"] is True
    assert out["result"]["found"] is False
    assert "没有可读分块" in out["result"]["error"]


@pytest.mark.asyncio
async def test_read_document_rejects_invalid_id():
    out = await execute_tool("read_document", {"document_id": "not-a-uuid"}, _ctx())

    assert out["ok"] is False
    assert "document_id" in out["error"]


@pytest.mark.asyncio
async def test_read_document_second_call_uses_cache():
    """同一篇短时间重复精读不再重复查库（进程内 TTL 缓存）。"""
    from types import SimpleNamespace

    fetch = AsyncMock(
        return_value=(SimpleNamespace(title="P"), [(0, "内容", 1)])
    )
    with patch("app.services.agent_tools._fetch_doc_chunks", new=fetch):
        doc_id = str(uuid4())
        first = await execute_tool("read_document", {"document_id": doc_id}, _ctx())
        second = await execute_tool("read_document", {"document_id": doc_id}, _ctx())

    assert first["ok"] and second["ok"]
    assert second["result"]["title"] == "P"
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_idempotent_tool_retries_once_on_transient_failure():
    """只读工具遇瞬时错误在工具层快速重试一次，成功不烧轮数。"""
    from app.services import agent_tools

    flaky = AsyncMock(side_effect=[TimeoutError("boom"), {"found": False}])
    original = agent_tools.TOOL_REGISTRY["read_document"]
    try:
        agent_tools.TOOL_REGISTRY["read_document"] = original.__class__(
            name="read_document",
            description="t",
            parameters={"type": "object", "properties": {}},
            handler=flaky,
            timeout=5.0,
            required=["document_id"],
            idempotent=True,
        )
        out = await execute_tool("read_document", {"document_id": str(uuid4())}, _ctx())
    finally:
        agent_tools.TOOL_REGISTRY["read_document"] = original

    assert out["ok"] is True
    assert flaky.await_count == 2


@pytest.mark.asyncio
async def test_non_idempotent_tool_never_retries():
    """有副作用的工具（写库）绝不自动重试，避免重复写入。"""
    from app.services import agent_tools

    original = agent_tools.TOOL_REGISTRY["save_note"]
    flaky = AsyncMock(side_effect=TimeoutError("boom"))
    try:
        agent_tools.TOOL_REGISTRY["save_note"] = original.__class__(
            name="save_note",
            description="t",
            parameters={"type": "object", "properties": {}},
            handler=flaky,
            timeout=5.0,
            required=["title"],
            idempotent=False,
        )
        out = await execute_tool("save_note", {"title": "x"}, _ctx())
    finally:
        agent_tools.TOOL_REGISTRY["save_note"] = original

    assert out["ok"] is False
    assert "超时" in out["error"]
    assert flaky.await_count == 1


@pytest.mark.asyncio
async def test_search_web_papers_reports_quality_context():
    """来源不可用时模型必须知道，避免把'结果少'误读成'文献少'。"""
    with patch(
        "app.services.agent_tools.search_academic",
        new=AsyncMock(
            return_value={
                "papers": [{"title": "T", "year": 2025, "abstract": "a", "url": "u"}],
                "source_statuses": [
                    {"id": "openalex", "status": "searched"},
                    {"id": "semantic_scholar", "status": "cooldown"},
                ],
                "source_contribution": {"openalex": 1},
            }
        ),
    ) as mock_search:
        out = await execute_tool(
            "search_web_papers", {"query": "defect detection"}, _ctx()
        )

    assert out["ok"] is True
    result = out["result"]
    assert result["source_contribution"] == {"openalex": 1}
    assert result["unavailable_sources"] == [{"id": "semantic_scholar", "status": "cooldown"}]
    # 文案只说事实（来源问题 ≠ 文献稀少），不再劝模型"换检索词"——那与
    # 循环止损的策略相反（2026-11-20 P1-2）。
    assert "不代表该主题文献稀少" in result["quality_note"]
    # agent 工具用全量口径（不做顶刊过滤）
    assert mock_search.call_args.kwargs.get("only_top_venues") is False


@pytest.mark.asyncio
async def test_run_code_sandbox_unreachable_sets_cooldown(tmp_path, monkeypatch):
    """沙箱连接失败：友好错误 + 本地冷却，冷却期内秒拒。"""
    from app.services import agent_tools

    settings = _sandbox_settings(upload_dir=str(tmp_path))
    monkeypatch.setattr(agent_tools, "get_settings", lambda: settings)
    client = _sandbox_client(post_error=httpx.ConnectError("refused"))

    with patch("app.services.agent_tools.httpx.AsyncClient", return_value=client):
        first = await execute_tool("run_code", {"code": "print(1)"}, _ctx())
        second = await execute_tool("run_code", {"code": "print(1)"}, _ctx())

    assert first["ok"] is False
    assert "不可达" in first["error"]
    assert second["ok"] is False
    assert "暂时不可用" in second["error"]
    # 冷却期内不再发起网络请求
    assert client.post.await_count == 1


@pytest.mark.asyncio
async def test_export_citation_returns_both_formats():
    """引用导出工具：BibTeX + GB/T 7714 双格式，缺字段降级简式。"""
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services.agent_tools import TOOL_REGISTRY, execute_tool

    outcome = await execute_tool(
        "export_citation",
        {"title": "LGP-DETR", "authors": "Zhang San, Li Si", "year": 2025,
         "venue": "Measurement", "doi": "10.1/x"},
        SimpleNamespace(user_id=uuid4()),
    )
    assert outcome["ok"] is True
    assert "@article{" in outcome["result"]["bibtex"]
    assert "[J]." in outcome["result"]["gbt7714"]

    outcome2 = await execute_tool(
        "export_citation",
        {"title": "Bare"},
        SimpleNamespace(user_id=uuid4()),
    )
    assert outcome2["ok"] is True
    assert "@misc" in outcome2["result"]["bibtex"]

    # 注册表与白名单一致性
    assert "export_citation" in TOOL_REGISTRY


@pytest.mark.asyncio
async def test_export_citation_requires_title():
    from app.services.agent_tools import execute_tool

    outcome = await execute_tool("export_citation", {}, None)
    assert outcome["ok"] is False
    assert "title" in outcome["error"]


@pytest.mark.asyncio
async def test_save_to_library_creates_doc_and_chunk(monkeypatch):
    """建档：个人可见、合成 1 个检索 chunk；DOI 重复时不重复建档。"""
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services import agent_tools

    user_id = uuid4()
    added = []

    class FakeScalars:
        def first(self):
            return None

    class FakeResult:
        def scalars(self):
            return FakeScalars()

    class FakeDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, stmt):
            return FakeResult()

        def add(self, obj):
            added.append(obj)

        async def flush(self):
            for obj in added:
                if hasattr(obj, "id") and getattr(obj, "id", None) is None:
                    obj.id = uuid4()

        async def commit(self):
            pass

    def fake_session():
        return FakeDB()

    async def _fake_embed(texts):
        return [[0.5] * 1024 for _ in texts]

    monkeypatch.setattr(
        "app.services.embedding_service.embed_texts", _fake_embed
    )
    monkeypatch.setattr(agent_tools, "AsyncSessionLocal", fake_session)

    outcome = await agent_tools.execute_tool(
        "save_to_library",
        {"title": "新论文X", "authors": "A, B", "year": 2025,
         "venue": "CVPR", "doi": "10.1/new", "abstract": "摘要内容"},
        SimpleNamespace(user_id=user_id),
    )
    # execute_tool 包装约定：handler 结果在 outcome["result"] 里
    assert outcome["ok"] is True and outcome["result"]["saved"] is True
    docs = [o for o in added if hasattr(o, "visibility")]
    chunks = [o for o in added if hasattr(o, "chunk_index")]
    assert len(docs) == 1 and docs[0].visibility == "personal"
    assert docs[0].doi == "10.1/new"
    assert len(chunks) == 1
    assert "新论文X" in chunks[0].content and "摘要内容" in chunks[0].content
    # 向量必须带上（非空约束 + 向量检索可命中；2026-11-21 修复前恒为 NULL 必炸）
    assert chunks[0].embedding == [0.5] * 1024

    # 去重：同 DOI 已存在 → saved=False
    class ExistsScalars:
        def first(self):
            return SimpleNamespace(id=user_id)

    class ExistsResult:
        def scalars(self):
            return ExistsScalars()

    class ExistsDB(FakeDB):
        async def execute(self, stmt):
            return ExistsResult()

    def fake_session2():
        return ExistsDB()

    monkeypatch.setattr(agent_tools, "AsyncSessionLocal", fake_session2)
    outcome2 = await agent_tools.execute_tool(
        "save_to_library", {"title": "新论文X", "doi": "10.1/new"},
        SimpleNamespace(user_id=user_id),
    )
    assert outcome2["ok"] is True and outcome2["result"]["saved"] is False


@pytest.mark.asyncio
async def test_ask_user_stub_outside_chat():
    """评测入口（无交互通道）→ ask_user 返回明确提示而非挂起。"""
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services.agent_tools import execute_tool

    outcome = await execute_tool(
        "ask_user",
        {"question": "方向?", "options": ["A", "B"]},
        SimpleNamespace(user_id=uuid4()),
    )
    assert outcome["ok"] is True  # 包装层 ok；handler 的业务结果在 result
    assert outcome["result"]["ok"] is False
    assert "不支持向用户提问" in outcome["result"]["error"]


@pytest.mark.asyncio
async def test_ask_user_requires_options():
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services.agent_tools import execute_tool

    outcome = await execute_tool(
        "ask_user", {"question": "方向?"}, SimpleNamespace(user_id=uuid4())
    )
    # 缺必填参数走 execute_tool 层校验：wrapper 直接 False
    assert outcome["ok"] is False
    assert "options" in outcome["error"]


# 新增工具：run_shell / fetch_web_page / analyze_image
def _llm_settings(upload_dir=None, **overrides):
    settings = MagicMock()
    settings.llm_api_key = "test-" + "key"
    settings.llm_base_url = "http://llm.test/v1"
    settings.llm_model = "test-model"
    settings.vision_base_url = None
    settings.vision_api_key = None
    settings.vision_model = "vision-test"
    settings.upload_dir = upload_dir or "/tmp/uploads"
    settings.sandbox_url = "http://sandbox.test:8001"
    settings.sandbox_token = "tok-" + "test"
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


@pytest.mark.asyncio
async def test_run_shell_calls_sandbox_endpoint(tmp_path, monkeypatch):
    from app.services import agent_tools

    ctx = _ctx()
    settings = _llm_settings(upload_dir=str(tmp_path))
    monkeypatch.setattr(agent_tools, "get_settings", lambda: settings)
    client = _sandbox_client(_sandbox_response(stdout="hi"))

    with patch("app.services.agent_tools.httpx.AsyncClient", return_value=client):
        out = await execute_tool(
            "run_shell", {"command": "echo hi", "timeout_s": 10}, ctx
        )

    assert out["ok"] is True
    assert out["result"]["stdout"] == "hi"
    assert client.post.call_args.args[0].endswith("/shell")
    assert client.post.call_args.kwargs["json"]["command"] == "echo hi"


@pytest.mark.asyncio
async def test_background_shell_holds_guard_until_job_finishes(tmp_path, monkeypatch):
    ctx = _ctx()
    settings = _llm_settings(upload_dir=str(tmp_path))
    monkeypatch.setattr(agent_tools, "get_settings", lambda: settings)
    events = []

    class Guard:
        async def __aenter__(self):
            events.append("acquired")
            return SimpleNamespace(backend="test")

        async def __aexit__(self, exc_type, exc, tb):
            events.append("released")

    guard = Guard()
    job_id = "a" * 32
    with (
        patch(
            "app.services.distributed_lock_service.acquire_sandbox_guard",
            return_value=guard,
        ),
        patch(
            "app.services.agent_tools._sandbox_once",
            new=AsyncMock(return_value={"job_id": job_id}),
        ),
        patch(
            "app.services.agent_tools._sandbox_get",
            new=AsyncMock(return_value={"status": "done"}),
        ),
    ):
        out = await execute_tool(
            "run_shell",
            {"command": "python long_job.py", "background": True, "timeout_s": 30},
            ctx,
        )
        task = agent_tools._background_guard_tasks.get(job_id)
        assert task is not None
        await task

    assert out["ok"] is True
    assert out["result"]["background"] is True
    assert events == ["acquired", "released"]


@pytest.mark.asyncio
async def test_fetch_web_page_rejects_private_hosts():
    out = await execute_tool(
        "fetch_web_page", {"url": "http://127.0.0.1:8000/secret"}, _ctx()
    )
    assert out["ok"] is True
    assert out["result"]["ok"] is False
    assert "内网" in out["result"]["error"]


@pytest.mark.asyncio
async def test_fetch_web_page_extracts_text(monkeypatch):
    import socket

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
        ],
    )
    body_text = "正文内容在这里。" * 40  # 超过 160 字符质量门槛（2026-11-20）
    html = f"<html><head><title>示例页</title></head><body><p>{body_text}</p></body></html>"
    resp = MagicMock()
    resp.status_code = 200
    resp.text = html
    resp.headers = {}
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.get = AsyncMock(return_value=resp)

    with patch("app.services.agent_tools.httpx.AsyncClient", return_value=client):
        out = await execute_tool(
            "fetch_web_page", {"url": "https://example.com/a", "max_chars": 2000}, _ctx()
        )

    result = out["result"]
    assert result["ok"] is True
    assert "正文内容" in result["content"]
    assert result["title"] == "示例页"


@pytest.mark.asyncio
async def test_analyze_image_requires_source():
    out = await execute_tool("analyze_image", {}, _ctx())
    assert out["ok"] is True
    assert out["result"]["ok"] is False


@pytest.mark.asyncio
async def test_analyze_image_artifact_uses_chat_model(tmp_path, monkeypatch):
    import base64 as b64
    from pathlib import Path

    from app.services import agent_tools

    ctx = _ctx()
    run_dir = Path(tmp_path) / "sandbox" / str(ctx.user_id) / "run1"
    run_dir.mkdir(parents=True)
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    (run_dir / "chart.png").write_bytes(png)

    settings = _llm_settings(upload_dir=str(tmp_path))
    monkeypatch.setattr(agent_tools, "get_settings", lambda: settings)

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"choices": [{"message": {"content": "红色"}}]}
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(return_value=resp)

    url = f"/agent/artifacts/{ctx.user_id}/run1/chart.png"
    with patch("app.services.agent_tools.httpx.AsyncClient", return_value=client):
        out = await execute_tool(
            "analyze_image", {"artifact_url": url, "question": "什么颜色"}, ctx
        )

    result = out["result"]
    assert result["ok"] is True
    assert result["description"] == "红色"
    assert result["model"] == "test-model"
    assert b64.b64encode(png).decode() in client.post.call_args.kwargs["json"]["messages"][0]["content"][1]["image_url"]["url"]


def test_agent_artifacts_collects_shell_outputs():
    from app.routers.chat import _agent_artifacts_from_tool_results

    art = {"filename": "files.txt", "size_bytes": 6, "url": "/agent/artifacts/u/r/files.txt"}
    collected = _agent_artifacts_from_tool_results(
        [
            {"tool": "run_shell", "result": {"artifacts": [art]}},
            {"tool": "run_code", "result": {"artifacts": [art]}},  # 去重
            {"tool": "search_knowledge", "result": {"artifacts": [art]}},
        ]
    )
    assert len(collected) == 1
    assert collected[0]["filename"] == "files.txt"


def test_summarize_item_chunk_includes_similarity_score():
    """向量通道 chunk 挂了 similarity → 序列化带 score；关键词通道没有 → 无 score 键。"""

    class DocumentChunk:
        def __init__(self, similarity=None):
            self.document_id = "doc-1"
            self.chunk_index = 0
            self.content = "正文"
            self.chunk_metadata = {"doc_title": "论文A"}
            if similarity is not None:
                self.similarity = similarity

    with_score = summarize_item(DocumentChunk(similarity=0.6234))
    assert with_score["score"] == 0.623
    assert with_score["doc_title"] == "论文A"

    without_score = summarize_item(DocumentChunk())
    assert "score" not in without_score


def test_chat_agent_prompt_has_self_frame_and_retrieval_discipline():
    """守护测试：系统提示词必须带自我框架与类级检索纪律（防误删回归到误检索）。"""
    from app.services.agent_tools import CHAT_AGENT_SYSTEM_PROMPT

    prompt = CHAT_AGENT_SYSTEM_PROMPT
    assert "你运行在实验室知识管理系统内" in prompt
    assert "关于本系统自身功能的问题" in prompt and "不要为此检索文献库" in prompt
    assert "检索纪律" in prompt
    assert "不要检索本地库" in prompt
    assert "直接回答，不调用检索工具" in prompt
    assert "宁可搜一次确认" in prompt
    # 技能纪律（2026-11-22）：点名未安装技能时先上网找方法论，不许静默换内置
    assert "点名某个具体技能名" in prompt
    assert "不要静默改用内置技能" in prompt


@pytest.mark.asyncio
async def test_save_to_library_embedding_failure_no_half_record(monkeypatch):
    """嵌入失败：如实报嵌入错误、不写任何 Document/Chunk。"""
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services import agent_tools

    added = []

    class FakeScalars:
        def first(self):
            return None

    class FakeResult:
        def scalars(self):
            return FakeScalars()

    class FakeDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, stmt):
            return FakeResult()

        def add(self, obj):
            added.append(obj)

        async def flush(self):
            pass

        async def commit(self):
            pass

    async def _broken_embed(texts):
        raise RuntimeError("ollama down")

    monkeypatch.setattr(
        "app.services.embedding_service.embed_texts", _broken_embed
    )
    monkeypatch.setattr(agent_tools, "AsyncSessionLocal", lambda: FakeDB())

    outcome = await agent_tools.execute_tool(
        "save_to_library",
        {"title": "嵌入失败论文", "abstract": "摘要"},
        SimpleNamespace(user_id=uuid4()),
    )
    # execute_tool 包装语义：工具执行成功 → outcome.ok=True，业务失败在 result 里
    assert outcome["ok"] is True
    assert outcome["result"]["ok"] is False
    assert "嵌入服务" in outcome["result"]["error"]
    assert added == []  # 不写半条记录


@pytest.mark.asyncio
async def test_move_documents_promotes_temporary_attachments(monkeypatch):
    """附件转正：临时文档翻正式标记、进解析队列、promoted 计数。"""
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services import agent_tools, library_service

    ctx = MagicMock()
    ctx.user_id = uuid4()
    doc_id = uuid4()
    temp_doc = SimpleNamespace(
        id=doc_id,
        is_temporary=True,
        library_id=None,
        status="completed",
        processing_step="completed",
    )
    db = MagicMock()
    db.execute = AsyncMock(
        return_value=SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: [temp_doc])
        )
    )
    db.commit = AsyncMock()
    ctx.db = db

    lib = SimpleNamespace(id=uuid4(), name="Agent 工程")
    monkeypatch.setattr(
        library_service, "get_library", AsyncMock(return_value=lib)
    )
    monkeypatch.setattr(
        library_service, "list_libraries", AsyncMock(return_value=[lib])
    )
    delay_mock = MagicMock()
    monkeypatch.setattr(
        "app.tasks.document_tasks.process_document",
        SimpleNamespace(delay=delay_mock),
    )

    result = await agent_tools._move_documents(ctx, [str(doc_id)], "Agent 工程")

    assert result["ok"] is True
    assert result["promoted"] == 1
    assert "正在解析" in result["message"]
    assert temp_doc.is_temporary is False  # 转正
    assert temp_doc.library_id == lib.id
    assert temp_doc.status == "pending"  # 等解析管线重处理
    assert delay_mock.call_count == 1


@pytest.mark.asyncio
async def test_move_documents_mixed_temp_and_permanent(monkeypatch):
    """混合批次：附件转正 + 正式文献走原归类路径。"""
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services import agent_tools, library_service

    ctx = MagicMock()
    ctx.user_id = uuid4()
    temp_doc = SimpleNamespace(id=uuid4(), is_temporary=True, library_id=None,
                               status="completed", processing_step="completed")
    perm_doc = SimpleNamespace(id=uuid4(), is_temporary=False, library_id=None,
                               status="completed", processing_step="completed")
    db = MagicMock()
    db.execute = AsyncMock(
        return_value=SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: [temp_doc, perm_doc])
        )
    )
    db.commit = AsyncMock()
    ctx.db = db

    lib = SimpleNamespace(id=uuid4(), name="目标检测")
    monkeypatch.setattr(
        library_service, "get_library", AsyncMock(return_value=lib)
    )
    monkeypatch.setattr(
        library_service, "list_libraries", AsyncMock(return_value=[lib])
    )
    monkeypatch.setattr(
        library_service, "assign_documents", AsyncMock(return_value=1)
    )
    delay_mock = MagicMock()
    monkeypatch.setattr(
        "app.tasks.document_tasks.process_document",
        SimpleNamespace(delay=delay_mock),
    )

    result = await agent_tools._move_documents(
        ctx, [str(temp_doc.id), str(perm_doc.id)], "目标检测"
    )
    assert result["moved"] == 1 and result["promoted"] == 1


@pytest.mark.asyncio
async def test_load_skill_unknown_returns_guidance():
    """点名未安装技能：返回未找到 + 已装清单 + 上网找方法论的引导。"""
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services.agent_tools import execute_tool

    outcome = await execute_tool(
        "load_skill", {"name": "ppt-master"}, SimpleNamespace(user_id=uuid4())
    )
    result = outcome.get("result") or outcome
    assert result.get("found") is False
    assert result.get("installed_skills"), "应附带已安装技能清单"
    assert "search_web" in result.get("hint", "")
