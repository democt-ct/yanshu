# PLAN · 架构级功能：多智能体编排 / DAG 工作流 / 知识图谱 / 轨迹评测

> **给执行窗口（新会话）的交接文档。** 这份文档是自包含的：读完即可开工，不需要回溯之前的长对话。
> 执行要求：**按批次推进，每批独立可验收、独立提交（本地 commit，不 push）**；每批完成后更新 `PROJECT_LOG.md` 并汇报。
> 分支状态（2026-11-13）：main 领先 origin/main **13 个提交未推送**；工作区干净；全量测试 **951 passed / 1 skipped**。

---

## 0. 这份文档要解决的定位问题

项目已经从"实验室管理系统"转成一个**个人科研 agent**。当前能力（RAG 问答、工作模式 15 工具、沙箱产物、精读卡 workflow、技能库）是**底座**，但通用 agent 也能做，叙事上不构成差异。

本计划的目标：把差异化堆在**架构层**——多智能体编排、声明式工作流、领域知识图谱、轨迹级评测。四件都是真能跑的工程，同时每一项都能在简历/面试里讲十分钟。

**明确不做**：通用聊天、团队协作/角色/共享池（已移除）、多方向枚举（已移除）、移动端。
**产品形态**：个人 Web 服务先行；本地/桌面与本地模型是后续路线（本计划不涉及）。

---

## 1. 当前基线（执行前必须知道的）

| 项 | 状态 |
|---|---|
| 技术栈 | FastAPI + SQLAlchemy 2.0 async + asyncpg + Alembic；PostgreSQL16+pgvector；Redis；Celery；Jinja2+HTMX+Alpine+Bootstrap5；Docker Compose 全栈 |
| Agent | **自研循环** `app/services/agent_loop.py`：多轮工具调用、墙钟 300s / token 40 万 / 100 轮三重止损、循环检测、工具结果剪枝、run_code/run_shell 确认、ask_user、上下文（记忆卡+近期轮次） |
| 工具 | 15 个：`search_knowledge / search_web_papers / fetch_web_page / list_documents / read_document / read_artifact / save_note / save_to_library / export_citation / run_code / run_shell / analyze_image / ask_user / load_skill / read_skill_file` |
| 模式 | 快速问答（RAG 流水线）/ 工作模式（agent）；工作流注册表 `app/services/workflow_registry.py`（首条：精读卡，斜杠 `/精读` + 自然语言双触发，服务端定位文献+注入片段） |
| 技能 | `app/agent_skills/` 下 12 个 nature-* 技能；`load_skill` / `read_skill_file` 工具 + 斜杠预载 |
| 沙箱 | `sandbox/` 独立容器：断网、只读、512MB、pids 64、Python 30s/shell 25s、产物回收（docx/xlsx/pptx/图/csv…） |
| 观观测 | `qa_runs` / `pipeline_runs` / `pipeline_steps`；聊天页轨迹（默认折叠）、观测页 |
| 画像/方向 | **方向概念已删**：无方向字段读写（列暂留，待清理）；无角色（统一 user + 隐藏 admin）；纯个人知识库（共享池停用）；每日问答额度 `USER_DAILY_CHAT_LIMIT` |
| 测试/工具链 | pytest 全量 951；ruff 全过；GUI 黑盒脚本模式见 `gui-test/`（容器内 Playwright） |

**关键代码入口**

```
app/services/agent_loop.py        # 自研 agent 循环（预算/循环检测/工具执行）
app/services/agent_tools.py       # ToolRegistry / ToolSpec / 15 个工具handler
app/services/workflow_registry.py # workflow 定义（当前一条：精读卡）
app/services/workflow_context.py  # workflow 服务端备料（定位文献/取片段）
app/services/chat_memory_service.py # 记忆卡（增量压缩）
app/services/tool_gate_service.py # run_code/run_shell 确认决定记忆
app/services/rate_limit_service.py# 限流 + 每日额度
app/routers/chat.py               # SSE 编排（_qa_event_stream / _agent_event_stream）
app/models/                       # SQLAlchemy 模型
alembic/versions/                 # 迁移（head: f0a1b2c3d4e5）
tests/                            # pytest（容器内 ro 挂载，改完直接可见）
gui-test/                         # Playwright 黑盒脚本（copy 进 app 容器执行）
```

---

## 2. 四条功能线（详细设计）

### F1 声明式 DAG 工作流引擎（地基，先做）

**目标**：把"科研任务"声明成有向无环图：节点=工具/agent/人工确认/LLM 生成，支持依赖、重试、超时、断点续跑、进度流式回传。多智能体编排（F2）和评测（F4）都跑在这上面。

**数据模型（新表，迁移）**

```
workflow_runs: id, user_id, workflow_key, status(pending/running/succeeded/failed/canceled),
               input jsonb, context jsonb, error text, started_at, finished_at
workflow_steps: id, run_id, node_id, status(pending/running/ok/failed/skipped),
                attempts int, output jsonb, error text, started_at, finished_at
```
> 不复用 `pipeline_*`：那是"观测"语义（只读一次运行的耗时），workflow 是"执行状态"（可恢复、可重试）。

**定义格式（`app/workflows/*.yaml`，启动时加载校验）**

```yaml
key: literature_compare
name: 文献对比
trigger: [对比这几篇, 文献对比]
nodes:
  - id: plan
    type: llm            # llm | tool | agent | confirm
    prompt: "把任务拆成对比维度…"
  - id: locate
    type: tool
    tool: list_documents
    params: {limit: 20}
    depends_on: [plan]
  - id: read_each
    type: agent          # 子 agent，带工具白名单
    prompt: "逐篇精读并抽取证据…"
    tools: [read_document, search_knowledge]
    depends_on: [locate]
    retry: {max: 1}
    timeout_s: 120
  - id: approve
    type: confirm        # 人工确认节点（复用 tool_gate/confirm_signal）
    depends_on: [read_each]
  - id: write
    type: llm
    prompt: "汇总成对比表，每格标注来源…"
    depends_on: [approve]
```

**模块与文件**

```
app/services/workflow_engine.py     # DAG 校验（拓扑/环检测）、执行器、断点续跑
app/services/workflow_store.py      # run/step 状态读写（自管短会话）
app/workflows/*.yaml                # 定义（含首条 demo：literature_compare）
app/routers/workflows.py            # API + SSE
app/templates/workflows/*.html      # 运行详情页（步骤图/状态/耗时）
```

**API**

```
POST /workflows/{key}/run            # 入参 input(json) → {run_id}
GET  /workflows/runs/{run_id}        # 状态 + 步骤列表
GET  /workflows/runs/{run_id}/stream # SSE：node_started/node_output/node_failed/run_done
POST /workflows/runs/{run_id}/resume # 从最后成功节点续跑
POST /workflows/runs/{run_id}/cancel
```

**执行器要点**

- 单进程内执行（asyncio），节点并发仅限无依赖且标记 `parallel: true` 的节点（首版可串行，接口留好）。
- 每个节点执行前写 `running` + attempts，成功写 output 到 step；失败按 `retry` 重试，仍失败则 run=failed 并保留已完成节点。
- **断点续跑**：resume 时读取 step 状态，跳过已 ok 的节点，从第一个失败/pending 节点继续；LLM/工具节点必须"重放安全"（幂等或可去重）。
- 预算：run 级 `budget_s`/`token_budget`，传给子 agent；超预算标 `failed(budget)`。
- 确认节点：复用 `get_confirm_signal_service().wait(run_id:node_id)` + 聊天/工作流 UI 按钮。
- 与聊天集成（可选第二批）：workflow 命中时由 `_agent_event_stream` 转交执行器（先独立入口，稳定后再接）。

**验收标准（必须全过）**

1. `literature_compare` 能跑通：2 篇文档 → 对比表输出写入 run 的 context。
2. 人为让一个节点抛错，重试 1 次后仍失败 → run=failed，已完成节点状态保留。
3. 跑到一半 kill 进程（或 cancel），resume 后不重复执行已 ok 节点，最终成功。
4. Git Bash 里用容器内 curl/Playwright 验证 SSE 有 node 事件；GUI 页面能看到 5 个节点状态流转。
5. pytest：引擎单测（环检测/拓扑/重试/续跑 mock）+ 1 条真实 demo 集成测试（mock LLM）。

**演示路径（面试）**：打开工作流页 → 触发"文献对比" → 5 个节点依次变绿 → 中途 cancel → resume → 完成并展示对比表。旁白："声明式 DAG + 断点续跑，节点级重试与确认。"

**简历话术**：自研声明式 DAG 工作流引擎：YAML 定义科研流水线，支持依赖调度、节点重试、断点续跑、人工确认节点，SSE 实时回传执行状态。

**面试追问预案**
- 与 Airflow 的区别？→ 进程内轻量、面向 agent 工具调用、内建人工确认与预算仲裁，不引入外部调度器。
- 断点续跑的正确性？→ 节点输出落库、幂等键、resume 只跳过 ok 节点；LLM 节点幂等靠固定 prompt/温度。
- 失败处理？→ 节点级 retry + 全图 failed 保留现场 + 手动 resume。

---

### F2 多智能体科研流水线（在 F1 上跑）

**目标**：把"综述/对比/组会材料"拆成角色协作：**Planner → Retriever → Reader → Writer → Critic**，共享黑板，全局预算仲裁。

**角色与职责**

| 角色 | 工具白名单 | 输入 | 输出（黑板） |
|---|---|---|---|
| Planner | 无 | 用户任务 | `plan`：步骤/维度/需要的文献数 |
| Retriever | search_knowledge / search_web_papers / list_documents | plan | `evidence_list`：候选文献+命中理由 |
| Reader | read_document / search_knowledge | evidence_list | `evidence`：逐篇结构化证据（问题/方法/数据/结论/局限+来源块） |
| Writer | save_note（可选 export_citation） | plan+evidence | `draft`：综述/对比表 Markdown + 引用 |
| Critic | 无（或 search_knowledge 核对） | draft+evidence | `critique`：无依据断言/来源缺失/结构问题清单 |

- 循环：Critic 发现问题 → Writer 修订一次（最多 1 轮，防死循环），修订后保留 critique 记录。

**数据模型（黑板）**

```
blackboard_entries: id, run_id, kind(plan/evidence_list/evidence/draft/critique),
                    agent(planner/retriever/reader/writer/critic), content jsonb,
                    created_at, round int
```

**实现方式**：每个角色=一次 `run_agent_loop` 调用（独立 system prompt + 工具白名单 + 独立上下文），输出写黑板；编排走 F1 的 DAG（5 个 agent 节点 + 1 个修订节点）。预算：run 级总预算按角色分配（如 plan 10% / retrieve 20% / read 40% / write 20% / critic 10%），共享 `usage` 累计，超限即收工具。

**验收标准**

1. 任务"对比 3 篇缺陷检测论文的方法与指标"跑通 5 角色；黑板记录完整（plan/evidence/draft/critique）。
2. Critic 至少能指出 1 个真实问题（缺来源/夸大），且 Writer 修订后 draft 变化（用 diff 展示）。
3. 预算仲裁生效：人为把 read 角色预算调到极小 → 该角色被收工具并降级输出，run 仍能完成（标 degraded）。
4. GUI 展示角色时间线（谁在跑、每角色耗时/token、黑板快照）。
5. 单测：角色 prompt 装配、黑板读写、修订循环上限、预算分配。

**演示路径**：输入 3 篇文献 → 界面依次显示 5 个角色卡片（含耗时/token）→ Critic 弹出"2 处断言缺来源" → Writer 修订 → 成品对比表。

**简历话术**：设计多智能体科研编排：Planner/Retriever/Reader/Writer/Critic 五角色协作，黑板共享证据，按角色预算仲裁，Critic 自检并触发修订。

**面试追问预案**
- 为什么多智能体？→ 上下文隔离（每篇独立精读不受彼此干扰）、职责可测、可替换单角色。
- 角色间冲突/死循环？→ 修订上限 1 轮 + 预算仲裁 + 黑板只追加。
- 成本？→ 角色预算分配 + 共享 token 计数，跑一次综述的成本可预估。

---

### F3 领域知识图谱 + 研究画像

**目标**：从用户文献自动抽取 方法/数据集/指标/任务/结论，构成个人知识图谱；由图谱聚合出"研究画像"，替代方向配置，驱动推荐与检索。

**数据模型**

```
kg_nodes: id, user_id, type(method/dataset/metric/task/conclusion), name, normalized,
          aliases jsonb, doc_count int, created_at
kg_edges: id, user_id, src_id, dst_id, relation(uses/evaluated_on/improves/compared_with/supports),
          evidence_doc_id, evidence_chunk_id, confidence float, created_at
user_profiles: user_id PK, topics jsonb, methods jsonb, datasets jsonb, metrics jsonb,
               summary text, doc_count int, updated_at
```

**抽取管线**

- 触发：文档解析完成（`document_tasks`）后入队；批量重建入口 `python -m app.management.rebuild_kg --user <email>`。
- 输入：标题+摘要+前 N 块正文（≤6k 字）；LLM 输出 JSON：`{methods, datasets, metrics, tasks, conclusions, relations[]}`；失败重试 1 次，跳过并记录。
- 归一化：小写/去版本号/别名合并（如 YOLOv8 / yolov8）；边去重按 (src,dst,relation,doc)。
- 画像更新：节点按 doc_count 排序取 TopN + LLM 生成 100 字摘要；写 `user_profiles`。

**使用点**

1. 检索加权：查询扩展（追加画像 Top methods/datasets 同义词）；`search_knowledge` 结果按图谱命中加分（软加权，不过滤）。
2. 推荐：候选论文标题/摘要命中画像节点则加分。
3. Agent 提示：工作模式 system prompt 注入"用户研究画像：…"（≤200 字）。
4. UI：个人资料页"研究画像"卡片（自动更新+重建按钮）；`/knowledge-graph` 页展示节点/边列表与计数（首版不做复杂可视化）。

**验收标准**

1. 导入 3 篇论文 → `kg_nodes/kg_edges` 有数据，抽样 10 条人工核对准确率（记录在 PROJECT_LOG）。
2. 画像卡片显示 topics/methods/datasets 与 doc_count；点"重建"更新。
3. 检索同一问题，开/关画像加权结果有差异（记录对比）；不出现"加权把正确结果挤掉"的回归（用 3 条黄金查询验证）。
4. 页面渲染正常、无 JS 报错；pytest：抽取解析容错/归一化/边去重/画像聚合。

**演示路径**：上传 3 篇 → 打开画像卡片（"小目标检测 / 缺陷检测 / FasterNet / VisDrone…"）→ 提问"轻量化方法有哪些" → 结果优先出现画像相关文献 → 图谱页看"方法-数据集"关系。

**简历话术**：从文献自动构建领域知识图谱（方法/数据集/指标/结论四元组），聚合生成用户研究画像，驱动检索加权与推荐。

**面试追问预案**
- 抽取质量？→ 结构化 JSON + 规则校验 + 人工抽样；置信度阈值过滤。
- 与 RAG 区别？→ RAG 是"块级检索"，图谱是"实体关系层"，用于跨文档聚合与画像，不替代 RAG。
- 扩展性？→ 节点/边与文档解耦，可增量更新、可跨用户隔离。

---

### F4 Agent 轨迹评测体系

**目标**：让"改动 agent 后有没有变好"可度量：黄金任务集 + 轨迹断言（工具选择/顺序/禁止项）+ 结果质量（规则+LLM judge），支持 mock 与 live 两种模式。

**数据与文件**

```
eval/agent_tasks.jsonl      # 黄金任务：{"id","task","must_call":[],"must_not_call":[],
                            #   "expect_keywords":[],"max_steps":N,"rubric":"..."}
app/services/agent_eval.py  # runner：执行任务、收集轨迹、断言、打分
scripts/run_agent_eval.py   # CLI：--mode mock|live --tasks ... --out report.json
app/routers/eval.py         # 页面：/eval/agent 展示最近报告与通过率
```

**评分维度**

- 工具指标：must_call 覆盖率、must_not_call 违规数（如"先问用户"任务里不得直接跑代码）。
- 轨迹指标：步数、每步耗时、token、是否触发停止原因（budget/loop）。
- 结果指标：expect_keywords 命中率；live 模式加 LLM judge（0-5 分，附理由）。
- 汇总：任务成功率（所有断言通过）、平均步数、平均 token、P95 耗时。

**两种模式**

- `mock`：`chat_complete` 由 fixture 回放（按任务预置响应），CI 可跑、零成本——用于回归门禁。
- `live`：真实 LLM + 工具（sandbox/DB 真实调用），环境变量 `RUN_LIVE_EVAL=1` 才执行，报告落库。

**验收标准**

1. 20 条黄金任务（覆盖：检索类、精读类、产物类、确认类、问答类、拒绝类）在 mock 模式全跑通，报告含每任务断言明细。
2. 人为改坏一个工具描述 → mock 回归中至少 1 条任务失败（证明门禁有效）。
3. live 模式跑 5 条（成本可控），报告含 judge 分数与理由。
4. `/eval/agent` 页面展示最近报告（通过率/指标表）；pytest：断言引擎/评分汇总/失败归因。

**演示路径**：跑 `--mode mock` → 打开页面看 20 条任务通过率与明细 → 改一个 prompt → 重跑显示回归失败 → 回滚后恢复。

**简历话术**：建立 agent 轨迹级评测体系：黄金任务集 + 工具调用断言 + 结果评分，mock/live 双模式，作为 agent 改动的回归门禁。

**面试追问预案**
- 怎么定义成功？→ 三层：工具断言、轨迹约束、结果评分；规则优先，LLM judge 只做补充。
- 评测稳定性？→ mock 回放固定轨迹，live 跑多次取均值；断言宽松度按任务类型区分。
- 成本？→ mock 零成本进 CI；live 仅按需跑并设上限。

---

## 3. 执行顺序与批次

| 批次 | 内容 | 验收 | 预计 |
|---|---|---|---|
| **B1** | F1 DAG 引擎（表/迁移/引擎/API/UI/demo workflow） | F1 五条验收全过 | 5-7 天 |
| **B2** | F2 多智能体（角色/黑板/预算/修订循环/UI 时间线） | F2 五条验收全过 | 5-7 天 |
| **B3** | F3 图谱+画像（抽取管线/画像/检索加权/UI） | F3 四条验收全过 | 5-7 天 |
| **B4** | F4 评测（黄金集/runner/页面/回归演示） | F4 四条验收全过 | 3-5 天 |

每批独立 commit（本地，不 push），PROJECT_LOG 记一条（用户可见变化/验证命令/结果/遗留）。

---

## 4. 工程约定（必须遵守）

1. **每批完成**：`ruff check app tests` + 全量 `pytest` 绿 → 更新 `PROJECT_LOG.md` → 本地 `git commit`（**不 push**，用户明确说了再推）。
2. **改 Python 必须 `docker compose restart app`**（uvicorn 热载在 Windows 挂载下不可靠）；改模板即时生效；改 CSS/JS 必须升 `?v=` 并让用户强刷。
3. **迁移必须可空库升级到 head**；新表与索引用 Alembic；不要用 create_all。
4. **测试目录是 ro 挂载**：直接在宿主机改 `tests/`，容器内 pytest 立即生效；容器内 `ruff --fix` 写不回，lint 修复必须改宿主机文件。
5. **GUI 实测**：照 `gui-test/` 现有脚本模式——`docker compose cp gui-test/gui_test_common.py app:/tmp/` 后 `docker compose exec -T app sh -c 'export PYTHONPATH=/app; python /tmp/xxx.py'`；登录态/验证码用 `gui_test_common.get_captcha()`。
6. **补丁脚本不要用 heredoc 写带反斜杠的内容**（多次踩坑：`\n` 变真实换行导致 SyntaxError）——用 Write 工具落地 `gui-test/_patch_x.py` 再 `python` 执行。
7. **外部调用一律 mock**（LLM/搜索/沙箱），测试不依赖真实网络或密钥；sandbox 相关测试有独立 fixture。
8. **安全边界**：run_code/run_shell 必须走确认；工具参数禁带身份字段；新工具默认只读，写工具必须确认。

---

## 5. 风险与回退

| 风险 | 应对 |
|---|---|
| DAG 引擎与现有 SSE/观测重复 | 新表新入口，不改 `qa_runs`；聊天接入放 B2 尾期，先独立页面 |
| 多智能体成本失控 | run 级预算 + 角色预算分配 + 超限降级（保留已完成黑板） |
| 图谱抽取质量差 | 先做关键词/规则抽取兜底，LLM 抽取失败跳过并记录；抽样验收量化 |
| 评测污染生产数据 | mock 为主；live 用独立测试账号与沙箱数据，报告单独落库 |
| 改动过大 | 每批独立提交、独立回退；不推服务器直到用户验收 |

---

## 6. 新窗口开工清单

1. `git status --short` 确认工作区干净；`git log --oneline -5` 看最近提交。
2. `docker compose ps` 确认服务都在；`docker compose exec -T app python -m pytest -q` 确认 **951 passed / 1 skipped** 基线。
3. 读本文件 + `PROJECT_LOG.md` 最后两条 + `AGENTS.md`。
4. 从 **B1（F1 DAG 引擎）** 开始，按第 2 节的"数据模型/模块/API/验收"逐项实现。
5. 每完成一批：验证 → 记录 → 本地提交 → 向用户汇报（用户会决定何时推送与部署）。

> 用户偏好：说人话、先讲结论、每步小批量、改完给可验证的结果；不要一次铺开多个批次。
