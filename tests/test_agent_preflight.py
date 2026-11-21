"""工作模式开工前澄清门（P0-2）单元测试。"""

from __future__ import annotations

from app.services.agent_preflight import preflight_clarification


def _ask(query: str, *, history: bool = False, docs: bool = False) -> str | None:
    return preflight_clarification(
        query, has_history=history, has_documents=docs
    )


def test_bare_token_without_context_asks_for_source() -> None:
    question = _ask("nh1")

    assert question is not None
    assert "nh1" in question
    assert "文献" in question or "图" in question


def test_bare_model_token_is_also_intercepted() -> None:
    assert _ask("ORTHOC3") is not None
    assert _ask("YOLOv8") is not None


def test_bare_token_with_history_or_documents_passes() -> None:
    assert _ask("nh1", history=True) is None
    assert _ask("nh1", docs=True) is None


def test_greeting_passes() -> None:
    assert _ask("你好") is None
    assert _ask("谢谢！") is None
    assert _ask("Hello") is None


def test_short_command_passes() -> None:
    # 不因"短"就反问：短命令（做PPT/写综述/继续）交给 Agent 直接执行
    assert _ask("长任务") is None
    assert _ask("目标检测") is None
    assert _ask("继续") is None
    assert _ask("帮我找几篇 PCB 缺陷检测的论文") is None
    assert _ask("用一句话介绍目标检测是什么，不要检索") is None


def test_pronoun_without_context_is_intercepted() -> None:
    question = _ask("这个模块是怎么实现的")

    assert question is not None
    assert "指代" in question or "哪篇" in question


def test_pronoun_with_history_passes() -> None:
    assert _ask("这个模块是怎么实现的", history=True) is None


def test_empty_query_passes() -> None:
    assert _ask("") is None
    assert _ask("   ") is None


# ---------------------------------------------------------------------------
# 「不检索，直接做」指令拦截（2026-11-19）
# ---------------------------------------------------------------------------

from app.services.agent_preflight import (  # noqa: E402
    RETRIEVAL_TOOLS_TO_BLOCK,
    no_retrieval_directive,
)


def test_no_retrieval_directive_hits_explicit_negation() -> None:
    # 用户实际踩过的原话：明确说不检索、要求直接生成
    assert no_retrieval_directive("不需要检索文献，直接用 python-pptx 写脚本生成")
    assert no_retrieval_directive("不用检索，直接做")
    assert no_retrieval_directive("不要联网搜索，直接给我结果")
    assert no_retrieval_directive("无需查资料，基于已有内容写")
    assert no_retrieval_directive("先别检索，直接生成")
    assert no_retrieval_directive("别搜了，直接写脚本")


def test_no_retrieval_directive_passes_normal_queries() -> None:
    # 普通检索需求、生成类任务不拦（"直接做综述"可能恰恰要检索）
    assert not no_retrieval_directive("帮我检索目标检测的最新文献")
    assert not no_retrieval_directive("直接做：目标检测技术综述 PPT，15 页")
    assert not no_retrieval_directive("搜索一下 PCB 缺陷检测的方法")
    assert not no_retrieval_directive("做一个文献调研报告")
    assert not no_retrieval_directive("")
    assert not no_retrieval_directive("你好")


def test_retrieval_blocklist_covers_search_and_read_tools() -> None:
    # 收走的工具 = 本地/联网检索 + 精读 + 文献列表 + 子智能体（全是检索精读）；
    # 抓网页/看图不算检索（用户主动给链接图片仍可用）
    assert frozenset(
        {
            "search_knowledge",
            "search_web_papers",
            "read_document",
            "list_documents",
            "spawn_subagent",
        }
    ) == RETRIEVAL_TOOLS_TO_BLOCK
