"""意图分流黄金集评测回归测试。

test_intent_seed_golden_set_passes 是意图层的回归锁：任何改变
casual/knowledge/literature 路由、检索开关、低置信度降级或上下文检索
query 构建行为的改动，只要破坏黄金集预期就会在这里失败。
"""

import pytest

from eval.datasets import load_dataset
from eval.intent_runner import run_intent_eval


@pytest.mark.asyncio
async def test_intent_seed_golden_set_passes():
    """种子黄金集必须全部通过：覆盖意图路由 + 上下文检索 query。"""
    entries = load_dataset("intent_seed")

    assert len(entries) >= 15, "黄金集应不少于 15 条"
    categories = {e.get("expect_category") for e in entries if e.get("expect_category")}
    assert {"casual", "knowledge", "literature"} <= categories
    modes = {e.get("expect_mode") for e in entries if e.get("expect_mode")}
    assert {"recommendation", "survey", "writing", "deep_reading"} <= modes
    assert any(e.get("mock_llm") for e in entries), "应包含 LLM 分支用例"
    assert any(e.get("history") for e in entries), "应包含上下文检索用例"

    report = await run_intent_eval(entries)

    assert report["failed"] == 0, report["failures"]
    assert report["accuracy"] == 1.0


@pytest.mark.asyncio
async def test_runner_reports_wrong_expectation():
    """期望与实际不符时逐条报告失败，不抛异常。"""
    entries = [
        {"id": "bad-1", "query": "你好", "expect_category": "literature"},
        {"id": "bad-2", "query": "帮我找缺陷检测论文", "expect_local_docs": False},
    ]

    report = await run_intent_eval(entries)

    assert report["failed"] == 2
    assert report["accuracy"] == 0.0
    failure_ids = {f["id"] for f in report["failures"]}
    assert failure_ids == {"bad-1", "bad-2"}


@pytest.mark.asyncio
async def test_runner_detects_duplicate_ids():
    """用例 id 重复视为数据集缺陷并计为失败。"""
    entries = [
        {"id": "dup", "query": "你好", "expect_category": "casual"},
        {"id": "dup", "query": "谢谢", "expect_category": "casual"},
    ]

    report = await run_intent_eval(entries)

    assert report["failed"] == 1
    assert "用例 id 重复" in report["failures"][0]["details"][0]


@pytest.mark.asyncio
async def test_runner_detects_retrieval_query_pollution():
    """自包含查询被历史污染时应报告失败（反向保护上下文拼接逻辑）。"""
    entries = [
        {
            "id": "polluted",
            "query": "金属表面缺陷检测相关论文",
            "history": ["我在研究医学图像分割"],
            "expect_retrieval_equals": "金属表面缺陷检测相关论文",
        }
    ]

    report = await run_intent_eval(entries)

    assert report["failed"] == 0
