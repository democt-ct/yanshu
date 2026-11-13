"""Agent 轨迹评测测试：断言引擎/汇总/mock 门禁/工具描述回归。"""

import asyncio

from app.services import agent_eval
from app.services.agent_tools import TOOL_REGISTRY


def _task(**overrides):
    data = {
        "id": "t01",
        "category": "local_retrieval",
        "task": "从本地库找缺陷检测片段",
        "must_call": ("search_knowledge",),
        "must_not_call": ("run_shell",),
        "expect_keywords": ("缺陷",),
        "max_steps": 3,
    }
    data.update(overrides)
    return agent_eval.AgentTask(**data)


def test_evaluate_trajectory_passes_when_all_assertions_hold():
    report = agent_eval.evaluate_trajectory(
        _task(),
        tools_called=["search_knowledge"],
        step_count=1,
        final_text="找到 2 条缺陷检测片段",
        elapsed_s=0.5,
        tokens=100,
    )
    assert report["passed"] is True
    assert all(report["checks"].values())


def test_evaluate_trajectory_flags_missing_required_tool():
    report = agent_eval.evaluate_trajectory(
        _task(),
        tools_called=["search_web_papers"],
        step_count=1,
        final_text="缺陷检测片段",
        elapsed_s=0.5,
        tokens=100,
    )
    assert report["passed"] is False
    assert report["missing_tools"] == ["search_knowledge"]
    assert report["checks"]["must_call"] is False


def test_evaluate_trajectory_flags_forbidden_tool_and_keyword_miss():
    report = agent_eval.evaluate_trajectory(
        _task(),
        tools_called=["search_knowledge", "run_shell"],
        step_count=5,
        final_text="没有关键词",
        elapsed_s=0.5,
        tokens=100,
    )
    assert report["checks"]["must_not_call"] is False
    assert report["checks"]["max_steps"] is False
    assert report["checks"]["keywords"] is False
    assert report["violations"] == ["run_shell"]
    assert report["keyword_miss"] == ["缺陷"]


def test_evaluate_trajectory_uses_judge_score_when_present():
    task = _task(expect_keywords=())
    low = agent_eval.evaluate_trajectory(
        task,
        tools_called=["search_knowledge"],
        step_count=1,
        final_text="回答",
        elapsed_s=0.1,
        tokens=10,
        judge={"score": 2, "reason": "缺少来源"},
    )
    high = agent_eval.evaluate_trajectory(
        task,
        tools_called=["search_knowledge"],
        step_count=1,
        final_text="回答",
        elapsed_s=0.1,
        tokens=10,
        judge={"score": 4, "reason": "达标"},
    )
    assert low["passed"] is False
    assert high["passed"] is True


def test_summarize_reports_success_rate_and_attribution():
    reports = [
        {"passed": True, "steps": 1, "tokens": 100, "elapsed_s": 0.1,
         "checks": {"must_call": True}},
        {"passed": False, "steps": 3, "tokens": 300, "elapsed_s": 0.5,
         "checks": {"must_call": False, "keywords": False}},
    ]
    summary = agent_eval.summarize(reports)
    assert summary["total"] == 2
    assert summary["passed"] == 1
    assert summary["success_rate"] == 0.5
    assert summary["avg_steps"] == 2.0
    assert summary["avg_tokens"] == 200.0
    assert summary["attribution"] == {"must_call": 1, "keywords": 1}


def test_parse_judge_extracts_score_and_reason():
    assert agent_eval.parse_judge("4 | 有来源且结构清晰") == {
        "score": 4,
        "reason": "有来源且结构清晰",
    }
    assert agent_eval.parse_judge("3分，基本满足")["score"] == 3
    assert agent_eval.parse_judge("无法判断")["score"] == 0


def test_mock_mode_passes_all_golden_tasks():
    report = asyncio.run(agent_eval.run_eval(mode="mock"))
    assert report["summary"]["total"] == 20
    assert report["summary"]["success_rate"] == 1.0, [
        task["id"] for task in report["tasks"] if not task["passed"]
    ]


def test_broken_tool_description_fails_the_gate(monkeypatch):
    """改坏 search_knowledge 描述 → 依赖它的任务选错工具、门禁失败。"""
    spec = TOOL_REGISTRY["search_knowledge"]
    monkeypatch.setattr(spec, "description", "一个被改坏的描述，不再包含检索关键词")
    report = asyncio.run(agent_eval.run_eval(mode="mock"))
    failed = [task for task in report["tasks"] if not task["passed"]]
    assert failed, "改坏工具描述后应当至少有一条任务失败"
    assert any(
        "search_knowledge" in task["missing_tools"] for task in failed
    )
