"""产物登记（2A）：落盘登记、跨会话查询、读取定位、删会话清理。"""

import base64
import io
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.services import agent_tools, conversation_service
from app.services.agent_tools import ToolContext


class _Result:
    def __init__(self, rows=None, rowcount=0):
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _FakeDB:
    def __init__(self, results=None):
        self._results = list(results or [])
        self.added = []
        self.commits = 0
        self.executed = []

    async def execute(self, stmt):
        self.executed.append(stmt)
        if self._results:
            return self._results.pop(0)
        return _Result()

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid4()


class _SessionCtx:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *args):
        return False


@pytest.mark.asyncio
async def test_save_artifacts_registers_rows(tmp_path, monkeypatch):
    db = _FakeDB()
    monkeypatch.setattr(
        agent_tools, "get_settings", lambda: MagicMock(upload_dir=str(tmp_path))
    )
    monkeypatch.setattr(agent_tools, "AsyncSessionLocal", lambda: _SessionCtx(db))
    ctx = ToolContext(
        db=MagicMock(),
        user_id=uuid4(),
        conversation_id=uuid4(),
        request_id="req-1",
    )

    saved = await agent_tools._save_artifacts(
        ctx,
        [
            {
                "filename": "report.pptx",
                "content_b64": base64.b64encode(b"hello").decode(),
            }
        ],
    )

    assert saved[0]["filename"] == "report.pptx"
    assert saved[0]["url"].startswith(f"/agent/artifacts/{ctx.user_id}/")
    assert len(db.added) == 1
    row = db.added[0]
    assert row.conversation_id == ctx.conversation_id
    assert row.request_id == "req-1"
    assert row.artifact_type == "pptx"
    assert row.size_bytes == 5
    assert (tmp_path / row.storage_path).read_bytes() == b"hello"
    assert db.commits == 1


@pytest.mark.asyncio
async def test_save_artifacts_survives_registry_failure(tmp_path, monkeypatch):
    class _BrokenDB(_FakeDB):
        async def commit(self):
            raise RuntimeError("db down")

    monkeypatch.setattr(
        agent_tools, "get_settings", lambda: MagicMock(upload_dir=str(tmp_path))
    )
    monkeypatch.setattr(agent_tools, "AsyncSessionLocal", lambda: _SessionCtx(_BrokenDB()))
    ctx = ToolContext(db=MagicMock(), user_id=uuid4())

    saved = await agent_tools._save_artifacts(
        ctx, [{"filename": "a.txt", "content_b64": base64.b64encode(b"x").decode()}]
    )

    assert saved[0]["filename"] == "a.txt"  # 登记失败不影响产物交付


@pytest.mark.asyncio
async def test_list_artifacts_scopes(monkeypatch):
    row = SimpleNamespace(
        id=uuid4(),
        filename="deck.pptx",
        artifact_type="pptx",
        size_bytes=123,
        url="/agent/artifacts/u/r/deck.pptx",
        created_at=None,
    )
    db = _FakeDB([_Result([row])])
    ctx = ToolContext(db=db, user_id=uuid4(), conversation_id=uuid4())

    out = await agent_tools._list_artifacts(ctx)

    assert out["scope"] == "conversation"
    assert out["count"] == 1
    assert out["artifacts"][0]["filename"] == "deck.pptx"

    # 没有会话上下文：明确提示改用 scope=all，而不是静默查全库
    ctx_no_conversation = ToolContext(db=_FakeDB(), user_id=uuid4())
    out2 = await agent_tools._list_artifacts(ctx_no_conversation)
    assert out2["count"] == 0
    assert "scope=all" in out2["note"]


@pytest.mark.asyncio
async def test_read_artifact_prefers_registry_path(tmp_path, monkeypatch):
    rel = "sandbox/u/run-1/notes.txt"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_text("registry content", encoding="utf-8")
    row = SimpleNamespace(storage_path=rel)
    db = _FakeDB([_Result([row])])
    monkeypatch.setattr(
        agent_tools, "get_settings", lambda: MagicMock(upload_dir=str(tmp_path))
    )
    ctx = ToolContext(db=db, user_id=uuid4())

    out = await agent_tools._read_artifact(
        ctx, f"/agent/artifacts/{ctx.user_id}/run-1/notes.txt"
    )

    assert out["found"] is True
    assert out["filename"] == "notes.txt"
    assert "registry content" in out["preview"]


@pytest.mark.asyncio
async def test_delete_conversation_removes_artifact_files(tmp_path, monkeypatch):
    rel = "sandbox/u/run-1/a.txt"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        conversation_service,
        "get_settings",
        lambda: MagicMock(upload_dir=str(tmp_path)),
    )
    db = _FakeDB([_Result([rel]), _Result(rowcount=1)])

    ok = await conversation_service.delete_conversation(db, uuid4(), uuid4())

    assert ok is True
    assert not path.exists()


@pytest.mark.asyncio
async def test_add_message_backfills_artifact_message_id():
    db = _FakeDB([_Result()])
    message = await conversation_service.add_message(
        db, uuid4(), "assistant", "hi", request_id="req-9"
    )

    assert message.id is not None
    assert db.executed  # 回填 message_id 的 UPDATE 已执行
    assert db.commits == 2


# ---------------------------------------------------------------------------
# 中文文件名产物（2026-11-19 修复）：登记与下载此前被 ASCII 正则静默拒绝
# ---------------------------------------------------------------------------

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.routers.agent import get_artifact  # noqa: E402,F401 —— 确保路由已加载
from app.services.agent_tools import is_safe_artifact_filename  # noqa: E402


def test_safe_artifact_filename_accepts_unicode_names() -> None:
    # 中文/中英混排/带空格括号：模型给产物起名的常态
    assert is_safe_artifact_filename("目标检测技术综述.pptx")
    assert is_safe_artifact_filename("综述 final v2.pptx")
    assert is_safe_artifact_filename("实验结果(汇总).xlsx")
    assert is_safe_artifact_filename("report.pptx")  # ASCII 仍放行


def test_safe_artifact_filename_rejects_dangerous_names() -> None:
    assert not is_safe_artifact_filename("")  # 空
    assert not is_safe_artifact_filename("../etc/passwd")  # 路径穿越
    assert not is_safe_artifact_filename("a/b.pptx")  # 路径分隔符
    assert not is_safe_artifact_filename("a\b.pptx")
    assert not is_safe_artifact_filename("a:b.pptx")  # Windows 非法字符
    assert not is_safe_artifact_filename("   ")  # 纯空白
    assert not is_safe_artifact_filename(".hidden")  # 首字符必须字母数字
    assert not is_safe_artifact_filename("名字" * 100 + ".pptx")  # 超长


@pytest.mark.asyncio
async def test_save_artifacts_accepts_chinese_filename(tmp_path, monkeypatch):
    """中文名产物不再被静默丢弃：落盘、登记、URL 齐全。"""
    db = _FakeDB()
    monkeypatch.setattr(
        agent_tools, "get_settings", lambda: MagicMock(upload_dir=str(tmp_path))
    )
    monkeypatch.setattr(agent_tools, "AsyncSessionLocal", lambda: _SessionCtx(db))
    ctx = ToolContext(
        db=MagicMock(),
        user_id=uuid4(),
        conversation_id=uuid4(),
        request_id="req-cn",
    )

    saved = await agent_tools._save_artifacts(
        ctx,
        [
            {
                "filename": "目标检测技术综述.pptx",
                "content_b64": base64.b64encode(b"pptx-bytes").decode(),
            }
        ],
    )

    assert len(saved) == 1
    assert saved[0]["filename"] == "目标检测技术综述.pptx"
    assert "目标检测" in saved[0]["url"]
    assert len(db.added) == 1
    row = db.added[0]
    assert row.storage_path.endswith("目标检测技术综述.pptx")
    assert (tmp_path / row.storage_path).read_bytes() == b"pptx-bytes"


def test_artifact_download_accepts_chinese_filename(tmp_path, monkeypatch):
    """端点级：中文名产物可下载（200），危险路径仍 404。"""
    from app.routers import agent as agent_router

    user_id = uuid4()
    run_id = "abc123def456"
    cn_name = "目标检测技术综述.pptx"
    target = tmp_path / "sandbox" / str(user_id) / run_id
    target.mkdir(parents=True)
    (target / cn_name).write_bytes(b"pptx-bytes")
    monkeypatch.setattr(
        agent_router, "get_settings", lambda: MagicMock(upload_dir=str(tmp_path))
    )

    app.dependency_overrides[agent_router.get_current_user] = lambda: MagicMock(
        id=user_id, role="user"
    )
    app.dependency_overrides[agent_router.get_db] = lambda: MagicMock()
    try:
        client = TestClient(app)
        resp = client.get(f"/agent/artifacts/{user_id}/{run_id}/{cn_name}")
        assert resp.status_code == 200
        assert resp.content == b"pptx-bytes"
        # 路径穿越与非法 run_id 仍拒绝
        assert (
            client.get(f"/agent/artifacts/{user_id}/{run_id}/../x.pptx").status_code
            == 404
        )
        assert client.get(f"/agent/artifacts/{user_id}/not-hex!/{cn_name}").status_code == 404
        # 他人产物 404
        other = uuid4()
        assert client.get(f"/agent/artifacts/{other}/{run_id}/{cn_name}").status_code == 404
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 批次D（2026-11-20）：pptx 形状级 layout 解析（近似版式预览数据源）
# ---------------------------------------------------------------------------

import zipfile  # noqa: E402


def _mini_pptx_bytes() -> bytes:
    """手工构造最小合法 pptx：1 页（文本框+色块+表格框架）+ presentation.xml。"""
    slide = (
        '<?xml version="1.0"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
        ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<p:cSld><p:spTree>'
        '<p:sp><p:spPr><a:xfrm><a:off x="457200" y="228600"/><a:ext cx="9144000" cy="1143000"/></a:xfrm>'
        '<a:solidFill><a:srgbClr val="1F3864"/></a:solidFill></p:spPr><p:txBody>'
        '<a:p><a:r><a:t>目标检测综述封面</a:t></a:r></a:p></p:txBody></p:sp>'
        '<p:sp><p:spPr><a:xfrm><a:off x="914400" y="2286000"/><a:ext cx="7315200" cy="1828800"/></a:xfrm></p:spPr>'
        '<p:txBody><a:p><a:r><a:t>正文要点一</a:t></a:r><a:r><a:t>正文要点二</a:t></a:r></a:p></p:txBody></p:sp>'
        '<p:graphicFrame><p:xfrm><a:off x="914400" y="4572000"/><a:ext cx="6400800" cy="1828800"/></p:xfrm>'
        '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
        '<a:tbl><a:tr><a:tc><a:t>指标</a:t></a:tc></a:tr></a:tbl></a:graphicData></a:graphic></p:graphicFrame>'
        '</p:spTree></p:cSld></p:sld>'
    )
    pres = (
        '<?xml version="1.0"?>'
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:sldSz cx="12192000" cy="6858000"/></p:presentation>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<?xml version='1.0'?><Types/>")
        zf.writestr("ppt/presentation.xml", pres)
        zf.writestr("ppt/slides/slide1.xml", slide)
    return buf.getvalue()


def test_extract_pptx_layout_blocks(tmp_path):
    """layout 解析：文本/色块/表格分类 + 百分比位置 + 填充色。"""
    p = tmp_path / "mini.pptx"
    p.write_bytes(_mini_pptx_bytes())
    result = agent_tools.extract_artifact_structure(p)
    assert result["type"] == "pptx" and result["total_pages"] == 1
    layout = result["layout"]
    assert len(layout) == 1
    blocks = layout[0]["blocks"]
    kinds = [b["t"] for b in blocks]
    assert "text" in kinds and "table" in kinds
    title = next(b for b in blocks if b.get("text") == "目标检测综述封面")
    assert title["color"] == "#1F3864"  # 填充色提取
    # 位置归一化：off x=457200 / cx=12192000 ≈ 3.8%
    assert title["x"] == 3.8
    assert 0 < title["w"] <= 105 and 0 < title["h"] <= 105
    # 表格块（graphicFrame uri 含 table）
    tbl = next(b for b in blocks if b["t"] == "table")
    assert tbl["w"] > 40  # 宽块


def test_extract_pptx_layout_skips_offscreen(tmp_path):
    """离屏/无位置形状不进 layout；坏页不影响其余页。"""
    import io as _io

    bad_slide = "<p:sld xmlns:p='http://schemas.openxmlformats.org/presentationml/2006/main'><p:cSld><p:spTree>broken"
    slide_ok = (
        '<?xml version="1.0"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
        ' xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<p:cSld><p:spTree>'
        '<p:sp><p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="12192000" cy="6858000"/></a:xfrm></p:spPr>'
        '<p:txBody><a:p><a:r><a:t>整页背景</a:t></a:r></a:p></p:txBody></p:sp>'
        '</p:spTree></p:cSld></p:sld>'
    )
    pres = (
        '<?xml version="1.0"?>'
        '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:sldSz cx="12192000" cy="6858000"/></p:presentation>'
    )
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ppt/presentation.xml", pres)
        zf.writestr("ppt/slides/slide1.xml", bad_slide)
        zf.writestr("ppt/slides/slide2.xml", slide_ok)
    p = tmp_path / "two.pptx"
    p.write_bytes(buf.getvalue())
    result = agent_tools.extract_artifact_structure(p)
    layout = result["layout"]
    assert len(layout) == 2
    assert layout[0]["blocks"] == []  # 坏页空 blocks，不影响后续
    assert layout[1]["blocks"][0]["t"] == "text"
