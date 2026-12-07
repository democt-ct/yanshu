"""P2 模式预设测试：注册表/别名归一/上下文注入。"""

from app.services.mode_presets import (
    KIND_AGENT,
    KIND_PIPELINE,
    KIND_QA,
    get_mode_preset,
    list_visible_presets,
    normalize_mode,
    presets_context,
)


class TestNormalizeMode:
    def test_known_keys(self):
        assert normalize_mode("chat") == "chat"
        assert normalize_mode("agent") == "agent"
        assert normalize_mode("deep_research") == "deep_research"

    def test_legacy_alias_deep(self):
        assert normalize_mode("deep") == "deep_research"

    def test_unknown_and_empty_fallback_to_chat(self):
        assert normalize_mode("whatever") == "chat"
        assert normalize_mode(None) == "chat"
        assert normalize_mode("") == "chat"

    def test_case_and_space_insensitive(self):
        assert normalize_mode("  AGENT ") == "agent"


class TestPresets:
    def test_kinds(self):
        assert get_mode_preset("chat").kind == KIND_QA
        assert get_mode_preset("agent").kind == KIND_AGENT
        assert get_mode_preset("deep").kind == KIND_PIPELINE

    def test_agent_preset_carries_prompt_and_tools(self):
        from app.services.agent_tools import CHAT_AGENT_SYSTEM_PROMPT, CHAT_AGENT_TOOLS

        preset = get_mode_preset("agent")
        assert preset.system_prompt == CHAT_AGENT_SYSTEM_PROMPT
        assert list(preset.tools) == CHAT_AGENT_TOOLS
        # 数值字段为 None：用时回落 settings（保持既有配置语义）
        assert preset.max_rounds is None
        assert preset.budget_s is None

    def test_visible_list_hides_pipeline(self):
        keys = [p.key for p in list_visible_presets()]
        assert keys == ["chat", "agent", "enterprise"]

    def test_context_json_friendly(self):
        ctx = presets_context()
        assert [item["key"] for item in ctx] == ["chat", "agent", "enterprise"]
        for item in ctx:
            assert set(item) == {
                "key", "label", "desc", "icon", "status", "kind", "placeholder"
            }
            assert all(isinstance(v, str) and v for v in item.values())

    def test_enterprise_preset_excludes_academic_tools(self):
        from app.services.agent_tools import ACADEMIC_RESEARCH_TOOLS, CORE_AGENT_TOOLS

        preset = get_mode_preset("enterprise")
        assert preset.kind == KIND_AGENT
        assert normalize_mode("audit") == "enterprise"
        assert normalize_mode("analysis") == "enterprise"
        assert preset.post_guards == ("citation_guard",)
        assert "run_code" in preset.tools
        assert "run_code" in preset.core_tools
        assert "search_knowledge" in preset.core_tools
        assert "spawn_subagent" not in CORE_AGENT_TOOLS
        assert "spawn_subagent" not in preset.tools
        for academic_tool in ACADEMIC_RESEARCH_TOOLS:
            assert academic_tool not in preset.tools
