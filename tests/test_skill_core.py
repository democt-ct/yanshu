"""技能加载：一次返回路由器 + manifest.always_load 核心层（通用，非 PPT 专用）。"""

import pytest

from app.services.agent_tools import TOOL_REGISTRY
from app.services.skill_registry import get_skill_registry


def test_load_with_core_bundles_always_load():
    """manifest 里声明的核心文件随 load 一次返回。"""
    loaded = get_skill_registry().load_with_core("nature-paper2ppt")
    assert loaded["found"] is True
    paths = [item["path"] for item in loaded["core"]]
    assert "static/core/principles.md" in paths
    assert loaded["core_chars"] > 1000
    assert loaded["missing"] is not None  # 缺失/超长项显式列出，不静默


def test_load_with_core_works_for_other_skills():
    """不是 PPT 专用：绘图、写作技能同样返回核心层。"""
    for name in ("nature-figure", "nature-writing"):
        loaded = get_skill_registry().load_with_core(name)
        assert loaded["found"] is True
        assert loaded["core"], f"{name} 应有 core 文件"


def test_load_with_core_unknown_skill():
    loaded = get_skill_registry().load_with_core("not-a-skill")
    assert loaded["found"] is False


@pytest.mark.asyncio
async def test_load_skill_handler_returns_core_in_one_call():
    """工具处理器一次返回路由器 + 核心方法论，减少多轮读取。"""
    result = await TOOL_REGISTRY["load_skill"].handler(None, name="nature-figure")
    assert result["found"] is True
    assert "核心方法论" in result["content"]
    assert result["core_files"]
