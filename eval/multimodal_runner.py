"""多模态检索评测：验证表格/图块按类型检索的可命中率（Recall@k）。

针对已入库的真实论文（LGP-DETR，共享 auto_approved），用表格/图定向问题跑
`retrieve_chunks(kind_filter=[...])`，检查黄金表格/图块是否被命中；同时跑普通
检索看表格在默认检索下是否自然浮现。

黄金块不硬编码 UUID（重处理后 chunk id 会变），改为运行时按「DOI + kind +
内容关键词」解析当前库中的分块。运行（容器内）：
    python -m eval.multimodal_runner
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.document import Document
from app.models.document_chunk import DocumentChunk
from app.services.rag_service import retrieve_chunks

EVAL_USER_ID = UUID("00000000-0000-0000-0000-00000000e7a1")
DIRECTION = "object_detection"
TOP_K = 5
DOC_DOI = "10.1016/j.engappai.2025.112416"  # LGP-DETR

# 问题 → (目标 kind, 黄金内容关键词，需能唯一定位到目标块)
CASES: list[dict] = [
    {"query": "LGP-DETR 骨干网络的结构组成", "kind": "table", "keyword": "detailed structure of Backbone"},
    {"query": "dtransfusion 模块的分层结构", "kind": "table", "keyword": "LAYER-WISE structure"},
    {"query": "OrthoC3 模块的组成", "kind": "table", "keyword": "Structure of the OrthoC3"},
    {"query": "LGP-DETR 消融实验的 AP 结果", "kind": "table", "keyword": "Ablation experiments"},
    {"query": "导光板缺陷数据集的检测结果", "kind": "table", "keyword": "light guide plate defect"},
    {"query": "织物缺陷数据集的检测结果", "kind": "table", "keyword": "fabric defect dataset"},
    {"query": "LGP-DETR 整体框架包含哪些模块", "kind": "figure", "keyword": "LGP-DETR模型的架构图"},
    {"query": "缺陷检测结果的可视化示例", "kind": "figure", "keyword": "六类缺陷"},
]

ProgressCb = Callable[[int], Awaitable[None]]


async def _resolve_gold(db: AsyncSession, kind: str, keyword: str) -> list[str]:
    """按 DOI + kind + 关键词解析当前库中的黄金 chunk id。"""
    doc = (
        await db.execute(select(Document).where(Document.doi == DOC_DOI))
    ).scalar_one_or_none()
    if doc is None:
        raise RuntimeError(f"未找到 DOI={DOC_DOI} 的文档")
    rows = (
        await db.execute(
            select(DocumentChunk.id, DocumentChunk.chunk_metadata, DocumentChunk.content)
            .where(DocumentChunk.document_id == doc.id)
        )
    ).all()
    return [
        str(cid)
        for cid, meta, content in rows
        if (meta or {}).get("kind") == kind
        and keyword.lower() in (content or "").lower()
    ]


async def _run_case(db: AsyncSession, query: str, kind_filter: list[str] | None) -> list[str]:
    chunks = await retrieve_chunks(
        db,
        query,
        user_id=EVAL_USER_ID,
        research_direction=DIRECTION,
        kind_filter=kind_filter,
        top_k=TOP_K,
    )
    return [str(c.id) for c in chunks]


async def run() -> dict:
    """执行全部用例，聚合 recall 指标。"""
    async with AsyncSessionLocal() as db:
        rows: list[dict] = []
        table_recalls: list[float] = []
        figure_recalls: list[float] = []
        plain_surfaced = 0
        plain_total = 0

        for case in CASES:
            gold = await _resolve_gold(db, case["kind"], case["keyword"])
            if not gold:
                rows.append(
                    {"query": case["query"], "kind": case["kind"], "note": "无黄金块", "recall_at_k": None}
                )
                continue
            filtered = await _run_case(db, case["query"], [case["kind"]])
            recall = len(set(filtered) & set(gold)) / len(gold)
            (table_recalls if case["kind"] == "table" else figure_recalls).append(recall)

            plain = await _run_case(db, case["query"], None)
            plain_surfaced += len(set(plain) & set(gold))
            plain_total += len(gold)
            rows.append(
                {
                    "query": case["query"],
                    "kind": case["kind"],
                    "recall_at_k": round(recall, 3),
                    "hits": len(set(filtered) & set(gold)),
                    "gold": len(gold),
                    "plain_hits": len(set(plain) & set(gold)),
                }
            )

        def _mean(values: list[float]) -> float:
            return round(sum(values) / len(values), 3) if values else 0.0

        return {
            "rows": rows,
            "table_recall_at_k": _mean(table_recalls),
            "figure_recall_at_k": _mean(figure_recalls),
            "plain_surface_rate": round(plain_surfaced / plain_total, 3) if plain_total else 0.0,
        }


def print_report(report: dict) -> None:
    print("=" * 72)
    print("多模态检索评测（LGP-DETR 真实论文，黄金块按 DOI+kind 解析）")
    print("=" * 72)
    print(f"{'问题':<34} {'kind':<7} {'Recall@5':>9} {'命中':>7} {'普通浮现':>7}")
    print("-" * 72)
    for r in report["rows"]:
        if r.get("note"):
            print(f"{r['query'][:32]:<34} {r['kind']:<7} {'—':>9} {r['note']}")
            continue
        print(
            f"{r['query'][:32]:<34} {r['kind']:<7} {r['recall_at_k']:>9.2f} "
            f"{r['hits']:>2}/{r['gold']:<3} {r['plain_hits']:>2}/{r['gold']:<3}"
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
