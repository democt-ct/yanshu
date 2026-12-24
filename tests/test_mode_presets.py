"""模式预设与 app/scenarios/ 单一真相源兼容测试。"""

from pathlib import Path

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
        assert normalize_mode("tutor") == "learning_tutor"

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

    def test_agent_preset_reads_from_research_scenario_pack(self):
        preset = get_mode_preset("agent")
        research_md = (
            Path(__file__).resolve().parents[1] / "app" / "scenarios" / "research" / "agent.md"
        ).read_text(encoding="utf-8").strip()
        assert preset.key == "research"
        assert preset.system_prompt == research_md
        assert "search_knowledge" in preset.tools
        assert preset.max_rounds == 20
        assert preset.budget_s == 300

    def test_visible_list_hides_pipeline_and_includes_scenarios(self):
        keys = [p.key for p in list_visible_presets()]
        assert "chat" in keys
        assert "deep_research" not in keys
        assert "chat_tools" not in keys
        for sid in ("general_agent", "research", "enterprise", "learning_tutor"):
            assert sid in keys

    def test_context_json_friendly(self):
        ctx = presets_context()
        keys = [item["key"] for item in ctx]
        assert "chat" in keys and "enterprise" in keys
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
