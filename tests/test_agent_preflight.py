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
