"""快速问答轻工具：意图识别与内部预设约束。"""

from app.services.mode_presets import MODE_PRESETS
from app.services.quick_intent import needs_quick_tools


def test_action_queries_hit():
    """动作类小需求走轻工具通道。"""
    for query in (
        "帮我导出这篇的 BibTeX",
        "把结论存到笔记",
        "读一下这篇全文",
        "列出我的文献",
    ):
        assert needs_quick_tools(query) is True


def test_normal_queries_miss():
    """普通问答保持纯 RAG，不触发工具轮。"""
    for query in (
        "PCB 缺陷检测有哪些轻量化方法",
        "这个领域都用了哪些数据集",
        "解释一下注意力机制",
    ):
        assert needs_quick_tools(query) is False


def test_chat_tools_preset_is_internal_and_bounded():
    """轻工具预设：不出现在菜单、白名单只读/低副作用、预算受限。"""
    preset = MODE_PRESETS["chat_tools"]
    assert preset.visible is False
    assert preset.kind == "agent"
    assert set(preset.tools) == {
        "export_citation",
        "save_note",
        "read_document",
        "list_documents",
    }
    assert preset.max_rounds is not None and preset.max_rounds <= 3
    assert preset.budget_s is not None and preset.budget_s <= 60
    assert preset.token_budget is not None and preset.token_budget <= 100_000
