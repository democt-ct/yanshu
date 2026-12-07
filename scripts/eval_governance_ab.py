"""Agent 防失控治理 A/B 对比评测脚本。

对比同一批黄金任务在「无治理基线」vs「开启 TurnState 治理」下的：
- 任务成功率
- 平均工具调用步数
- 平均 Token 消耗
- P95 耗时

用法（需在 Docker 容器内运行）：
    # 离线自验（零成本，验证脚本链路）
    docker compose exec -T app python scripts/eval_governance_ab.py --mode mock --limit 10

    # 真实模型对比（产出可写入简历与 README 的实测数字）
    docker compose exec -T app env RUN_LIVE_EVAL=1 python scripts/eval_governance_ab.py --mode live --limit 10
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
for _candidate in (ROOT, Path("/app"), Path.cwd()):
    if (_candidate / "app" / "services").is_dir():
        sys.path.insert(0, str(_candidate))
        break

from app.config import get_settings  # noqa: E402
from app.services import llm_profile_service  # noqa: E402
from app.services.agent_eval import run_eval  # noqa: E402


async def _run_variant(
    *,
    label: str,
    search_pool: int,
    no_progress_limit: int,
    mode: str,
    tasks_path: str | None,
    limit: int | None,
    user_email: str | None,
) -> dict[str, Any]:
    """按指定治理参数运行一轮评测并恢复原配置。"""
    settings = get_settings()
    orig_pool = settings.agent_search_pool
    orig_no_prog = settings.agent_no_progress_limit
    settings.agent_search_pool = search_pool
    settings.agent_no_progress_limit = no_progress_limit
    try:
        report = await run_eval(
            mode=mode,
            tasks_path=tasks_path,
            limit=limit,
            user_email=user_email,
        )
        return {
            "label": label,
            "config": {
                "agent_search_pool": search_pool,
                "agent_no_progress_limit": no_progress_limit,
            },
            "summary": report["summary"],
        }
    finally:
        settings.agent_search_pool = orig_pool
        settings.agent_no_progress_limit = orig_no_prog


def _format_markdown(baseline: dict[str, Any], governed: dict[str, Any]) -> str:
    b = baseline["summary"]
    g = governed["summary"]
    lines = [
        "| 指标 | 无治理基线 (pool=0, limit=99) | TurnState 治理 (pool=6, limit=2) |",
        "| :--- | ---: | ---: |",
        f"| 任务通过数 | {b['passed']}/{b['total']} ({b['success_rate']:.1%}) | {g['passed']}/{g['total']} ({g['success_rate']:.1%}) |",
        f"| 平均工具步数 | {b['avg_steps']} | {g['avg_steps']} |",
        f"| 平均 Token | {b['avg_tokens']} | {g['avg_tokens']} |",
        f"| P95 耗时 (s) | {b['p95_elapsed_s']} | {g['p95_elapsed_s']} |",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent 防失控治理 A/B 对比评测")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock")
    parser.add_argument("--tasks", default=None, help="任务集 JSONL 路径")
    parser.add_argument("--limit", type=int, default=10, help="评测条数（默认前 10 条）")
    parser.add_argument("--user", default=None, help="live 模式使用的账号邮箱")
    parser.add_argument(
        "--out",
        default="eval/reports/governance_ab_latest.json",
        help="对比结果 JSON 输出路径",
    )
    args = parser.parse_args()

    if args.mode == "live" and os.environ.get("RUN_LIVE_EVAL") != "1":
        print("live 模式需要显式设置 RUN_LIVE_EVAL=1（会调用真实 LLM 与工具）")
        return 2

    if args.mode == "live":
        try:
            asyncio.run(llm_profile_service.apply_to_settings())
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 同步模型档案失败，沿用当前配置: {exc}")

    async def _run_both() -> tuple[dict[str, Any], dict[str, Any]]:
        baseline = await _run_variant(
            label="baseline_ungoverned",
            search_pool=0,
            no_progress_limit=99,
            mode=args.mode,
            tasks_path=args.tasks,
            limit=args.limit,
            user_email=args.user,
        )
        governed = await _run_variant(
            label="governed_turn_state",
            search_pool=6,
            no_progress_limit=2,
            mode=args.mode,
            tasks_path=args.tasks,
            limit=args.limit,
            user_email=args.user,
        )
        return baseline, governed

    baseline, governed = asyncio.run(_run_both())
    md = _format_markdown(baseline, governed)
    print(md)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(UTC).isoformat(),
        "mode": args.mode,
        "limit": args.limit,
        "baseline": baseline,
        "governed": governed,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n对比报告已写入: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
