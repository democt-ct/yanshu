"""多模态检索评测：验证表格/图块按类型检索的可命中率（Recall@k）。

针对已入库的真实论文（LGP-DETR，共享 auto_approved），用表格/图定向问题跑
`retrieve_chunks(kind_filter=[...])`，检查黄金表格/图块是否被命中；同时跑普通
`retrieve_context` 看表格在默认检索下是否自然浮现。

运行（容器内）：
    python -m eval.multimodal_runner

黄金块 id 来自真实文档分块（本地数据，仅作评测参考）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.services.rag_service import retrieve_chunks

EVAL_USER_ID = UUID("00000000-0000-0000-0000-00000000e7a1")
DIRECTION = "object_detection"
TOP_K = 5

# 问题 → (目标 kind, 黄金 chunk id 集合)
CASES: list[dict] = [
    {
        "query": "LGP-DETR 骨干网络的结构组成",
        "kind": "table",
        "gold": ["f060f52d-6d79-4c61-9fbd-0b1c936ee8c1"],
    },
    {
        "query": "dtransfusion 模块的分层结构",
        "kind": "table",
        "gold": ["045182d1-e9c8-4db4-aacb-c98f19064c47"],
    },
    {
        "query": "OrthoC3 模块的组成",
        "kind": "table",
        "gold": ["ba3e0aaf-9acc-4ef3-a269-e6a929bd4c36"],
    },
    {
        "query": "LGP-DETR 消融实验的 AP 结果",
        "kind": "table",
        "gold": ["26304362-ad9c-4396-9c80-ea5de034e4f1"],
    },
    {
        "query": "导光板缺陷数据集的检测结果",
        "kind": "table",
        "gold": ["038d2044-af8e-493e-a41d-ddbfd76a1e8d"],
    },
    {
        "query": "织物缺陷数据集的检测结果",
        "kind": "table",
        "gold": ["2766c1f6-730f-46c7-902b-c67b7de845d5"],
    },
    {
        "query": "LGP-DETR 整体框架包含哪些模块",
        "kind": "figure",
        "gold": ["3421fed2-c2ac-4d7d-91e2-bd1d032f0fe4"],
    },
    {
        "query": "缺陷检测结果的可视化示例",
        "kind": "figure",
        "gold": ["a84942ba-1502-43a0-b10c-965b5bb0d027"],
    },
]

ProgressCb = Callable[[int], Awaitable[None]]


async def _run_case(
    db: AsyncSession,
    case: dict,
    *,
    kind_filter: list[str] | None,
) -> dict:
    """跑一次检索，返回命中数与耗时。"""
    query = case["query"]
    gold = set(case["gold"])
    start = asyncio.get_running_loop().time()
    chunks = await retrieve_chunks(
        db,
        query,
        user_id=EVAL_USER_ID,
        research_direction=DIRECTION,
        kind_filter=kind_filter,
        top_k=TOP_K,
    )
    elapsed_ms = int((asyncio.get_running_loop().time() - start) * 1000)
    hit_ids = {str(c.id) for c in chunks}
    return {
        "hits": len(hit_ids & gold),
        "gold_total": len(gold),
        "elapsed_ms": elapsed_ms,
    }


async def run() -> dict:
    """执行全部用例，聚合 recall 指标。"""
    async with AsyncSessionLocal() as db:
        table_recalls: list[float] = []
        figure_recalls: list[float] = []
        plain_surfaced = 0
        plain_total = 0
        rows: list[dict] = []

        for case in CASES:
            # 按类型定向检索（kind_filter）
            filtered = await _run_case(db, case, kind_filter=[case["kind"]])
            recall = filtered["hits"] / filtered["gold_total"] if filtered["gold_total"] else 0.0
            (table_recalls if case["kind"] == "table" else figure_recalls).append(recall)

            # 普通检索（默认，含 ref 排除）：表格/图是否自然浮现
            plain_total += filtered["gold_total"]
            plain = await _run_case(db, case, kind_filter=None)
            plain_surfaced += plain["hits"]

            rows.append(
                {
                    "query": case["query"],
                    "kind": case["kind"],
                    "recall_at_k": round(recall, 3),
                    "hits": filtered["hits"],
                    "gold": filtered["gold_total"],
                    "plain_surfaced": plain["hits"],
                }
            )

        return {
            "rows": rows,
            "table_recall_at_k": round(sum(table_recalls) / len(table_recalls), 3),
            "figure_recall_at_k": round(sum(figure_recalls) / len(figure_recalls), 3),
            "plain_surface_rate": round(plain_surfaced / plain_total, 3) if plain_total else 0.0,
        }


def print_report(report: dict) -> None:
    print("=" * 72)
    print("多模态检索评测（LGP-DETR 真实论文）")
    print("=" * 72)
    print(f"{'问题':<34} {'kind':<7} {'Recall@5':>9} {'命中':>4} {'普通浮现':>7}")
    print("-" * 72)
    for r in report["rows"]:
        print(
            f"{r['query'][:32]:<34} {r['kind']:<7} "
            f"{r['recall_at_k']:>9.2f} {r['hits']:>2}/{r['gold']:<2} "
            f"{r['plain_surfaced']:>3}/{r['gold']:<3}"
        )
    print("-" * 72)
    print(
        f"表格定向检索 Recall@5 = {report['table_recall_at_k']:.2f} | "
        f"图块定向检索 Recall@5 = {report['figure_recall_at_k']:.2f}"
    )
    print(f"普通检索下表格/图块自然浮现率 = {report['plain_surface_rate']:.2f}")


def main() -> int:
    report = asyncio.run(run())
    print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
