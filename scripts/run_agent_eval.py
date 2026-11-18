"""Agent 轨迹评测 CLI（F4）。

用法：
    # 零成本回归门禁（mock 回放）
    docker compose exec -T app python scripts/run_agent_eval.py --mode mock

    # 真实 LLM（显式开启，成本可控）
    docker compose exec -T app env RUN_LIVE_EVAL=1 python scripts/run_agent_eval.py --mode live --limit 5

    # 指定任务集/报告路径
    ... --tasks eval/agent_tasks.jsonl --out eval/reports/agent_eval_latest.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _candidate in (ROOT, Path("/app"), Path.cwd()):
    if (_candidate / "app" / "services").is_dir():
        sys.path.insert(0, str(_candidate))
        break

from app.services import llm_profile_service  # noqa: E402
from app.services.agent_eval import run_eval, save_report  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent 轨迹评测")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock")
    parser.add_argument("--tasks", default=None, help="任务集 JSONL 路径")
    parser.add_argument("--out", default=None, help="报告输出路径")
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 条")
    parser.add_argument("--user", default=None, help="live 模式使用的真实账号邮箱")
    args = parser.parse_args()

    if args.mode == "live" and os.environ.get("RUN_LIVE_EVAL") != "1":
        print("live 模式需要显式设置 RUN_LIVE_EVAL=1（会调用真实 LLM 与工具）")
        return 2

    if args.mode == "live":
        # 评测脚本独立进程：live 跑 LLM 前先同步生效档案（模型档案方案 A）
        try:
            asyncio.run(llm_profile_service.apply_to_settings())
        except Exception as exc:  # noqa: BLE001 —— 同步失败不阻断评测
            print(f"[warn] 同步模型档案失败，沿用当前配置: {exc}")

    report = asyncio.run(
        run_eval(
            mode=args.mode,
            tasks_path=args.tasks,
            limit=args.limit,
            user_email=args.user,
        )
    )
    path = save_report(report, args.out)
    summary = report["summary"]
    print(
        f"模式={report['mode']} 通过 {summary['passed']}/{summary['total']} "
        f"成功率={summary['success_rate']:.1%} 平均步数={summary['avg_steps']} "
        f"平均token={summary['avg_tokens']} P95={summary['p95_elapsed_s']}s"
    )
    if summary["attribution"]:
        print("失败归因:", json.dumps(summary["attribution"], ensure_ascii=False))
    for task in report["tasks"]:
        if not task["passed"]:
            print(
                f"FAIL {task['id']} [{task['category']}] checks={task['checks']} "
                f"missing={task['missing_tools']} violations={task['violations']} "
                f"keyword_miss={task['keyword_miss']}"
            )
    print(f"报告已写入: {path}")
    return 0 if summary["success_rate"] == 1.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
