# 研枢（Yanshu）Runtime v2 架构演进摘要

> 本文档总结 `v1.0-resume-baseline` → `v2.0-runtime-scenarios` 阶段的核心工程演进、实测开销、声明式场景包规范及版本回溯方式。

## 1. v1 → v2 架构演进对比

| 维度 | v1（`v1.0-resume-baseline`） | v2（`v2.0-runtime-scenarios`） | 核心工程收益 |
| :--- | :--- | :--- | :--- |
| **核心循环** | `app/services/agent_loop.py`（1,584 行 / 有效 1,335 行），业务规则、预算、审批、观测硬编码耦合在同一循环内 | `app/services/runtime/loop.py`（231 行 / 有效 206 行），零业务依赖的极简异步状态机微内核，零领域词耦合 | 内核体积缩减 84.6%，可独立单测与跨场景复用 |
| **规则扩展（Hook 链）** | 散落在循环内外的 `if/else` 与回调参数 | `RuntimeHook` 优先级管线（7 个无状态内置 Hook：`SecurityPolicyHook(10)` / `ContextCompactionHook(15)` / `TurnBudgetHook(20)` / `ApprovalHook(30)` / `ContextOffloadHook(40)` / `CitationGuardHook(50)` / `AgentLensHook(90)`），状态统一存 `RunState.hook_state`；其中 `ContextCompactionHook` 采用真值/视图分离，支持 KV-Cache 前缀保护与两级长上下文主动压缩 | 规则可热插拔、支持短路拦截、长会话上下文不溢出且持久化真值 100% 可审计 |
| **状态与断点恢复** | 内存局部变量承载执行态，进程重启或审批挂起后上下文丢失 | Postgres 三表持久化（`agent_runs` / `agent_run_messages` / `agent_checkpoints`，含 `scenario_id` 与 `manifest_hash`）+ `resume_run()` / `POST /agent/runs/{run_id}/approve` | 支持审批挂起、进程重启后精准续跑，已完成工具不重跑 |
| **场景扩展** | 硬编码 Python 字典（`mode_presets.py`），新增场景需改多处代码且无启动校验 | 目录即场景包（`app/scenarios/<id>/manifest.yaml` + `agent.md` + 可选 `skills/`），Pydantic 启动期 Fail-Fast 强校验 + SHA-256 指纹 | 新增场景无需改动任何 Python 代码，越界预算/非法 Hook 启动即拦截 |
| **多会话并发与工作台** | SSE 与单次 HTTP 连接强绑定，切页即断流；旧版 Jinja2 `/chat` 页面承载 | `stream_broker.py` 后台独立任务 + Redis/内存补帧续流（单用户多会话并发）+ 独立 React 19 `/studio` 工作台与 `/api/v2` 薄 JSON 路由（旧版 `/chat` 零回归） | 切会话/切页面不断流、自动续接、原始工具入参/出参透明可查 |

## 2. 实测工程数据

以下数据均在 `lab-app` Docker 容器（Python 3.12 + 本地 `lab-postgres`）中通过 Mock LLM/Tool 隔离网络延迟实测得出：

| 指标 | 测试口径 | 实测结果 |
| :--- | :--- | :--- |
| **微内核 + 6 个内置 Hook 单轮调度开销** | `run_agent`（1 次工具调用 + 1 次最终回答，`InMemoryCheckpointStore`，跳过 5 次预热取 20 次样本） | 中位数 **0.31 ms**（均值 0.31 ms，范围 0.29–0.36 ms） |
| **Postgres 三表单次写快照耗时** | `append_messages`（2 条）+ `save_checkpoint`（真实 `lab-postgres`，10 次有效样本） | 中位数 **8.92 ms**（均值 9.17 ms，范围 8.27–10.94 ms） |
| **Postgres 断点恢复并续跑耗时** | `resume_run()` 加载最新 Checkpoint 与历史消息 + 重放 6-Hook 链 + 落库完成（10 次有效样本） | 中位数 **17.93 ms**（均值 18.15 ms，范围 16.29–22.18 ms） |
| **`ScenarioRegistry` 冷启动扫描校验耗时** | 扫描 `app/scenarios/` 4 个目录、Pydantic 强校验、计算 `manifest_hash` 与局部 skills 索引（10 次样本） | 中位数 **34.64 ms**（均值 36.58 ms，范围 31.36–51.04 ms） |
| **核心代码规模对比** | `app/services/runtime/loop.py` vs 旧 `app/services/agent_loop.py` | **231 行（有效 206 行）** vs **1,584 行（有效 1,335 行）** |
| **自动化验证与静态检查** | `ruff check app tests` + 全量 `pytest`（含架构护栏、Postgres 持久化、流式、并发、场景加载与上下文压缩单测） | `ruff` 0 报错；全量 `pytest` **1507 passed, 1 skipped** |

## 3. 声明式场景包清单（`app/scenarios/`）

| 场景 ID | 显示名 | 兼容别名 | 技能域 / 专属技能 | 引用强校验 | 审批拦截工具 | 预算（轮次 / 秒 / Token） |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `general_agent` | 通用助手 | `chat`, `deep` | 无 | 否（`strict: false`） | `run_code`, `run_shell`, `ask_user` | 12 / 240s / 250k |
| `research` | 科研工作 | `agent` | `research` | 是（`strict: true`） | `run_code`, `run_shell`, `save_to_library`, `move_documents`, `ask_user` | 20 / 300s / 350k |
| `enterprise` | 企业核查 | `enterprise`, `audit`, `enterprise_audit`, `analysis` | `enterprise` | 是（`strict: true`） | `run_code`, `run_shell`, `ask_user` | 10 / 300s / 300k |
| `learning_tutor` | 架构教学 | `tutor` | 本地 `skills/feynman-architecture-walkthrough.md` | 否（关闭） | 关闭（仅开放只读检索与阅读工具） | 8 / 180s / 180k |

**零改代码新增场景规范**：
1. 在 `app/scenarios/` 下新建 `<scenario_id>/` 目录（目录名必须与 `manifest.yaml` 中的 `id` 一致）。
2. 放置 `manifest.yaml`（声明 `id` / `label` / `subtitle` / `tools` / `hooks` / `budget`）与非空 UTF-8 `agent.md`（常驻 System Prompt）；可选放置 `skills/*.md`（带 `name` / `description` frontmatter，自动按需渐进式索引）。
3. 平台强制底线不可绕过：任意场景均自动挂载 `SecurityPolicyHook`、`TurnBudgetHook`（硬顶：`max_rounds <= 100`、`budget_s <= 600`、`token_budget <= 500,000`）与 `AgentLensHook`；非法配置在服务启动期即 Fail-Fast 阻断。
4. 重启服务后，`GET /api/v2/scenarios` 与 `/studio` 输入区场景下拉菜单自动发现并生效。

## 4. 回溯与灰度说明

- **Git 标签定位**：
  - `v1.0-resume-baseline`：合入 Runtime v2 之前的原版 `main` 稳定基线（纯 v1 `agent_loop.py` + Jinja2 `/chat`）。
  - `v2.0-runtime-scenarios`：完成 Runtime v2 微内核、Postgres 三表断点恢复、声明式场景包、`stream_broker` 多会话并发与 React `/studio` 工作台的里程碑版本。
  - `v2.1-context-compaction`：补齐第 7 个无状态内置 Hook（`ContextCompactionHook`），通过真值与视图分离实现 KV-Cache 前缀保护与两级长上下文主动压缩。
- **版本回溯命令**：
  - 对比两版差异：`git diff --stat v1.0-resume-baseline..v2.0-runtime-scenarios`
  - 临时检出旧基线验证：`git checkout v1.0-resume-baseline`（查看完切回 `git checkout main`）
- **运行时灰度开关**：
  - 环境变量 `AGENT_RUNTIME_V2_ENABLED`（默认 `false`，本地 `.env` 可设为 `true`）控制 `/agent/run` 与聊天智能体流式入口走 Runtime v2 或回退旧 `agent_loop.py`；旧版 `/chat` 页面与新版 `/studio` 页面并行共存，可随时无缝切换。
