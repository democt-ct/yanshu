# 系统评测（Evaluation）

为 RAG 文献问答构建的可复现评测子系统，核心能力：

1. **评测集**：JSONL 格式的黄金数据集，支持通用种子集与基于真实语料的本地黄金集。
2. **评测界面**：`/eval`（侧边栏「系统评测」），可触发评测、查看运行记录与详情，
   详情页导出 JSON 报告（`/eval/runs/{id}/json`）。
3. **Wiki 使用对比**：每题以「无 Wiki（仅文献分块）」与「有 Wiki（分块 + 知识库页）」
   两种模式跑生产检索链路，输出对比指标，量化知识库 Wiki 对问答质量的贡献。

评测运行在 Celery worker 中（含 embedding 与可选 LLM 调用，属长任务）；
结果写入 `eval_runs` 表，不修改任何生产数据。

## 数据集格式

文件：`eval/datasets/*.jsonl`（通用种子集，可提交）与 `eval/datasets/local/*.jsonl`
（本地黄金集，gitignore，基于真实语料）。每行一个 JSON：

```json
{
  "id": "seed-od-01",
  "query": "YOLO 系列目标检测算法的发展历程是怎样的？",
  "research_direction": "object_detection",
  "intent": {"category": "knowledge", "answer_mode": "default"},
  "answerable": true,
  "expected_doc_ids": [],
  "expected_chunk_ids": [],
  "expected_wiki_page_ids": [],
  "note": ""
}
```

- 必填：`id`、`query`。
- `expected_chunk_ids` / `expected_wiki_page_ids`：期望命中的文献分块 / Wiki 页 id。
  填写后可计算 Recall@k、MRR@k、NDCG@k 与综合上下文覆盖率；留空时仍输出
  平均条目数、Wiki 使用率、检索耗时与（可选）答案质量对比。

### 构建本地黄金集

1. 复制 `eval/datasets/retrieval_seed.jsonl` 到 `eval/datasets/local/` 并重命名。
2. 对每道题标注期望命中的分块 / Wiki 页 id（可从文献详情页或数据库查询获得）：

```sql
-- 查某篇文献的分块 id
SELECT id, chunk_index, left(content, 80) FROM document_chunks WHERE document_id = '<文档 UUID>';
-- 查某方向的知识库页 id
SELECT id, title, page_type FROM wiki_pages WHERE research_direction = 'object_detection' AND status = 'completed';
```

3. 在评测界面选择本地数据集触发评测，即可得到含黄金指标的 Wiki 对比报告。

## 指标口径

| 指标 | 定义 |
| --- | --- |
| Recall@k | Top-k 检索结果中命中的黄金条目数 / 黄金条目总数 |
| MRR@k | 第一个黄金条目的排名倒数（未命中为 0） |
| NDCG@k | 二值相关性下的归一化折损累计增益，衡量排序质量 |
| 文献级命中率@k | Top-k 检索是否召回了正确文献（按 expected_doc_ids 判定，较片段级宽松） |
| 综合上下文覆盖率@k | 任一黄金条目（分块或 Wiki 页）进入最终上下文的占比 |
| Wiki 使用率 | 有 Wiki 模式下检索到知识库页的题目占比 |
| 忠实度 / 相关性 | 问答评测（可选）：LLM-as-judge 按 1-5 打分，输出均分与 ≥4 通过率 |
| 无依据断言率 | 回答中出现无法被上下文支撑的断言的题目占比 |

说明：分块级 Recall/MRR/NDCG 只在含 `expected_chunk_ids` 的条目上计算，
Wiki 级指标只在含 `expected_wiki_page_ids` 的条目上计算，避免两类题目互相稀释。

## 运行方式

- 界面：登录后访问 `/eval`，选择数据集，可选勾选「问答评测」（每题 2 次 LLM
  生成 + 2 次评审，成本较高；结果缓存在 `eval/cache/`，重跑不重复计费）。
- 检索参数：触发表单可设置 **Top-K**（默认 5，范围 1-20）与**每篇分块上限**
  （默认 3，范围 1-10），同一评测集可用不同参数对比召回；参数持久化在
  `eval_runs` 表并在详情页展示。调参示例：golden_seed 上 top_k=8/每篇 5 块，
  分块 Recall@8 从 0.378（@5）提升到 0.489、无 Wiki 覆盖率 0.23→0.32。
  注意最终上下文仍受 `rag_context_max_items`（默认 6）截断，调参主要改善
  融合阶段的候选质量。
- 命令行（容器内）：

```bash
docker compose exec app python -c "
import asyncio
from app.database import AsyncSessionLocal
from app.services import eval_service
from app.tasks.eval_tasks import _run_evaluation_async

async def main():
    async with AsyncSessionLocal() as db:
        run = await eval_service.create_eval_run(db, name='CLI 评测', dataset='retrieval_seed', include_qa=False, user_id=run_creator_id)
    print(await _run_evaluation_async(str(run.id)))
asyncio.run(main())
"
```

## 可复现性

- 固定模型与参数：`llm_model`、`embedding_model`、`top_k` 记录在报告
  `summary.environment` 中；评审温度固定为 0。
- 评审调用显式携带 `reasoning_effort=low`：当前 LLM 为推理型模型，长输入评审时
  若不加限制会把输出预算全部消耗在思考过程上（`content` 为空），加此参数后
  思考开销大幅下降且仍可输出结构化 JSON；不支持的网关自动降级重试。
- 问答缓存 key 包含 top_k / max_chunks_per_doc，换参数重跑不会误用旧缓存。
- 外部搜索不参与检索评测（`include_web=False`），检索只依赖本地 pgvector 与 embedding。
- 问答答案与评审结果按「问题 + 模式」落盘缓存（`eval/cache/`），同配置重跑结果一致。
