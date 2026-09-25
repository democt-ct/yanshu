"""意图分流黄金集离线评测：问题 → 期望路由决策的可重复回归评测。

覆盖三层：
1. 意图分类（classify_intent）：casual/knowledge/literature 与子模式、
   各检索开关、低置信度降级；
2. 上下文检索 query 构建（追问拼历史、自包含查询不污染）；
3. 联网开关（include_web）对时效类问题联网行为的控制。

确定性保证（不依赖网络与真实密钥）：
- 规则层命中与 LLM 无关，直接判定；
- 灰色地带在离线模式（llm_api_key 置空）下固定回退 knowledge；
- 数据集条目可用 mock_llm 字段注入 canned LLM 响应，驱动 LLM 分支
  （confidence 降级、need_web、literature/survey 判定）；
- 意图 Redis 缓存在评测期间替换为 no-op，避免跨次运行串味。

用法（容器内）：
    docker compose exec app python -m eval.intent_runner
    docker compose exec app python -m eval.intent_runner --dataset intent_seed --verbose
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

from eval.datasets import load_dataset


class _NoopCache:
    """评测期间的意图缓存替身：永不命中、写入即丢。"""

    async def get_json(self, key: str) -> None:
        return None

    async def set_json(self, key: str, value: Any, ttl: int | None = None) -> None:
        return None


class _FakeLLMResponse:
    def __init__(self, content: str) -> None:
        self._content = content

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return {"choices": [{"message": {"content": self._content}}]}


class _FakeLLMClient:
    def __init__(self, content: str) -> None:
        self._content = content

    async def post(self, *args: Any, **kwargs: Any) -> _FakeLLMResponse:
        return _FakeLLMResponse(self._content)


@contextmanager
def _offline_intent_env(mock_llm: str | None):
    """确定性意图分类环境：no-op 缓存 + 离线/注入式 LLM。"""
    from app.config import get_settings

    settings = get_settings()
    with (
        patch("app.services.cache_service.get_search_cache", return_value=_NoopCache()),
    ):
        if mock_llm:
            with (
                patch.object(settings, "llm_api_key", "mock-key"),
                patch(
                    "app.services.intent_service.get_async_client",
                    return_value=_FakeLLMClient(mock_llm),
                ),
            ):
                yield
        else:
            with patch.object(settings, "llm_api_key", None):
                yield


async def _check_intent_case(entry: dict[str, Any]) -> list[str]:
    """执行单条意图用例，返回失败明细（空列表 = 通过）。"""
    from app.services.intent_service import classify_intent

    query = entry["query"]
    include_web = bool(entry.get("include_web", True))
    with _offline_intent_env(entry.get("mock_llm")):
        decision = await classify_intent(query, include_web=include_web)

    failures: list[str] = []
    checks = [
        ("expect_category", "category", entry.get("expect_category")),
        ("expect_mode", "answer_mode", entry.get("expect_mode")),
        ("expect_local_docs", "use_local_docs", entry.get("expect_local_docs")),
        (
            "expect_academic_search",
            "use_academic_search",
            entry.get("expect_academic_search"),
        ),
        ("expect_general_web", "use_general_web", entry.get("expect_general_web")),
    ]
    for field, attr, expected in checks:
        if expected is None:
            continue
        actual = getattr(decision, attr)
        if actual != expected:
            failures.append(f"{field}: 期望 {expected}，实际 {actual}")
    if failures:
        failures.insert(0, f"decision={decision!r}")
    return failures


async def _check_plan_case(entry: dict[str, Any]) -> list[str]:
    """校验策略计划：retrieval_query 透传/解析、澄清标志。"""
    from app.services.intent_service import analyze_query

    history = [
        {"role": "user", "content": content}
        for content in (entry.get("history") or [])
    ]
    with _offline_intent_env(entry.get("mock_llm")):
        _, plan = await analyze_query(
            entry["query"],
            include_web=bool(entry.get("include_web", True)),
            research_direction=entry.get("research_direction"),
            previous_messages=history,
        )

    failures: list[str] = []
    expected_equals = entry.get("expect_retrieval_equals")
    if expected_equals is not None and plan.retrieval_query != expected_equals:
        failures.append(
            f"期望检索 query 为 {expected_equals!r}，实际 {plan.retrieval_query!r}"
        )
    for substring in entry.get("expect_retrieval_contains") or []:
        if substring not in plan.retrieval_query:
            failures.append(f"检索 query 应包含 {substring!r}，实际 {plan.retrieval_query!r}")
    expected_clar = entry.get("expect_clarification")
    if expected_clar is not None and plan.needs_clarification != expected_clar:
        failures.append(
            f"期望 needs_clarification={expected_clar}，实际 {plan.needs_clarification}"
        )
    return failures


def _is_plan_case(entry: dict[str, Any]) -> bool:
    return bool(
        entry.get("history")
        or entry.get("expect_retrieval_contains")
        or entry.get("expect_retrieval_equals")
        or "expect_clarification" in entry
    )


async def run_intent_eval(
    entries: list[dict[str, Any]] | None = None,
    *,
    dataset_key: str = "intent_seed",
) -> dict[str, Any]:
    """运行意图分流黄金集评测，返回通过/失败统计报告。"""
    if entries is None:
        entries = load_dataset(dataset_key)

    seen_ids: set[str] = set()
    failures: list[dict[str, Any]] = []
    category_stats: dict[str, dict[str, int]] = {}
    intent_total = 0
    intent_passed = 0
    retrieval_total = 0
    retrieval_passed = 0

    for entry in entries:
        case_id = entry.get("id") or ""
        if case_id in seen_ids:
            failures.append({"id": case_id, "query": entry.get("query", ""), "details": ["用例 id 重复"]})
            continue
        seen_ids.add(case_id)

        if _is_plan_case(entry):
            retrieval_total += 1
            details = await _check_plan_case(entry)
            if details:
                failures.append({"id": case_id, "query": entry["query"], "details": details})
            else:
                retrieval_passed += 1
            continue

        intent_total += 1
        details = await _check_intent_case(entry)
        category = entry.get("expect_category", "unknown")
        stats = category_stats.setdefault(category, {"total": 0, "passed": 0})
        stats["total"] += 1
        if details:
            failures.append({"id": case_id, "query": entry["query"], "details": details})
        else:
            stats["passed"] += 1
            intent_passed += 1

    checked = intent_total + retrieval_total
    passed = intent_passed + retrieval_passed
    return {
        "dataset": dataset_key,
        "total": len(entries),
        "checked": checked,
        "passed": passed,
        "failed": len(failures),
        "accuracy": passed / checked if checked else 0.0,
        "intent_cases": intent_total,
        "retrieval_cases": retrieval_total,
        "category_stats": category_stats,
        "failures": failures,
    }


def _print_report(report: dict[str, Any], *, verbose: bool = False) -> None:
    """把评测报告输出为人类可读文本。"""
    print(
        f"意图分流黄金集评测：{report['dataset']} 共 {report['checked']} 条，"
        f"通过 {report['passed']}，失败 {report['failed']}，"
        f"准确率 {report['accuracy']:.1%}"
    )
    for category, stats in sorted(report.get("category_stats", {}).items()):
        print(f"  - {category}: {stats['passed']}/{stats['total']}")
    for failure in report["failures"]:
        print(f"  [FAIL] {failure['id']} {failure['query']!r}")
        for detail in failure["details"]:
            print(f"         {detail}")
        if verbose:
            print(json.dumps(failure, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description="意图分流黄金集离线评测")
    parser.add_argument("--dataset", default="intent_seed", help="数据集 key（eval/datasets/<key>.jsonl）")
    parser.add_argument("--verbose", action="store_true", help="输出失败明细")
    args = parser.parse_args()

    report = asyncio.run(run_intent_eval(dataset_key=args.dataset))
    _print_report(report, verbose=args.verbose)
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
