"""Agent 用户态上下文：知识库快照注入与 move_documents 工具。"""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.services import agent_tools, library_service
from app.services.agent_context import build_user_snapshot


def _result(*, all_rows=None, scalar_rows=None, scalar=None):
    result = MagicMock()
    result.all.return_value = all_rows or []
    result.scalars.return_value.all.return_value = scalar_rows or []
    result.scalar.return_value = scalar
    return result


@pytest.mark.asyncio
async def test_snapshot_contains_libraries_recent_notes_cards_shares():
    """快照要覆盖库/最近文献/笔记/卡片/共享五块信息。"""
    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _result(all_rows=[("目标检测", 9), ("Agent 工程", 1)]),
            _result(scalar=0),
            _result(all_rows=[("PCB 论文", "目标检测")]),
            _result(scalar_rows=["笔记A"]),
            _result(scalar=1),
            _result(scalar=3),
            _result(scalar=9),
            _result(scalar=0),
        ]
    )
    text = await build_user_snapshot(db, uuid4())
    assert "目标检测（9 篇）" in text
    assert "未分类 0 篇" in text
    assert "截至本轮开始" in text
    assert "最近 1 篇（共 10 篇）" in text
    assert "PCB 论文（目标检测）" in text
    assert "笔记 1 条" in text
    assert "知识卡片：3 张" in text
    assert "已共享出去 9 篇" in text


@pytest.mark.asyncio
async def test_snapshot_empty_returns_empty_string():
    """空库不注入噪音。"""
    db = MagicMock()
    empty = _result()
    empty.scalar.return_value = 0
    db.execute = AsyncMock(return_value=empty)
    assert await build_user_snapshot(db, uuid4()) == ""


def test_move_documents_registered_and_whitelisted():
    assert "move_documents" in agent_tools.TOOL_REGISTRY
    assert "move_documents" in agent_tools.CHAT_AGENT_TOOLS


@pytest.mark.asyncio
async def test_move_documents_moves_to_named_library(monkeypatch):
    ctx = MagicMock()
    ctx.user_id = uuid4()
    ctx.db = MagicMock()
    lib = MagicMock()
    lib.id = uuid4()
    lib.name = "目标检测"
    monkeypatch.setattr(library_service, "get_library", AsyncMock(return_value=None))
    monkeypatch.setattr(
        library_service, "list_libraries", AsyncMock(return_value=[lib])
    )
    monkeypatch.setattr(library_service, "assign_documents", AsyncMock(return_value=2))

    result = await agent_tools._move_documents(
        ctx, [str(uuid4()), str(uuid4())], "目标检测"
    )
    assert result["ok"] is True
    assert result["moved"] == 2
    assert result["library"] == "目标检测"


@pytest.mark.asyncio
async def test_move_documents_reports_missing_library(monkeypatch):
    ctx = MagicMock()
    ctx.user_id = uuid4()
    ctx.db = MagicMock()
    monkeypatch.setattr(library_service, "get_library", AsyncMock(return_value=None))
    monkeypatch.setattr(library_service, "list_libraries", AsyncMock(return_value=[]))
    monkeypatch.setattr(library_service, "assign_documents", AsyncMock(return_value=0))

    result = await agent_tools._move_documents(ctx, [str(uuid4())], "不存在的库")
    assert result["ok"] is False
    assert "知识库不存在" in result["error"]


@pytest.mark.asyncio
async def test_move_documents_creates_library_when_asked(monkeypatch):
    ctx = MagicMock()
    ctx.user_id = uuid4()
    ctx.db = MagicMock()
    created = MagicMock()
    created.id = uuid4()
    created.name = "新库"
    monkeypatch.setattr(library_service, "get_library", AsyncMock(return_value=None))
    monkeypatch.setattr(library_service, "list_libraries", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        library_service, "create_library", AsyncMock(return_value=created)
    )
    monkeypatch.setattr(library_service, "assign_documents", AsyncMock(return_value=1))

    result = await agent_tools._move_documents(
        ctx, [str(uuid4())], "新库", create_if_missing=True
    )
    assert result["ok"] is True
    assert result["moved"] == 1


def test_agent_query_with_skill_prefixes_snapshot():
    """快照拼在用户消息最前面（不进系统提示词），用户原问题保持不变在尾部。"""
    from app.routers.chat import _agent_query_with_skill

    out = _agent_query_with_skill("我的问题", None, context_prefix="SNAP")
    assert out.splitlines() == ["SNAP", "", "我的问题"]
    assert _agent_query_with_skill("我的问题", None) == "我的问题"
