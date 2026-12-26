"""企业核查域技能隔离（2026-12-10）：技能按 domain 隔离，两模式互不串味。

- catalog(domain=...) 按域过滤，企业域只出 4 个核查技能、科研域只出 nature-*；
- 企业技能可经别名（/废标、/偏离、/报价、/合同红线）解析并加载，且加载结果
  不携带科研工具适配文案（ADAPTATION_PREAMBLE）；
- 企业模式工具集含 load_skill/read_skill_file，企业提示词只列企业技能、
  不出现 nature-* 科研技能名。
"""

from __future__ import annotations

import pytest

from app.services.skill_registry import (
    DOMAIN_ENTERPRISE,
    DOMAIN_GENERAL,
    DOMAIN_RESEARCH,
    SKILL_ALIASES,
    SkillRegistry,
)

ENTERPRISE_SKILLS = {
    "bid-disqualify-check",
    "bid-param-diff",
    "bid-quote-verify",
    "contract-redline-audit",
}


@pytest.fixture()
def registry() -> SkillRegistry:
    return SkillRegistry()


class TestCatalogDomainFilter:
    def test_enterprise_domain_only_returns_four_skills(self, registry: SkillRegistry):
        items = registry.catalog(domain=DOMAIN_ENTERPRISE)
        names = {item["name"] for item in items}
        assert names == ENTERPRISE_SKILLS
        assert all(item["domain"] == DOMAIN_ENTERPRISE for item in items)

    def test_research_domain_excludes_enterprise(self, registry: SkillRegistry):
        items = registry.catalog(domain=DOMAIN_RESEARCH)
        names = {item["name"] for item in items}
        assert names, "科研域不应为空"
        assert names.isdisjoint(ENTERPRISE_SKILLS)
        assert all(item["domain"] == DOMAIN_RESEARCH for item in items)
        assert all(name.startswith("nature-") for name in names)

    def test_every_item_has_domain_field(self, registry: SkillRegistry):
        for item in registry.catalog():
            assert item["domain"] in {DOMAIN_RESEARCH, DOMAIN_ENTERPRISE, DOMAIN_GENERAL}


class TestEnterpriseSkillLoad:
    @pytest.mark.parametrize("alias", ["废标", "偏离", "报价", "合同红线"])
    def test_alias_resolves(self, registry: SkillRegistry, alias: str):
        resolved = registry.resolve_alias(alias)
        assert resolved is not None
        assert resolved in ENTERPRISE_SKILLS
        # 别名注册表双向可查
        assert SKILL_ALIASES[alias] == resolved

    @pytest.mark.parametrize(
        "name",
        [
            "bid-disqualify-check",
            "bid-param-diff",
            "bid-quote-verify",
            "contract-redline-audit",
        ],
    )
    def test_load_without_research_adaptation(self, registry: SkillRegistry, name: str):
        loaded = registry.load(name)
        assert loaded["found"] is True
        assert loaded["domain"] == DOMAIN_ENTERPRISE
        # 不拼科研工具适配文案（企业技能为本系统工具编写）
        assert loaded["adaptation"] == ""

    def test_research_skill_keeps_adaptation(self, registry: SkillRegistry):
        loaded = registry.load("nature-reader")
        assert loaded["found"] is True
        assert loaded["domain"] == DOMAIN_RESEARCH
        assert loaded["adaptation"]  # 科研技能保留适配说明

    def test_skill_md_has_required_frontmatter(self, registry: SkillRegistry):
        """4 个 SKILL.md 必须含 name/description/domain 三项 frontmatter。"""
        import re

        front_re = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
        for item in registry.catalog(domain=DOMAIN_ENTERPRISE):
            path = registry.root / item["dir"] / "SKILL.md"
            text = path.read_text(encoding="utf-8")
            m = front_re.match(text)
            assert m, f"{path} 缺 frontmatter"
            body = m.group(1)
            assert "name:" in body and "description:" in body and "domain: enterprise" in body


class TestEnterpriseModeWiring:
    def test_enterprise_tools_include_skill_loading(self):
        from app.services.agent_tools import (
            ENTERPRISE_AGENT_TOOLS,
            ENTERPRISE_CORE_TOOLS,
        )

        assert "load_skill" in ENTERPRISE_CORE_TOOLS
        assert "load_skill" in ENTERPRISE_AGENT_TOOLS
        assert "read_skill_file" in ENTERPRISE_CORE_TOOLS

    def test_enterprise_prompt_lists_only_enterprise_skills(self):
        from app.services.agent_tools import ENTERPRISE_AGENT_SYSTEM_PROMPT

        assert "bid-disqualify-check" in ENTERPRISE_AGENT_SYSTEM_PROMPT
        assert "contract-redline-audit" in ENTERPRISE_AGENT_SYSTEM_PROMPT
        # 互不串味：企业提示词不出现 nature-* 科研技能名
        assert "nature-" not in ENTERPRISE_AGENT_SYSTEM_PROMPT

    def test_research_prompt_keeps_research_scope(self):
        from app.services.agent_tool_schemas import (
            ENTERPRISE_SKILL_LIST_HINT,
            SKILL_LIST_HINT,
        )

        assert "nature-" in SKILL_LIST_HINT
        assert "bid-" not in SKILL_LIST_HINT
        assert "bid-" in ENTERPRISE_SKILL_LIST_HINT
        assert "nature-" not in ENTERPRISE_SKILL_LIST_HINT

    def test_research_prompt_lists_research_skills_only(self):
        """科研模式提示词必须拼入科研技能清单，且不混入企业技能（漏修回归）。"""
        from app.services.agent_tools import CHAT_AGENT_SYSTEM_PROMPT

        assert "nature-paper2ppt" in CHAT_AGENT_SYSTEM_PROMPT
        assert "以下为本模式可用的科研技能清单" in CHAT_AGENT_SYSTEM_PROMPT
        assert "bid-disqualify-check" not in CHAT_AGENT_SYSTEM_PROMPT

    def test_load_skill_description_is_mode_neutral(self):
        """load_skill 公共描述不得硬编码某一域的技能清单。"""
        from app.services.agent_tools import TOOL_REGISTRY

        desc = TOOL_REGISTRY["load_skill"].description
        assert "nature-" not in desc
        assert "当前模式" in desc  # 指向当前模式系统提示的技能清单
