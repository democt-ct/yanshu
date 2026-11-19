"""渐进式工具披露：核心集、目录与 load_tools 的策略边界。"""

from unittest.mock import MagicMock

import pytest

from app.services import agent_tools


def test_catalog_tools_registered_and_whitelisted():
    """目录里的工具必须真实存在且在聊天白名单内（防止目录漂移）。"""
    for name in agent_tools.TOOL_CATALOG:
        assert name in agent_tools.TOOL_REGISTRY, f"{name} 未注册"
        assert name in agent_tools.CHAT_AGENT_TOOLS, f"{name} 不在白名单"


def test_core_tools_registered_and_whitelisted():
    for name in agent_tools.CORE_AGENT_TOOLS:
        assert name in agent_tools.TOOL_REGISTRY
        assert name in agent_tools.CHAT_AGENT_TOOLS


def test_load_tools_description_contains_catalog():
    """模型不加载也能看到目录（工具说明里）。"""
    desc = agent_tools.TOOL_REGISTRY["load_tools"].description
    assert "run_code" in desc
    assert "fetch_web_page" in desc
    # 高频工具常驻，不进目录
    assert "search_web_papers" not in desc


@pytest.mark.asyncio
async def test_load_tools_adds_to_dynamic_set():
    ctx = MagicMock()
    ctx.allowed_tools = {"run_code", "search_web_papers"}
    ctx.dynamic_tools = set()

    result = await agent_tools.TOOL_REGISTRY["load_tools"].handler(
        ctx, names=["run_code"]
    )
    assert result["ok"] is True
    assert "run_code" in ctx.dynamic_tools


@pytest.mark.asyncio
async def test_load_tools_denies_outside_allowed():
    """策略边界：白名单外的工具不能被 load_tools 越权打开。"""
    ctx = MagicMock()
    ctx.allowed_tools = {"search_knowledge"}
    ctx.dynamic_tools = set()

    result = await agent_tools.TOOL_REGISTRY["load_tools"].handler(
        ctx, names=["run_code"]
    )
    assert result["ok"] is False
    assert "run_code" in result["denied"]
    assert "run_code" not in ctx.dynamic_tools


@pytest.mark.asyncio
async def test_load_tools_reports_unknown():
    ctx = MagicMock()
    ctx.allowed_tools = None
    ctx.dynamic_tools = set()

    result = await agent_tools.TOOL_REGISTRY["load_tools"].handler(
        ctx, names=["not_a_tool"]
    )
    assert result["ok"] is False
    assert "not_a_tool" in result["unknown"]

def test_core_and_catalog_are_disjoint():
    """常驻与目录不能重叠：一个工具只走一条路。"""
    assert not (set(agent_tools.CORE_AGENT_TOOLS) & set(agent_tools.TOOL_CATALOG))


def test_high_frequency_tools_stay_resident():
    """高频工具（本地/学术检索、精读、列文献）不走目录。"""
    for name in ("search_knowledge", "search_web_papers", "read_document", "list_documents"):
        assert name in agent_tools.CORE_AGENT_TOOLS


def test_heavy_tools_are_lazy_loaded():
    """重型/低频工具才进目录。"""
    for name in ("run_code", "run_shell", "analyze_image", "fetch_web_page"):
        assert name in agent_tools.TOOL_CATALOG


def test_catalog_text_only_lists_whitelist_tools():
    """目录文案只列白名单内的工具，且不含常驻工具。"""
    text = agent_tools.tool_catalog_text()
    for name in agent_tools.TOOL_CATALOG:
        assert name in text
    for name in agent_tools.CORE_AGENT_TOOLS:
        if name in ("load_tools",):
            continue
        assert name not in text
