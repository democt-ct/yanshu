# 研枢（Yanshu）· Runtime v2 单轨可控 Agent 基座（声明式场景包 + `/studio` 工作台 + 双域隔离）

> 不依赖重型 Agent 框架：已彻底退役旧版 `agent_loop.py` 与旧版 `/chat` 前端，收口为 **单轨 Runtime v2 极简微内核**（`loop.py` 384 行 / 有效 343 行，支持只读工具真并行）+ **9 大无状态 Hook 治理管线** + **Postgres 三表断点续跑** + **`app/scenarios/` 声明式场景包唯一真相源**，配套 `stream_broker` 多会话并发、56px 深黑左轨 React 19 `/studio` 工作台、物理断网 Docker 代码沙箱与 AgentLens 全链路可观测。

![Python](https://img.shields.io/badge/Python-3.12-3776ab?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![React 19](https://img.shields.io/badge/React-19%20%2B%20Vite%20%2B%20TS-61dafb?logo=react&logoColor=black)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16%20%2B%20pgvector-4169e1?logo=postgresql&logoColor=white)
![Docker](https://img.shields.io/badge/Docker%20Compose-full%20stack-2496ed?logo=docker&logoColor=white)
![Tests](https://img.shields.io/badge/tests-1462%20passed-3fa34d)

## 30 秒看懂核心工程亮点

| 维度 | 痛点与架构设计 | 实测结果 |
| :--- | :--- | :--- |
| **单轨 Runtime v2 微内核 + 9 大无状态 Hook + 只读真并行** | 彻底退役旧版 `agent_loop.py`（1,584 行 / 有效 1,335 行），全链路单轨切至零领域耦合异步状态机 `runtime/loop.py`（384 行 / 有效 343 行）；头部连续只读工具经 `before_tool` 后 `asyncio.gather` + `Semaphore(4)` 真并行执行并严格保序；所有策略收口为 9 个无状态 Hook 优先级管线：`TenantQuota(5)` → `SecurityPolicy(10)` → `ContextCompaction(15)` → `TurnBudget(20)` → `Approval(30)` → `PromptInjectionGuard(45)` → `ContextOffload(50)` → `CitationGuard(60)` → `AgentLens(90)` | 较旧引擎代码缩减 **75.8%**（v2.0 极简核 231 行，缩减 84.6%）；单轮 6-Hook 调度中位数 **0.31 ms**；`ContextCompactionHook` 真值/视图分离，实测 Token 节省 **72.0%**（9,580 → 2,687）且 KV 前缀零破坏 |
| **Postgres 三表书签快照 & 断点续跑** | `agent_runs` / `agent_run_messages` / `agent_checkpoints`（含 `scenario_id` 与 `manifest_hash`）持久化执行态，支持 `ApprovalHook` 高危审批挂起与服务重启后 `resume_run()` 精准续跑 | 单次写快照中位数 **8.92 ms**；G3 审批挂起落库 **34.42 ms**、批准后断点恢复续跑 **30.56 ms**（~30 ms），已完成工具 **0 重跑** |
| **声明式场景包唯一真相源（`app/scenarios/`）** | 精简 `mode_presets.py`，以 `app/scenarios/<id>/manifest.yaml + agent.md + skills/` 为唯一配置真相源，Pydantic 启动期 Fail-Fast 校验 + SHA-256 指纹；内置 `general_agent`、`research`、`enterprise`、`learning_tutor` 4 场景包及通用/专属双层技能目录按需加载 | 冷启动扫描校验中位数 **34.64 ms**；新增场景**零改 Python 代码**，底座安全底线不可绕过 |
| **56px 左轨 React 19 `/studio` 与多会话并发** | 退役旧版 `/chat` HTMX 模板（`/chat` 统一 `302 -> /studio`）；`stream_broker.py` 后台独立执行 + 断线/切回自动补帧续流；单色极简视觉体系，支持按轮次分段 `ThinkingTimeline` 思考时间线、工具原始 I/O 按 `call_id` 透明展开、四大模式联网默认关闭由用户自由开关，以及拆分后的独立系统设置子页（模型档案 / 自定义工具 / MCP / 注册准入与账号） | 多会话并行不断流；非交互模式 `ask_user` 即时返回不再死等 600s（合同红线单题由 685.4s 降至 **29.69s**） |
| **脏文档解析、断网沙箱与双层评测闭环** | Word 表格全序解析（16 处 ★ 零丢失）、PDF 数量列认领、金额换行拼接、物理断网只读 Docker 代码沙箱（1GB / 人工确认）+ 间接提示词注入隔离与出站密钥脱敏；配套确定性治理专项评测与 AgentLens 观测联动（`scenario_version` + `tool`/`retrieval`/`hook` Span） | 6 大治理专项 **6/6 PASS**（大输出卸载压缩 **89.5%**）；10 题真机五桶抽样回归 **10/10 PASS**；全量 pytest **1462 passed, 1 skipped** |
| **科研问答零退化回归** | Hybrid RAG 检索闭环（多模态解析 + pgvector 语义/关键词混合检索 + BGE-Reranker 精排） | 12 篇同领域分层集 5 路消融：文献命中 **90.9%→100%** · MRR **0.500→0.818** · NDCG **0.476→0.640** |

## 整体 5 层架构图

```mermaid
flowchart TB
    subgraph L1["L1 交互与接入层"]
        UI["56px 左轨 React 19 /studio 工作台<br/>ThinkingTimeline · 工具透明 I/O · 统一管理页"]
        NGX["Nginx 反代<br/>/studio 唯一入口 · /agentlens/ 只读观测挂载"]
        UI <--> NGX
    end

    subgraph L2["L2 并发流与场景装配层"]
        BRK["stream_broker 后台独立任务<br/>单用户多会话并发 · 断线补帧续流"]
        SC["ScenarioRegistry (app/scenarios/)<br/>manifest.yaml + agent.md + 通用/专属技能目录"]
        NGX <--> BRK
        BRK --> SC
    end

    subgraph L3["L3 执行微内核与 9-Hook 治理层"]
        LOOP["单轨 Runtime v2 微内核 (runtime/loop.py · 384 行)<br/>异步状态机 · 只读工具真并行 (Semaphore 4)"]
        HOOKS["9 大无状态 Hook 优先级管线<br/>TenantQuota(5) · SecurityPolicy(10) · ContextCompaction(15)<br/>TurnBudget(20) · Approval(30) · PromptInjectionGuard(45)<br/>ContextOffload(50) · CitationGuard(60) · AgentLens(90)"]
        SC --> LOOP
        LOOP <--> HOOKS
    end

    subgraph L4["L4 工具、检索与隔离执行层"]
        RAG["Hybrid RAG · 多模态解析 · 网页/学术检索 · MCP/自定义工具"]
        SB["断网只读 Docker 代码沙箱<br/>无外网 · 1GB 内存上限 · 人工审批确认"]
        LOOP --> RAG
        LOOP --> SB
    end

    subgraph L5["L5 持久化与全链路可观测层"]
        PG[("PostgreSQL 16 + pgvector<br/>agent_runs / messages / checkpoints + 知识库")]
        RD[("Redis<br/>每日配额限流 · 停止信号 · 流缓存")]
        AL["AgentLens 观测台 (8800)<br/>scenario_version · tool/hook Span · TTL & 告警"]
        LOOP <--> PG
        HOOKS <--> RD
        HOOKS --> AL
    end
```

## 实测评测汇总

> 全部数据取自 [docs/EVAL_RUNTIME_V2.md](docs/EVAL_RUNTIME_V2.md) 与 [docs/RUNTIME_V2_SUMMARY.md](docs/RUNTIME_V2_SUMMARY.md) 真机运行输出，0 估算值。

- **Runtime v2 六大治理专项（0 API 成本，确定性复现）**：`docker exec lab-app python scripts/eval_runtime_v2_governance.py` → **6/6 PASS（总耗时 107.51 ms）**
  - G1 场景白名单拦截（`SecurityPolicyHook`）：越权拦截率 **100%**（32.64 ms）
  - G2 死循环熔断（`TurnBudgetHook`）：第 3 次同参调用 **100% 熔断**（0.52 ms）
  - G3 高危审批挂起 + Postgres 断点恢复（`ApprovalHook` + `PostgresCheckpointStore`）：挂起 **34.42 ms** / 恢复续跑 **30.56 ms**，恢复成功率 **100%**
  - G4 长上下文两级压缩 + KV-Cache 保护（`ContextCompactionHook`）：未超线 100% 原样透传；超线估算 Token **9,580 → 2,687（节省 72.0%）**，原始真值 0 篡改（1.27 ms）
  - G5 超大输出卸载（`ContextOffloadHook`）：30,000 字符自动落盘并压缩至 3,135 字符，压缩率 **89.5%**（0.61 ms）
  - G6 合规引用护栏打回重试（`CitationGuardHook`）：缺 `[doc#p#c]` 锚点自动 `retry=1` 补全后放行（7.46 ms）
- **10 题真机五桶抽样回归**（`A 废标项` / `B 报价沙箱` / `C 合同红线` / `D 拒答护栏` / `E 学术回归`）：**10/10 PASS（5 桶全 100%）**，10/10 轨迹精确写入 AgentLens `scenario_id` 与 16 位 `manifest_hash`。
- **工程基线**：`ruff check app tests` 0 报错；全量 `pytest` **1462 passed, 1 skipped**；前端 React `/studio` `tsc -b && vite build` 0 报错。

## 界面预览

| 新版工作台 `/studio`（56px 左轨 · 工具透明流） | 知识库与多模态解析 |
|---|---|
| ![新版工作台 /studio](docs/screenshots/studio-workbench.png) | ![知识库与多模态解析](docs/screenshots/documents.png) |

| 评测中心（全宽卡片网格与 KPI 概览） | RAG 消融详情（MRR 0.818） |
|---|---|
| ![评测中心](docs/screenshots/eval-center.png) | ![RAG 消融详情](docs/screenshots/eval-rag-ablation.png) |

<details>
<summary>展开更多界面截图（外部学术检索 / 仪表盘）</summary>

| 外部学术检索 | 仪表盘 |
|---|---|
| ![外部学术检索](docs/screenshots/search.png) | ![仪表盘](docs/screenshots/dashboard.png) |

</details>

## 核心能力

**四大声明式场景包（`app/scenarios/`）**

- **通用助手（`general_agent`）**：日常问答、文档检索、基础通用产出技能（PPTX / DOCX / Excel 图表 / 调研简报）与联网研究，引用非强拦截。
- **科研工作（`research`）**：多轮检索、精读全文、科研写作/审稿/文献综述技能域、引用强校验与代码沙箱验证。
- **企业核查（`enterprise`）**：标书废标项提取、合同红线审查、CSV/XLSX 原始表格隔离沙箱验算、证据不足拒答与 `[doc#p#c]` 强制溯源，高危工具执行前弹出审批卡片。
- **架构教学（`learning_tutor`）**：仅开放只读检索与文档阅读工具，禁用代码执行等高危工具，按费曼启发式分步讲解系统原理。

**扩展与知识管理**

- **技能双域按需加载**：`app/agent_skills/` 内置基础通用技能（`ppt-craft` / `docx-craft` / `data-chart-craft` / `structured-brief`）与科研/企业专属技能，系统提示词按场景动态注入目录，模型调用 `load_skill` 按需加载全文。
- **系统设置独立工作区（`/settings`）**：拆分为模型档案（多供应商免重启热切换与行内连通性测试）、自定义 HTTP 工具、MCP 服务、注册准入与账号管理（开放 / 邀请码 / 关闭三种注册策略与用户启停）独立子页。
- **检索与个人知识库隔离**：PDF/DOCX/TXT/CSV/XLSX 多模态解析分块、按领域分库、pgvector + 关键词混合检索与 BGE-Reranker 精排、多源学术检索（含 X-MOL 账号态兜底与中科院/JCR 分区标注）、知识卡片与按用户完全隔离的文献/会话/笔记。

## 技术栈

- **后端**：FastAPI、SQLAlchemy 2.0 async、asyncpg、Pydantic、Alembic
- **数据**：PostgreSQL 16 + pgvector、Redis
- **异步任务**：Celery + Celery Beat
- **前端**：React 19 + Vite + TypeScript + Tailwind + Zustand（`/studio` 唯一对话工作台）；Jinja2 + HTMX + Bootstrap 5（知识库、评测、设置与登录页，共享 56px 深黑左轨与单色极简体系）
- **基础设施**：Docker Compose、Nginx、SearXNG、断网只读代码沙箱容器、AgentLens 可选联动容器

## 快速启动与生产部署

### 1. 本地全栈启动

```bash
# 1. 准备配置
cp .env.example .env
# 必填：DB_PASSWORD、JWT_SECRET、SECRET_KEY、LLM_API_KEY、LLM_BASE_URL、LLM_MODEL
# 可选：SANDBOX_TOKEN、EMBEDDING_*、RAG_RERANK_*

# 2. 启动核心全栈
docker compose up -d

# 3. 首次数据库迁移
docker compose exec app alembic upgrade head

# 4. 访问 http://localhost（自动进入 /studio）
```

### 2. 联动 AgentLens 可观测与生产限额配置

在 `.env` 中补充关键生产安全与可观测配置项：

```env
# 生产基础安全
APP_ENV=production
COOKIE_SECURE=true
REGISTRATION_MODE=invite             # open / invite / closed（可在管理员设置页热切换）

# 每用户每日双硬顶限流（TenantQuotaHook，0 表示不限制）
USER_DAILY_MAX_REQUESTS=100
USER_DAILY_MAX_TOKENS=1000000

# 联动 AgentLens 观测台（Nginx 通过 /agentlens/ 只读挂载，写删与深度排障需 X-API-Key）
AGENTLENS_ENABLED=1
AGENTLENS_ENDPOINT=http://agentlens:8800
AGENTLENS_PUBLIC_URL=/agentlens
AGENTLENS_API_KEY=<强随机密钥>
```

叠加 `docker-compose.agentlens.yml` 一体化启动（研枢与 AgentLens 同宿主机、共用 Nginx 反代）：

```bash
docker compose -f docker-compose.yml -f docker-compose.agentlens.yml up -d --build
docker compose exec app alembic upgrade head
```

- 健康检查：`/health/live`（进程存活）、`/health/ready`（PostgreSQL + Redis 就绪）、`/health/ai`（LLM / Embedding / Rerank 状态快照，不含密钥）。
- 代码沙箱只连接内部隔离网络，无外网访问；语义检索支持外部 OpenAI 兼容 API 或本地 Ollama（`bge-m3`）。

## 快速体验（测试号）

登录页点击「**一键体验（测试号）**」（需配置 `TEST_LOGIN_ENABLED=true` 与 `TEST_LOGIN_EMAIL`），或使用演示账号登录：

- 账号：`test@313070.xyz`
- 密码：`yanshu-test`

测试号预置目标检测领域文献与政府采购标书/合同样本，采用按篇只读共享机制避免跨领域污染，并受每用户每日额度约束。

## 测试与门禁

```bash
docker exec lab-app python -m ruff check app tests                        # 静态检查（0 报错）
docker exec lab-app python -m pytest                                      # 全量单测（1462 passed, 1 skipped）
docker exec lab-app python scripts/eval_runtime_v2_governance.py          # 6 项治理专项确定性评测（6/6 PASS）
cd frontend && npm run build                                              # React /studio 生产构建
```

## 目录结构

```
app/
├── routers/          # HTTP 路由（api_v2 / chat / documents / eval / settings / auth ...）
├── scenarios/        # 声明式场景包唯一真相源（general_agent / research / enterprise / learning_tutor）
├── services/
│   └── runtime/      # 单轨 Runtime v2 微内核（loop / hooks / builtin_hooks / scenario_loader / postgres_store / adapter / tool_utils）
├── models/           # SQLAlchemy 模型（含 agent_runs / agent_run_messages / agent_checkpoints）
├── templates/        # Jinja2 管理页（56px 深黑左轨 + 单色极简视觉体系）
├── static/studio/    # React 19 /studio 前端构建产物
├── agent_skills/     # 双域技能库（通用产出技能 + 科研/企业专属技能）
└── workflows/        # YAML 工作流定义
frontend/             # React 19 + Vite + TS 工作台源码
alembic/              # 数据库迁移
scripts/              # 备份/恢复/治理评测脚本（eval_runtime_v2_governance.py ...）
sandbox/              # 物理断网只读代码执行沙箱服务
nginx/                # 生产反向代理配置（含 /agentlens/ 动态上游转发）
docs/                 # 架构演进摘要、治理评测报告与运维手册
tests/                # pytest 全量自动化测试（1462 passed）
docker-compose.yml
docker-compose.agentlens.yml  # 叠加启用 AgentLens 观测台容器与一体化反代
```

## 文档

- [Runtime v2 架构演进摘要与实测开销](docs/RUNTIME_V2_SUMMARY.md)（标签：`v1.0-resume-baseline` / `v2.0-runtime-scenarios` / `v2.1-context-compaction` / `pre-slim-v2`）
- [Runtime v2 治理专项评测与真机回归报告](docs/EVAL_RUNTIME_V2.md)
- [系统架构与数据库设计](docs/ARCHITECTURE.md)
- [开发规范与流程](docs/DEVELOPMENT.md)
- [运维手册（备份/恢复/自愈演练）](docs/OPS-运维手册.md)
- [项目修改日志](PROJECT_LOG.md)

## 许可证

MIT
