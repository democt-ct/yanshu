"""批量重建 Wiki 管理脚本测试。"""

from collections import namedtuple
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.management import rebuild_wiki_all

_Row = namedtuple("Row", "id title file_path")


def _make_session(rows):
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(all=MagicMock(return_value=rows)))
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=db)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


@pytest.mark.asyncio
async def test_dry_run_lists_targets_without_enqueue():
    rows = [_Row("doc-1", "文献A", "/tmp")]
    session = _make_session(rows)

    with patch(
        "app.database.AsyncSessionLocal", return_value=session
    ), patch("app.tasks.document_tasks.regenerate_wiki") as mock_task:
        code = await rebuild_wiki_all._run(dry_run=True, limit=None)

    assert code == 0
    mock_task.delay.assert_not_called()


@pytest.mark.asyncio
async def test_enqueue_dispatches_per_document_and_respects_limit():
    rows = [
        _Row("doc-1", "文献A", "/tmp"),
        _Row("doc-2", "文献B", "/tmp"),
        _Row("doc-3", "文献C", "/tmp"),
    ]
    session = _make_session(rows)

    with patch(
        "app.database.AsyncSessionLocal", return_value=session
    ), patch("app.tasks.document_tasks.regenerate_wiki") as mock_task:
        code = await rebuild_wiki_all._run(dry_run=False, limit=2)

    assert code == 0
    assert mock_task.delay.call_count == 2
    mock_task.delay.assert_any_call("doc-1")
    mock_task.delay.assert_any_call("doc-2")


@pytest.mark.asyncio
async def test_fetch_targets_only_filters_non_temporary():
    """个人知识库：只取非临时文献，不再按 shared/审核状态过滤。"""
    session = _make_session([])
    with patch("app.database.AsyncSessionLocal", return_value=session):
        await rebuild_wiki_all._fetch_rebuild_targets()

    stmt = session.__aenter__.return_value.execute.await_args.args[0]
    compiled = str(stmt.compile())
    assert "documents.is_temporary" in compiled
    assert "review_status" not in compiled
    assert "visibility" not in compiled


@pytest.mark.asyncio
async def test_missing_file_documents_are_reported_not_enqueued():
    rows = [
        _Row("doc-ok", "存在文件", "/tmp/exists.pdf"),
        _Row("doc-gone", "文件丢失", "/nonexistent/gone.pdf"),
    ]
    session = _make_session(rows)
    Path("/tmp/exists.pdf").write_text("x", encoding="utf-8")

    with patch(
        "app.database.AsyncSessionLocal", return_value=session
    ), patch("app.tasks.document_tasks.regenerate_wiki") as mock_task, patch("pathlib.Path", _FakePath):
        code = await rebuild_wiki_all._run(dry_run=False, limit=None)

    assert code == 0
    mock_task.delay.assert_called_once_with("doc-ok")


class _FakePath:
    """按路径名决定 exists() 的桩，隔离真实文件系统。"""

    def __init__(self, path: str) -> None:
        self._path = path

    def exists(self) -> bool:
        return "gone" not in self._path
