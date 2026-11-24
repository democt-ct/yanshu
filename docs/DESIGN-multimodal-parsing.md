# 多模态解析与知识库内容完善 — v1 设计

> 状态：P0（视觉解耦）+ P1（内容合规核心）+ P2（PDF 结构化，PyMuPDF 表格）**已实现**；
> P3（知识库完善）**已实现**（检索类型过滤 + DOI→Crossref 回填 + 图块识别，2026-08-23）；
> 图块 VLM 描述待 VISION key；marker 为可选后端（OCR/公式时才需要）。
> 目标：把 PDF（论文）与图片（图表/截图）两类输入，建成一条「安全合规 → 版式理解 →
> 结构化抽取 → 语义切分 → 向量化 → 可评测」的完整管线，并明确知识库最终承载的内容形态。
> 复用策略：整体自研、组件拼装。PDF 结构化增强用 **marker**（Apache-2.0）；敏感词库用
> 现成中文词表；图片合规主通道走 VLM 分类，不引入弱 NSFW 小模型。

## 0. v1 实现记录（P0+P1）

已落地：
- `_parse_image` 视觉配置解耦 + 一次调用输出 `{safe, category, caption, text_ocr, unsafe_reason}`。
- `content_safety_service.py`：AC 自动机敏感词 + 图片安全判定（读 VLM `safe`）+ 类型分发。
- `image_sanitizer.py`：JPEG/PNG 字节级元数据剥离（EXIF/GPS），上传自动执行。
- `documents.content_safety` 列 + 迁移 `b7d1c2e3f4a5`；流水线解析后即判定并写列；
  共享文档非 safe 强制 `rejected_safety`。
- 配置 `CONTENT_SAFETY_ENABLED` / `CONTENT_SAFETY_WORDS_PATH`（默认词表
  `app/data/sensitive_words.txt` 种子）。
决策（沿用待定项推荐值）：图片 `safe=false` 入个人库+标记拦截；`content_safety` 用新列；
敏感词用内置种子词表（路径可替换 fwwdn/tencent 完整库）。

---

## 1. 目标与原则

- **简历主线**：自研管线为骨架，现成组件补空白；能讲「架构 + 选型判断 + 量化评测」三层故事。
- **许可红线**：仓库为 MIT，只引入 Apache-2.0 / MIT / BSD 组件；不引入 GPL/AGPL（marker=Apache-2.0 安全）。
- **渐进**：每一步可独立上线、可回滚、有测试与评测指标，不搞大爆炸重构。

## 2. 现状盘点

| 环节 | 现状 | 空白/增强点 |
|---|---|---|
| 上传安全 | 扩展名 + MIME + 魔数 + 大小 + 原子写入 + UUID 名（`upload_service.py`） | 图片 EXIF 脱敏 |
| PDF 版式 | 双栏检测、阅读序、标题识别、句子切分（`document_parser.py`） | 表格 / 公式 / 图-图注结构化 |
| 数据清洗 | 页码纯数字过滤 | 页眉页脚去重、连字符合并、连字归一、参考文献段标记 |
| 分块 | 语义分块 + 标题前缀 + `embed_content` 去前缀向量（`document_chunker.py`） | 表格/图/公式作为原子块类型 |
| 图片 | VLM 中文描述（`_parse_image`） | 结构化输出（safe+caption+OCR）、去重、**视觉配置已因本地 embedding 切换而失效** |
| 内容合规 | 无 | 内容安全检测（图片 VLM 分类 + 文本敏感词） |
| 方向审核 | 标题+摘要余弦 + LLM + confirmed（`document_audit_service.py`） | 图片用描述文本适配 |
| 评测 | 检索黄金集 + Recall/MRR/NDCG（`eval/`） | 清洗/合规/多模态评测集 |

## 3. 总体架构

```
PDF/图片 ─▶ [0 上传安全] ─▶ [1 内容安全] ─▶ [2 版式理解/结构化] ─▶ [3 清洗]
    ─▶ [4 语义切分] ─▶ [5 向量化] ─▶ [6 方向审核] ─▶ 入库(文档+chunks+wiki)
                                                         └▶ [7 检索/溯源]

组件选型：
  2(表格/公式/OCR) : marker (Apache-2.0, 独立 sidecar 服务 pdf-struct)
  1(图片合规+描述) : VLM Qwen2.5-VL (SiliconFlow, 结构化 JSON 输出)
  1(文本敏感词)    : 自研 AC 自动机 + 现成词表 (fwwdn/sensitive-stop-words)
  5(向量)          : 本地 Ollama bge-m3 (已接入)
  7(向量检索)      : pgvector + rerank(外部 SiliconFlow)
```

## 4. PDF 管线 v1（自研 + marker 增强）

### 4.1 解析后端可插拔（✅ 已实现）

- `document_parser.py` 的 `_parse_pdf` 拆成「后端选择」：
  - `backend = "builtin"`（默认）：现有 PyMuPDF 自研管线，产出 `ParsedDocument`。
  - `backend = "marker"`：调 marker 服务（`pdf_struct_client.py`），映射回 `ParsedDocument`
    的 `text` + `sections`（sections 带 `kind`）；失败自动回退 builtin。
- 通过配置 `PDF_PARSE_BACKEND`（默认 builtin）切换；同一篇文献可两后端跑 A/B，供评测对比。
- 上传时 `extract_paper_metadata` 始终用内置解析器，避免 marker 慢路径进请求。

### 4.2 表格结构化：PyMuPDF 内置能力（✅ 已实现，零新依赖）

- 采用 **PyMuPDF 内置 `page.find_tables()`**（1.24.7 自带）做有线表格检测与抽取，转 Markdown
  表格，`kind="table"` 的 section 按阅读序穿插；表格 bbox 内的正文文本块跳过避免重复。
- **无边框表格回退**（真实论文压测发现，2026-08-24）：真实期刊表格多无表格线，`find_tables()`
  检不出。以「Table N」图注为锚点抓取表格区域（含图注+行合并块处理），实测 4 篇真实论文
  表格 0 → 6/5/7/6，启发式过滤（行长/多列/图注动词/结尾标点）压制误检。
- 结论：**marker 不再是必需**。它依赖 PyTorch + 多模型 + GPU，仅当需要更高精度表格/
  扫描版 OCR + 公式 LaTeX 识别时才值得引入，作为可选后端（`PDF_PARSE_BACKEND=marker`
  契约已在 `pdf_struct_client.py` 就绪）。

### 4.3 marker 输出 → 块类型映射（✅ 映射已实现，检出依赖可选 sidecar）

marker JSON 的块类型映射到我们的 `Chunk.kind`（`map_struct_to_parsed`）：

| marker block | 我们 kind | 入向量内容 | 备注 |
|---|---|---|---|
| Text | `text` | 段落文本 | 现有逻辑 |
| Table | `table` | Markdown 表格文本 | 已由 PyMuPDF 内置实现，marker 为增强选项 |
| Figure | `figure` | `[图N] caption + VLM 描述` | 图本体走 VLM 描述，见 §5 |
| Equation | `formula` | LaTeX 文本 | 原子块，不被句子切分器切碎（marker 可选） |
| Reference 段 | `ref` | 文本（检索降权/排除） | 清洗后标记 |

### 4.4 数据清洗（✅ 已实现）

- 行尾连字符断词合并：`distri-\nbuted` → `distributed`（直接影响关键词召回）。
- 连字归一：fi/fl/ffi/ffl ligature 拆回字符。
- 参考文献段识别：`References/Bibliography/参考文献` 起止标记 `kind=ref`。
- （页眉页脚已由原 50pt 区域规则排除。）

### 4.4 数据清洗（自研，逐条可测）

1. 页眉页脚/页码/水印：跨页重复固定文本行去重（期刊名、DOI、版权行只留一次）。
2. 连字符断词合并：`distri-\nbuted` → `distributed`（直接影响关键词召回）。
3. 连字归一：fi/fl ligature 拆回字符。
4. 参考文献段识别：`References/Bibliography` 起止标记为 `ref`，检索降权。
5. 全角/半角、空白归一。

## 5. 图片管线 v1

### 5.1 单次 VLM 结构化输出（修 + 增强 `_parse_image`）

- 先修视觉配置：`base_url = settings.vision_base_url`、`key = settings.vision_api_key`，
  **不再回退 embedding/llm 配置**（否则图片解析在本地 embedding 接入后已失效）。
- 一次调用输出结构化 JSON：`{safe, category, caption, text_ocr, unsafe_reason}`。
  - `caption` 入向量（中文描述，bge-m3 多语言可检索）。
  - `text_ocr` 作额外检索字段（命中图内文字的关键词召回）。
  - `safe=false` → 拒绝进共享池，走合规拦截（§6）。

### 5.2 隐私与去重

- EXIF/GPS 剥离：上传即用 Pillow 重写图片去元数据。
- 感知哈希（pHash）去重：同图/改尺寸重复上传拦截。

## 6. 内容合规体系 v1（五层）

| 层 | 作用 | v1 落点 |
|---|---|---|
| L0 上传安全 | 扩展名/MIME/魔数/大小/原子写/UUID 名 | 已有；加 EXIF 剥离 |
| L1 内容安全 | 图片 VLM 安全分类 + 文本敏感词 | **新增** |
| L2 方向相关 | 方向画像余弦 + LLM + confirmed | 已有；图片用描述适配 |
| L3 权限溯源 | 共享池方向隔离、本人可见/删除 | 已有 |
| L4 合规留痕 | 判定来源/模型版本落 `review_status/review_reason` + 日志 | 半有；补全 |

- 图片：VLM 结构化输出的 `safe` 字段 → `safe=false` 时 `review_status="rejected_safety"`
  （入个人库 + 拦截标记，本人可见、不共享），`review_reason=unsafe_reason`。fail-closed：
  VLM 判定失败默认拦截，不默认放行。
- 文本：自研 AC 自动机 + 现成敏感词表（fwwdn 或 tencent 词库），命中即标记。
- 字段：加 `content_safety` 小列（String, nullable）语义清晰，迁移小；或复用 review_status 枚举。

## 7. 知识库内容模型（「完善知识库内容」的核心）

一篇文献入库后，知识库最终承载的**结构化内容**（不只是散文本）：

```
Document（元数据：title/author/journal/DOI/year/venue/direction/visibility/review_*）
├── sections 树（标题层级，H1/H2）
├── chunks（按 kind 分类）
│   ├── text     : 正文段落（含标题前缀 + 去前缀向量）
│   ├── table    : Markdown 表格
│   ├── figure   : [图N] caption + VLM 描述 + 原图引用
│   ├── formula  : LaTeX 公式
│   └── ref      : 参考文献（降权）
├── figures     : PDF 内嵌图（VLM 描述，可被问答命中）
├── wiki       : 方向级实体/主题摘要（共享过审才生成）
└── 溯源       : 上传者、审核状态/理由、来源（上传/网页导入）
```

「完善」体现在三点：
1. **结构化颗粒度**（✅）：表格/图/公式独立成块、带类型，检索可按 `kind` 过滤
   （`retrieve_chunks(kind_filter=[...])`），并默认排除参考文献块。
2. **元数据补全**（✅）：PDF 提取 DOI → Crossref 回填期刊/年份/作者（`METADATA_ENRICHMENT_ENABLED`），
   `documents` 新增 `doi`/`year` 列。
3. **可检索的视觉内容**（部分）：内嵌图 + 图注配对为 `kind="figure"` 块（已实现）；
   VLM 图注描述入向量需 VISION key 后接入。

## 8. 评测与可观测

- 检索：沿用 `eval/` 黄金集 + Recall/MRR/NDCG/覆盖率。
- 清洗（✅）：`eval/parse_quality_runner.py` 统计表格/图注/DOI 检出与自标注召回
  （实测 4 篇真实论文：表格召回 0.85（按篇平均；合并计数 24/33）、图注召回 1.00、DOI 4/4）。
- 合规（✅）：`eval/compliance_runner.py` 输出敏感词命中/误报、图片拦截/误杀
  （实测命中 100%/误报 0%，拦截 100%/误杀 0%）；`tests/test_compliance_eval.py` 阈值回归。
- 多模态（✅）：`eval/multimodal_runner.py` 对真实论文表格/图块测 `kind_filter` 定向检索
  Recall@5=1.00 vs 普通检索自然浮现 0.75。

## 9. 分阶段实施计划（✅ 全部落地）

| 阶段 | 内容 | 状态 |
|---|---|---|
| P0 | 视觉配置解耦，恢复图片解析 | ✅ |
| P1 | 图片 VLM 结构化 + EXIF 剥离 + 敏感词 + `content_safety` | ✅ |
| P2 | `PDF_PARSE_BACKEND` 可插拔 + 清洗 + 块类型 + PyMuPDF 表格 | ✅ |
| P3 | 图块识别（caption 配对）+ DOI→Crossref 回填 + 检索类型过滤 | ✅ |

每阶段：ruff + 单测 + 相关评测集；Docker 栈内冒烟。

## 10. 风险与许可

- marker 依赖重（PyTorch+模型），独立 sidecar + 可选 GPU；CPU 下禁用 OCR 做纯文字层降级。
- MinerU 许可自定义（NOASSERTION），本设计不采用，避免许可风险。
- 共享图片内容合规：VLM 分类覆盖涉黄/暴力/广告/二维码/证件，仍有盲区；MVP 靠
  fail-closed + 本人删除 + 溯源兜底，后续可加人工复核队列。
- 视觉/LLM 均为外部调用：超时、降级、不泄露密钥（沿用现有 http_client 约定）。

## 11. 待定决策

1. 图片合规拦截策略：`safe=false` 入个人库+标记（推荐）vs 直接拒绝不入库。
2. 敏感词库来源：fwwdn vs tencent 词库（或合并）。
3. marker sidecar 是否需要 GPU 版本；CPU 下是否接受"跳过公式/扫描页"的降级。
4. `content_safety` 用新列 vs 复用 review_status 枚举。
