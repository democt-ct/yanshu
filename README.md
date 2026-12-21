# 研枢（Yanshu）· Runtime v2 可控 Agent 基座（声明式场景包 + /studio 工作台 + 双域隔离）

> 不依赖重型 Agent 框架：从零演进至 **Runtime v2 极简微内核**（231 行，较 v1 缩减 84.6%）+ **7 个无状态 Hook**（含 KV-Cache 保护与两级长上下文主动压缩）+ **Postgres 三表断点续跑** + **声明式“目录即场景包”**，配套独立 React 19 `/studio` 多会话并发工作台、物理断网 Docker 代码沙箱与 AgentLens 全链路可观测。

![Python](https://img.shields.io/badge/Python-3.12-3776ab?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![React 19](https://img.shields.io/badge/React-19%20%2B%20Vite%20%2B%20TS-61dafb?logo=react&logoColor=black)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16%20%2B%20pgvector-4169e1?logo=postgresql&logoColor=white)
![Docker](https://img.shields.io/badge/Docker%20Compose-full%20stack-2496ed?logo=docker&logoColor=white)
![Tests](https://img.shields.io/badge/tests-1507%20passed-3fa34d)

## 30 秒看懂核心工程亮点

| 维度 | 痛点与设计 | 量化结果 |
| :--- | :--- | :--- |
| **Runtime v2 极简微内核 + 7 个无状态 Hook** | 拆解旧版 `agent_loop.py`（1,584 行 / 有效 1,335 行），构建零领域耦合异步状态机 `runtime/loop.py`（231 行 / 有效 206 行），所有规则收口为优先级管线：`SecurityPolicy(10)` → `ContextCompaction(15)` → `TurnBudget(20)` → `Approval(30)` → `ContextOffload(40)` → `CitationGuard(50)` → `AgentLens(90)` | 内核体积缩减 **84.6%**；单轮 6-Hook 调度中位数 **0.31 ms**；`ContextCompactionHook` 真值/视图分离，实测 Token 节省 **72.0%**（9,580 → 2,687）且 KV 前缀零破坏 |
| **Postgres 三表断点续跑 & 审批挂起** | `agent_runs` / `agent_run_messages` / `agent_checkpoints`（记录 `scenario_id` 与 `manifest_hash`）持久化执行态，支持 `ApprovalHook` 高危挂起与进程重启后 `resume_run()` 精准续跑 | 实测挂起写快照中位数 **8.92 ms**（G3 全链路挂起 34.42 ms / 恢复续跑 30.56 ms），已完成工具 **0 重跑** |
| **声明式“目录即场景包”（`app/scenarios/`）** | 每个子目录包含 `manifest.yaml` + `agent.md` + 可选 `skills/`，Pydantic 启动期 Fail-Fast 强校验与 SHA-256 指纹；内置 `general_agent`、`research`、`enterprise`、`learning_tutor` 4 个场景包 | 冷启动扫描校验中位数 **34.64 ms**；新增场景**零改 Python 代码**，安全底线不可绕过 |
| **React 19 工作台 `/studio` 与多会话并发** | `stream_broker.py` 后台独立执行 + 断线/切回自动补帧续流；新增 `/api/v2` 薄 JSON 路由与极简暖灰 `/studio` 工作台（工具原始入参/出参透明展开、按需右侧引用/产物/轨迹抽屉），同步统一 `/documents`、`/eval` 视觉语言与导航闭环 | 多会话并行不断流；非交互模式 `ask_user` 即时返回不再白等 600s；旧版 `/chat` 零回归 |
| **脏文档解析、沙箱兜底与评测闭环** | Word 表格全序解析（16 处 ★ 零丢失）、PDF 数量列认领、金额换行拼接、断网只读 Docker 代码沙箱；配套 `scripts/eval_runtime_v2_governance.py` 治理专项评测与 AgentLens 真实上报（含 `tool` / `retrieval` / `hook` Span） | 6 大治理专项 **6/6 PASS**（G5 大输出卸载压缩 **89.5%**）；10 题真机五桶抽样回归 **10/10 PASS**；全量 pytest **1507 passed, 1 skipped** |
| **科研问答零退化回归** | Hybrid RAG 检索闭环（多模态解析 + Contextual Embedding + BGE-Reranker 精排） | 12 篇同领域分层集 5 路消融：文献命中 90.9%→100% · MRR 0.500→0.818 · NDCG 0.476→0.640 |

## Runtime v2 架构与数据流

```mermaid
flowchart LR
    U["浏览器 /studio (React 19) & /chat"] --> B["stream_broker 后台任务<br/>多会话并发 / 断线补帧续流"]
    B --> SC["ScenarioRegistry (app/scenarios/)<br/>manifest.yaml + agent.md + skills"]
    SC --> LOOP["Runtime v2 微内核 (runtime/loop.py)<br/>231 行异步状态机"]

    subgraph H["7 个无状态 Hook 优先级管线"]
        H1["SecurityPolicy(10) · ContextCompaction(15)<br/>TurnBudget(20) · Approval(30)<br/>ContextOffload(40) · CitationGuard(50) · AgentLens(90)"]
    end

    LOOP <--> H
    LOOP <--> PG[("Postgres 三表断点<br/>agent_runs / messages / checkpoints")]
    LOOP --> TOOLS["工具层 · Hybrid RAG / 文献精读 / 网页检索"]
    TOOLS --> SB["断网只读代码沙箱<br/>人工确认 · 1GB"]
    H --> AL["AgentLens 观测台 (8800)<br/>scenario_version · tool/hook Span"]
```

## 界面预览

| 新版工作台 `/studio`（React 19 · 工具透明流） | 知识库与多模态解析（统一暖灰视觉） |
|---|---|
| ![新版工作台 /studio](docs/screenshots/studio-workbench.png) | ![知识库与多模态解析](docs/screenshots/documents.png) |

| 评测中心（统一视觉与 KPI 概览） | RAG 消融详情（MRR 0.818） |
|---|---|
| ![评测中心](docs/screenshots/eval-center.png) | ![RAG 消融详情](docs/screenshots/eval-rag-ablation.png) |

<details>
<summary>展开更多界面截图（旧版 /chat 工作台 / 外部学术检索 / 仪表盘）</summary>

| 旧版 `/chat` 工作模式 | 外部学术检索 |
|---|---|
| ![旧版工作模式](docs/screenshots/work-mode.png) | ![外部学术检索](docs/screenshots/search.png) |

| 仪表盘 |
|---|
| ![仪表盘](docs/screenshots/dashboard.png) |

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
- 评测三层：**1458 个自动化测试**（pytest）；**24 条 Agent 黄金任务** mock 门禁（断言该调/禁调工具、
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
- **前端**：React 19 + Vite + TypeScript + Tailwind + Zustand（`/studio` 工作台）；Jinja2 + HTMX + Alpine.js + Bootstrap 5（`/chat` 与管理页）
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

测试号里预置了 9 篇目标检测（PCB/工业缺陷检测）领域文献与 8 份真实政府采购标书/
合同样本（四川政府采购网公开文件），企业核查与分析模式顶部有 4 张快捷卡片
（报价表沙箱算术验算 / ★ 废标条款提取 / 合同红线风控 / 未约定条款合规拒答），
点卡片直接发起对应核查。这些文献由作者账号**按篇共享**（只读、可随时撤销）：作者新增文献后，
在「文献列表 → 共享我的文献」里勾选共享，测试号才会看到；这样不同领域的文献不会
混进对方的检索结果。测试号受每用户每日 200 次问答额度（`USER_DAILY_CHAT_LIMIT`）约束。

## 测试

```bash
make check                                                  # 一键门禁：ruff + JS 语法 + 全量 pytest
make test ARGS="-q tests/test_documents.py"                 # 只跑指定测试
docker compose exec -T app python /app/gui-test/smoke.py    # 浏览器冒烟（8 场景 / 约 30s）
```

当前基线：**1507 passed / 1 skipped**，治理专项评测 `docker exec lab-app python scripts/eval_runtime_v2_governance.py`（6/6 PASS，0 API 成本）。提交前钩子用 `make hooks` 安装（只跑 ruff，几秒完成）。

## 运维

- 每日数据库备份由 compose 的 `backup` 服务自动执行（产物在 `./backups/`，保留 14 天）；
  `make backup` 手动补一次，`make restore` 做恢复演练（还原到临时库并对账，不碰生产库）。
- 所有长驻服务设了 `restart: unless-stopped`，进程崩溃或引擎重启后自动拉起。
- 完整 runbook：[docs/OPS-运维手册.md](docs/OPS-运维手册.md)。

## 目录结构

```
app/
├── routers/          # HTTP 路由（chat / api_v2 / documents / search / qa_runs / wiki ...）
├── scenarios/        # 声明式场景包（general_agent / research / enterprise / learning_tutor）
├── services/
│   └── runtime/      # Runtime v2 微内核（loop / hooks / builtin_hooks / scenario_loader / postgres_store / adapter）
├── models/           # SQLAlchemy 模型（含 agent_runs / agent_run_messages / agent_checkpoints）
├── templates/        # Jinja2 页面（统一暖灰视觉语言）
├── static/           # 前端静态产物（studio/ React 构建输出 + 旧版 chat.js / style.css）
├── agent_skills/     # 内置学术技能（第三方内容，来源见该目录 README）
├── workflows/        # 内置工作流定义（YAML）
└── management/       # 运维型命令行脚本（重建、重嵌入、批量导入）
frontend/             # React 19 + Vite + TS 核心聊天工作台源码（构建到 app/static/studio/）
alembic/              # 数据库迁移
scripts/              # 备份/恢复/门禁/评测脚本（eval_runtime_v2_governance.py、run_agent_eval.py ...）
sandbox/              # 代码执行沙箱服务（独立容器）
deploy/               # 服务器部署脚本
docs/                 # 架构、设计、评测报告与演进摘要
eval/                 # 评测集与 Agent 黄金任务
gui-test/             # 浏览器冒烟测试（smoke.py）
tests/                # pytest 测试（1507 passed）
docker-compose.yml
docker-compose.agentlens.yml  # 可选：本机启用 AgentLens 可观测面板时叠加使用
```

## 文档

- [Runtime v2 架构演进摘要与实测开销](docs/RUNTIME_V2_SUMMARY.md)（标签：`v1.0-resume-baseline` / `v2.0-runtime-scenarios` / `v2.1-context-compaction`）
- [Runtime v2 治理专项评测与真机回归报告](docs/EVAL_RUNTIME_V2.md)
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
