"""技能注册表与工具测试（agent 技能接口）。"""

from pathlib import Path

import pytest

from app.services.agent_tools import TOOL_REGISTRY, execute_tool
from app.services.skill_registry import SkillRegistry

REPO_SKILLS = Path(__file__).resolve().parent.parent / "app" / "agent_skills"


@pytest.fixture
def registry():
    return SkillRegistry(REPO_SKILLS)


def test_catalog_lists_installed_skills(registry):
    catalog = registry.catalog()
    names = {c["name"] for c in catalog}
    assert "nature-paper2ppt" in names
    assert "nature-academic-search" in names
    assert len(catalog) >= 12
    for c in catalog:
        assert c["description"], f"{c['name']} 缺 description"


def test_load_returns_router_with_files_and_adaptation(registry):
    out = registry.load("nature-paper2ppt")
    assert out["found"] is True
    assert "# Paper-to-PPTX" in out["content"] or "PPTX" in out["content"]
    assert out["files"], "分片清单为空"
    assert any(f == "manifest.yaml" for f in out["files"])
    assert "search_web_papers" in out["adaptation"]  # 适配说明映射本系统工具


def test_load_unknown_skill_lists_available(registry):
    out = registry.load("nature-nonexistent")
    assert out["found"] is False
    assert "nature-paper2ppt" in out["available"]


def test_read_fragment_and_traversal_guard(registry):
    frag = registry.read_file("nature-paper2ppt", "manifest.yaml")
    assert frag["found"] is True and frag["content"].strip()
    bad = registry.read_file("nature-paper2ppt", "../../app/config.py")
    assert bad["found"] is False
    bad2 = registry.read_file("nature-paper2ppt", "no/such/file.md")
    assert bad2["found"] is False
    bad3 = registry.read_file("nature-nonexistent", "manifest.yaml")
    assert bad3["found"] is False


def test_skill_md_size_cap(registry, tmp_path):
    # 构造超长 SKILL.md 验证截断
    skill_dir = tmp_path / "nature-huge"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\nname: nature-huge\ndescription: x\n---\n" + "字" * 20000, encoding="utf-8")
    out = SkillRegistry(tmp_path).load("nature-huge")
    assert out["truncated"] is True
    assert len(out["content"]) <= 16500


@pytest.mark.asyncio
async def test_load_skill_tool_wrapper():
    from types import SimpleNamespace
    from uuid import uuid4

    outcome = await execute_tool(
        "load_skill", {"name": "nature-citation"},
        SimpleNamespace(user_id=uuid4()),
    )
    assert outcome["ok"] is True
    assert outcome["result"]["found"] is True
    assert "bibtex" in outcome["result"]["content"].lower() or "citation" in outcome["result"]["content"].lower()


def test_skills_in_registry_and_whitelist_alignment():
    from app.services.agent_tool_schemas import SKILL_LIST_HINT
    from app.services.agent_tools import CHAT_AGENT_TOOLS

    assert {"load_skill", "read_skill_file"} <= set(CHAT_AGENT_TOOLS)
    assert {"load_skill", "read_skill_file"} <= set(TOOL_REGISTRY)
    # 2026-12-10 按场景隔离：公共描述场景中性；科研技能清单保留在
    # SKILL_LIST_HINT（拼进工具描述），企业域清单在 ENTERPRISE_SKILL_LIST_HINT
    assert "nature-paper2ppt" in SKILL_LIST_HINT
    assert "当前模式" in TOOL_REGISTRY["load_skill"].description
