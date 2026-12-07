# 研枢（Yanshu）· 自研 Agent 运行时的科研问答系统

> 不依赖重型 Agent 框架：从零实现可控工具调用循环（`TurnState` 防失控治理）、Hybrid RAG 检索评测闭环、物理断网 Docker 代码沙箱与全链路可观测，支持在线体验与一键 Docker Compose 部署。

![Python](https://img.shields.io/badge/Python-3.12-3776ab?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16%20%2B%20pgvector-4169e1?logo=postgresql&logoColor=white)
![Docker](https://img.shields.io/badge/Docker%20Compose-full%20stack-2496ed?logo=docker&logoColor=white)
![Tests](https://img.shields.io/badge/tests-1360%20cases-3fa34d)

## 30 秒看懂核心工程亮点

| 维度 | 痛点与设计 | 量化结果 |
| :--- | :--- | :--- |
| **Agent 防失控运行时** | 解决同一主题反复换词检索失控（实测峰值 29 次），将分散计数器收口为统一回合状态 `TurnState`（检索池上限 6 + 同词去重拦截 + 连续无进展熔断） | 支持 `eval_governance_ab.py` 一键复现 A/B 对比；24 条黄金任务零成本回归门禁 |
| **Hybrid RAG 检索闭环** | 多模态异步解析（标题硬边界 + 表格/图解/公式原子块）+ 精简前缀向量化（Contextual Embedding）+ BGE-Reranker 精排 | 12 篇同领域分层集 5 路消融：**文献命中 90.9%→100% · Recall 0.606→0.682 · MRR 0.500→0.818 · NDCG 0.476→0.640（图解召回 100%）** |
| **产物生成与沙箱隔离** | 文献转 PPT 全链路重构 + 物理断网 Docker 代码沙箱（只读文件系统 / 非 root / 1GB 限额 / 高危人工审批） | 文献转 PPT **302s → 16s** |
| **上下文与流式可靠性** | 工具/技能按需加载、记忆卡增量压缩（每轮省 1 次模型调用）、工具结果保头保尾裁剪、SSE 中断/停止后可靠落库 | 1360 条 pytest 用例 + 8 场景 Playwright 浏览器冒烟 |

## Agent 运行时与系统架构

```mermaid
flowchart LR
    U[用户提问 / SSE] --> R[意图分流]
    R -->|快速问答| RAG[Hybrid RAG<br/>pgvector + 关键词 + BGE-Reranker]
    R -->|工作模式| LOOP[自研 Agent 循环]

    subgraph 可控运行时
        LOOP <--> TS[TurnState 防失控<br/>检索池≤6 · 同词拦截 · 无进展熔断]
        LOOP <--> MEM[上下文治理<br/>记忆卡增量压缩 · 保头保尾裁剪]
    end

    LOOP --> TOOLS[工具层 · 按需加载<br/>本地/学术/网页 · HTTP/MCP · 12 科研技能]
    TOOLS --> SB[断网代码沙箱<br/>人工确认 · 只读 · 1GB]
    LOOP --> OBS[可观测与评测<br/>qa_runs · 24 条黄金任务 · 可选 AgentLens]
```

## 界面预览

| 工作模式（智能体轨迹 + 产物） | 智能问答 |
|---|---|
| ![工作模式](docs/screenshots/work-mode.png) | ![智能问答](docs/screenshots/chat-answer.png) |

| 运行观测 | 文献管理与知识包 |
|---|---|
| ![运行观测](docs/screenshots/observability.png) | ![文献管理](docs/screenshots/documents.png) |

| RAG 消融评测（12 篇分层集 · MRR 0.818） | |
|---|---|
| ![RAG 消融评测](docs/screenshots/eval-rag-ablation.png) | |

<details>
<summary>展开更多界面截图（工作台 / 知识卡片 / 文献库洞察）</summary>

| 工作台 | 知识卡片 |
|---|---|
| ![工作台](docs/screenshots/dashboard.png) | ![知识卡片](docs/screenshots/knowledge-cards.png) |

| 知识卡片详情 | 文献库洞察 |
|---|---|
| ![知识卡片详情](docs/screenshots/knowledge-card-detail.png) | ![文献库洞察](docs/screenshots/insights.png) |

</details>

## 核心能力

**三类问答模式**

- **快速问答**：意图分析 → 多路检索 → 流式生成，秒级响应，回答下方附编号来源。
- **工作模式**：自研 Agent 循环自主调用工具（检索 / 精读全文 / 执行代码 / 存笔记 / 入库 / 导出引用），
  可连续多轮完成任务；跑代码前要你确认，需要拿主意时会**主动提问**（选项按钮），
  最终产出**轨迹**（每步耗时与结果）、**结论**、**来源**、**产物卡**四块结构。
- **企业核查与分析**：文档证据不足时拒答，回答必须使用可映射原文的引用锚点；
  支持文档版本冲突提示，以及 CSV/XLSX 原始表格在隔离沙箱中计算。

**工作模式的扩展**

- **工作流与多智能体**：`/综述`、`/文献对比` 等斜杠命令或触发词可在对话里发起 YAML 定义的 DAG 工作流，
  节点输出落库、可断点续跑；另内置规划 / 检索 / 精读 / 撰写 / 审稿五角色多智能体流水线。
- **外部工具接入**：管理员可在设置页接入自定义 HTTP 接口（URL + 参数 Schema + 鉴权头）与 MCP 服务器，
  智能体按需展开调用。
- **技能库按需加载**：内置 12 个学术技能（第三方内容，来源见 `app/agent_skills/README.md`），
  智能体先看技能目录、需要时再读正文，节省上下文。
- **子智能体**：主智能体可派出只读子任务并行执行；子任务有独立会话与预算，不可递归，也不能绕过用户确认。

**检索与个人知识**

- 文献解析入库：PDF/DOCX/TXT/CSV/XLSX，表格 / 图注 / 公式分块，DOI 元数据回填；
  表格检索预览每个工作表最多 1000 个非空行并明确标记截断，`run_code` 可读取原始表格完整计算；
- **按领域分库**：上传时选择知识库（如「目标检测」「Agent 工程」），列表可按库筛选；
  不同领域的文献不混在一起，检索结果更聚焦；
- 语义检索（pgvector）+ 关键词兜底 + 精排；检索失败自动降级并在回答顶部说明；
- 学术检索多源并发（OpenAlex / Crossref 等），来源状态与耗时全程可见；
- **X-MOL 账号态检索**：用户绑定自己的 X-MOL 登录态（Playwright 远程登录，加密存储），
  结构化源不可用时自动兜底，中文文献覆盖明显提升；
- **期刊分区质量护栏**：导入中科院分区表 2025（21,771 刊）+ JCR 2025，论文标注
  「中科院 X 区」，推荐默认一二区优先、不足时补位候选；
- **知识卡片**：把笔记、精读结论和对话里值得保留的内容存成卡片，问答时会优先参考；
  不再为每篇文献自动生成摘要 / 实体 / 主题页，省掉无意义的 LLM 开销；
- **知识包分享**：把本人文献原文 + 知识卡片打包成 zip，别人导入后进入他自己的个人库，
  重新解析、去重；不做同领域实时可见，分享边界清晰；
- 个人文献库、笔记与收藏，全部按用户隔离。

**对话与记忆**

- 记忆卡增量压缩：早期对话自动摘要并落库，跨轮复用，不再每轮重算；
- **跨会话对话画像**：从记忆卡凝练主题 / 方法 / 数据集 / 未解决问题，跨会话累积并
  注入工作模式系统提示，越用越懂你；
- **上下文用量徽章**：输入区实时显示本次上下文规模（问答=历史估算及是否已压缩，
  工作模式=上下文规模 + 轮数 / 累计 token），长会话不再"黑箱"；
- 工作模式多轮上下文：追问能接住上文；会话自动生成短标题。

**工程化与安全**

- Agent 防失控：轮次安全上限（100）、同参重复调用拦截、连续 2 轮检索无结果熔断、单次模型调用超时与心跳；
  聊天页工作模式默认不设墙钟与 Token 硬上限，评测 / API 入口仍有预算（默认 300 秒）；
  循环检测（重复调用自动收走工具）；连续 2 轮检索无结果会主动熔断，短/歧义问题先澄清再开工；
- 代码执行在独立沙箱容器：断网、只读文件系统、1GB 内存上限、产物自动回收；
  前台与后台命令均受并发锁和有界自愈约束，生产 Redis 故障时停止高风险执行；
- **个人知识库隔离**：统一用户角色 + 隐藏管理员；会话、文献、知识卡片按 `user_id` 隔离；
  聊天指定文献、Wiki 检索、知识卡片编辑都会校验归属，不跨用户读取；
- 观测：每次任务的状态、各阶段耗时、检索命中、错误环节均可追溯；
- 评测三层：**1360 个自动化测试**（pytest）；**24 条 Agent 黄金任务** mock 门禁（断言该调/禁调工具、
  步数上限，零成本回归）；**浏览器冒烟 8 场景一条命令**（真实点击验证真流式、轨迹、
  侧栏、命令菜单与外部源可用性）；
- 意图分流与检索黄金集，qa_runs 指标（好评率 / 出错环节分布）。

## 架构

```mermaid
flowchart TB
    U[浏览器] --> G[Nginx / Caddy]
    G --> APP[FastAPI 应用]

    subgraph 应用进程
        APP --> LOOP[Agent 循环<br/>工具白名单 · 预算止损 · 循环检测]
        APP --> RAG[RAG 流水线<br/>意图分析 · 多路检索 · 引用]
        APP --> OBS[观测与评测<br/>qa_runs · pipeline_steps]
    end

    APP --> PG[(PostgreSQL 16<br/>+ pgvector)]
    APP --> RD[(Redis)]
    APP --> SX[SearXNG 元搜索]
    APP --> SB[代码沙箱<br/>独立容器 · 断网 · 限额]
    CE[Celery Worker / Beat] --> PG
    CE --> RD
    APP --> LLM[LLM API<br/>OpenAI 兼容]
    APP --> EMB[Embedding / Rerank API<br/>可切换本地 Ollama]
```

## 技术栈

- **后端**：FastAPI、SQLAlchemy 2.0 async、asyncpg、Pydantic、Alembic
- **数据**：PostgreSQL 16 + pgvector、Redis
- **异步任务**：Celery + Celery Beat
- **前端**：Jinja2、HTMX、Alpine.js、Bootstrap 5、SSE 流式（marked + DOMPurify + highlight.js + KaTeX）
- **基础设施**：Docker Compose、Nginx（或 Caddy）、SearXNG、独立代码沙箱容器
- **AI**：OpenAI 兼容 LLM API、Embedding / Rerank（支持本地 Ollama）

## 快速开始

```bash
# 1. 准备配置
cp .env.example .env
# 填写：DB_PASSWORD、JWT_SECRET、SECRET_KEY、LLM_API_KEY、LLM_BASE_URL、LLM_MODEL
# 可选：SANDBOX_TOKEN（代码沙箱鉴权）、EMBEDDING_*（语义检索）、RAG_RERANK_*

# 2. 启动全栈
docker compose up -d

# 3. 首次迁移
docker compose exec app alembic upgrade head

# 4. 访问 http://localhost
```

- 代码沙箱只连接内部网络，无外网访问；`SANDBOX_TOKEN` 为空时 `run_code` 返回"未配置"，不影响其他功能。
- 从旧版升级到表格输入版本时，需重建沙箱镜像并重启应用：
  `docker compose build sandbox && docker compose up -d --no-deps sandbox && docker compose restart app celery-worker celery-beat`；
  重启前先确认没有正在执行的用户任务。
- 语义检索可接外部 OpenAI 兼容 Embedding API，也可用本地 Ollama（`docker compose up -d ollama` 后
  `ollama pull bge-m3`）；切换 embedding 模型后需全量重嵌入。
- 健康检查：`/health/live`（进程存活）、`/health/ready`（PostgreSQL + Redis 就绪）、
  `/health/ai`（LLM / Embedding / Rerank 依赖快照，不含密钥）。

## 快速体验（测试号）

登录页点「**一键体验（测试号）**」即可直接进入（部署时开启 `TEST_LOGIN_ENABLED`
并配置 `TEST_LOGIN_EMAIL`）；也可以用账号密码登录：

- 账号：`test@313070.xyz`
- 密码：`yanshu-test`

测试号里预置了 9 篇目标检测（PCB/工业缺陷检测）领域文献，可直接体验 RAG 问答与
Agent 工作模式。这些文献由作者账号**按篇共享**（只读、可随时撤销）：作者新增文献后，
在「文献列表 → 共享我的文献」里勾选共享，测试号才会看到；这样不同领域的文献不会
混进对方的检索结果。测试号受每用户每日 200 次问答额度（`USER_DAILY_CHAT_LIMIT`）约束。

## 测试

```bash
make check                                                  # 一键门禁：ruff + JS 语法 + 全量 pytest
make test ARGS="-q tests/test_documents.py"                 # 只跑指定测试
docker compose exec -T app python /app/gui-test/smoke.py    # 浏览器冒烟（8 场景 / 约 30s）
```

当前基线：1360 passed / 1 skipped（约 70 秒）。提交前钩子用 `make hooks` 安装（只跑 ruff，几秒完成）。

## 运维

- 每日数据库备份由 compose 的 `backup` 服务自动执行（产物在 `./backups/`，保留 14 天）；
  `make backup` 手动补一次，`make restore` 做恢复演练（还原到临时库并对账，不碰生产库）。
- 所有长驻服务设了 `restart: unless-stopped`，进程崩溃或引擎重启后自动拉起。
- 完整 runbook：[docs/OPS-运维手册.md](docs/OPS-运维手册.md)。

## 目录结构

```
app/
├── routers/          # HTTP 路由（chat / documents / search / qa_runs / wiki ...）
├── services/         # 业务层：RAG、Agent 循环（agent_loop / agent_turn_state / agent_tools + 子模块）、检索、记忆、沙箱、观测
├── models/           # SQLAlchemy 模型
├── templates/        # Jinja2 页面
├── static/           # 前端资源（chat.js / chat.css ...）
├── agent_skills/     # 内置学术技能（第三方内容，来源见该目录 README）
├── workflows/        # 内置工作流定义（YAML）
└── management/       # 运维型命令行脚本（重建、重嵌入、批量导入）
alembic/              # 数据库迁移
scripts/              # 备份/恢复/门禁/评测脚本（run_agent_eval.py、eval_governance_ab.py ...）
sandbox/              # 代码执行沙箱服务（独立容器）
deploy/               # 服务器部署脚本
docs/                 # 架构、设计、开发与项目日志
eval/                 # 评测集与 Agent 黄金任务
gui-test/             # 浏览器冒烟测试（smoke.py）
tests/                # pytest 测试
docker-compose.yml
docker-compose.agentlens.yml  # 可选：本机启用 AgentLens 可观测面板时叠加使用
```

## 文档

- [系统架构与数据库设计](docs/ARCHITECTURE.md)
- [开发规范与流程](docs/DEVELOPMENT.md)
- [运维手册（备份/恢复/自愈演练）](docs/OPS-运维手册.md)
- [项目日志（逐次变更与验证）](PROJECT_LOG.md)
- [技术决策与排障记录](docs/LEARNING.md)

## 部署说明

- 生产：`APP_ENV=production`、强随机 `SECRET_KEY` / `JWT_SECRET`、`COOKIE_SECURE=true`；
  PostgreSQL / Redis 仅监听本机，外部流量走反向代理。
- 服务器自动部署脚本见 [deploy/auto_deploy.sh](deploy/auto_deploy.sh)（拉取 main → 迁移 → 重建应用容器，保留本地 Caddyfile 改动）。

## 许可证

MIT
