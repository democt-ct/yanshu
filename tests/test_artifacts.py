"""产物登记（2A）：落盘登记、跨会话查询、读取定位、删会话清理。"""

import base64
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
