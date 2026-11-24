# 系统评测（Evaluation）

为 RAG 文献问答构建的可复现评测子系统，核心能力：

1. **评测集**：JSONL 格式的黄金数据集，支持通用种子集与基于真实语料的本地黄金集。
2. **评测界面**：`/eval`（侧边栏「系统评测」），可触发评测、查看运行记录与详情，
   详情页导出 JSON 报告（`/eval/runs/{id}/json`）。
3. **Wiki 使用对比**：每题以「无 Wiki（仅文献分块）」与「有 Wiki（分块 + 知识库页）」
   两种模式跑生产检索链路，输出对比指标，量化知识库 Wiki 对问答质量的贡献。

检索链路默认开启**混合检索**（向量 + 关键词双通道，RRF 融合，
`RAG_HYBRID_KEYWORD_ENABLED=false`，v2 仅对向量候选 boost）：关键词通道复用
查询词提取与 ILIKE 命中打分，对方法名/术语/数值类细节题是向量通道的互补。
默认开启 **rerank 精排**（`RAG_RERANK_ENABLED=true`，BAAI/bge-reranker-v2-m3）：
向量取 top-15 候选后精排截断到 top-6，是当前指标的最大设计杠杆
（MRR +22% / NDCG +11%，实测见 `docs/LEARNING.md`）。对比评测可设
`RAG_RERANK_ENABLED=false` / `RAG_HYBRID_KEYWORD_ENABLED=true` 重跑同一评测集。

评测运行在 Celery worker 中（含 embedding 与可选 LLM 调用，属长任务）；
结果写入 `eval_runs` 表，不修改任何生产数据。

## 专项评测 runner（命令行，无界面）

容器内运行，覆盖意图分流/多模态/合规/解析质量四条专线：

```bash
# 意图分流黄金集：28 条典型问题 → 期望路由（casual/knowledge/literature、
# 子模式、检索开关、低置信度降级、上下文检索 query），完全离线可重复
python -m eval.intent_runner [--dataset intent_seed] [--verbose]

# 内容合规：敏感词命中率/误报率，图片拦截率/误杀率（内置标注样本）
python -m eval.compliance_runner [--verbose]

# 解析质量：真实 PDF 的表格/图注/DOI 检出与自标注召回
python -m eval.parse_quality_runner --dir /app/uploads [--pattern *.pdf]

# 多模态检索：表格/图块按类型定向检索 Recall@5（黄金块来自真实论文）
python -m eval.multimodal_runner
```

- `intent_runner`：意图分流黄金集离线评测（数据集 `eval/datasets/intent_seed.jsonl`）。
  每条用例为「典型问题 → 期望路由决策」：category/mode/检索开关，LLM 分支用例通过
  `mock_llm` 字段注入 canned 响应（低置信度降级、need_web、survey 判定），
  追问用例校验上下文检索 query 的历史拼接与自包含查询不被污染。全程不访问网络
  与真实密钥，作为意图层的回归锁（`tests/test_eval_intent_runner.py`）。
- `compliance_runner`：使用真实敏感词表（AC 自动机）与 VLM `safe` 字段判定，
  输出命中/拦截/误杀率；样本为固定标注集，可作回归基线。
- `parse_quality_runner`：对真实 PDF 统计表格检测数（含无边框表格图注锚点方案）、
  图注配对数、参考文献、DOI 抽取；"期望"数取自文本中 Table/Fig 编号去重（自标注，
  含正文引用故可能偏高）。实测 4 篇真实论文：表格召回 0.85（按篇平均；合并计数 24/33）、图注召回 1.00、DOI 4/4。
- `multimodal_runner`：针对已入库真实论文的表格/图块黄金 chunk 跑
  `retrieve_chunks(kind_filter=[...])`，并对比普通检索的自然浮现率。
  实测：表格/图块定向检索 Recall@5 = 1.00，普通检索自然浮现率 0.75——
  说明表格/图内容在普通向量检索下不一定排进前列，按类型定向检索更可靠。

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
- 检索参数：触发表单可设置 **Top-K**（默认 8，范围 1-20）与**每篇分块上限**
  （默认 5，范围 1-10），同一评测集可用不同参数对比召回；参数持久化在
  `eval_runs` 表并在详情页展示。调参示例：golden_seed 上 top_k=8/每篇 5 块，
  分块 Recall 0.467→0.533、NDCG 0.492→0.517、综合上下文覆盖率 0.43→0.68。
  注意最终上下文仍受 `rag_context_max_items`（默认 6）截断，调参主要改善
  融合阶段的候选质量；单纯放宽条目数（6→10）会因 top_k 窗口与字符预算
  截断反而降低 Wiki 覆盖率，需同步放宽窗口与预算。
- 命令行（容器内）：

```bash
docker compose exec app python -c "
import asyncio
from app.database import AsyncSessionLocal
from app.services import eval_service
from app.tasks.eval_tasks import _run_evaluation_async

async def main():
    async with AsyncSessionLocal() as db:
        run = await eval_service.create_eval_run(
            db, name='CLI 评测', dataset='retrieval_seed', include_qa=False,
            user_id=run_creator_id, top_k=8, max_chunks_per_doc=5)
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
