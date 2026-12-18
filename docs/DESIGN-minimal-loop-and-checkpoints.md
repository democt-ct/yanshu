# 施工蓝图：极简 Agent 微内核 + 无状态 Hook + 持久化快照运行时（Runtime v2）

> 本文档为新会话直接开工的工程施工规范。实施过程中严格遵循仓库根目录约束（验证命令 `python -m ruff check app tests` 与 `python -m pytest`，不触碰 `.reasonix/`，不修改已有无关改动）。

---

## 一、目标与架构原则（Why）

### 1. 现状痛点
- **主循环过度膨胀与耦合**：当前 `app/services/agent_loop.py`（1585 行，单函数 `_run_agent_loop_impl` 达 785 行）与 `app/services/chat_agent_stream.py`（1749 行）把 ReAct 循环、预算控制、人工确认、结果截断、AgentLens 打点、SSE 推流、草稿落库全部揉在一起，新增一个场景或治理策略就会继续叠屎山。
- **状态完全活在内存中，重启即死**：`TurnState`、对话中途 `messages`、`confirm_gate` 与 `ask_user` 挂起均存在于 `lab-app` 进程内存协程中。容器重启或发版即导致长任务中断报废，且无法做第 N 步分叉调试（Time-Travel & Fork）。
- **扩展成本高**：未来若把主工作台转向“通用深度文档与数据工作台”，而将“科研”“招投标/合同审查”收拢为可插拔场景包（Scenario Pack），现有强耦合循环难以实现“零业务耦合的薄基座”。

### 2. 核心设计原则
1. **微内核极简循环（~60–100 行，零业务专名）**：核心循环 `loop.py` 只认识“消息、工具调用、生命周期事件、快照存储”，禁止出现任何科研/标书/合同/学生等业务词汇。
2. **无状态生命周期 Hook 插件（按优先级排链）**：所有治理规则、审批挂起、大输出卸载、引用护栏、可观测打点全部拆成无状态 Hook；插件不在自身内存保留业务状态，全部读写统一总账本 `RunState.hook_state`。
3. **硬盘三表持久化快照（Append-Only，书签增量存储）**：只追加消息表 + 仅存“消息行号书签（`last_msg_seq`）”的快照表，避免每关重复拷贝历史对话导致数据库膨胀；支持零内存长挂起、容器重启断点续跑与任意步 Fork。
4. **绞杀者模式（Strangler Fig）分步演进**：旁路新建 `app/services/runtime/`，先保留全部既有行为回归测试作为安全网；验证新核完全扛住历史踩坑回归后，再体面下线旧循环及过时白盒单测。

---

## 二、目录结构规划（旁路新建，零侵入旧代码）

在 `app/services/runtime/` 下新建独立包：

```text
app/services/runtime/
├── __init__.py
├── types.py          # RunState、RuntimeEvent、HookDecision、ToolCallItem、ScenarioPack 等纯数据协议
├── hooks.py          # Hook 协议基类 + 5 个挂载点 + 优先级排序与短路执行器
├── loop.py           # 极简核心循环 run_agent(...)，严格控制在 ~60-100 行
├── store.py          # CheckpointStore 抽象 + InMemoryCheckpointStore + PostgresCheckpointStore
├── builtin_hooks.py  # 首批无状态内置 Hook（预算防重 / 审批暂停 / 卸载指针 / 引用护栏 / AgentLens）
└── scenario.py       # ScenarioPack 适配层（对接现有 ModePreset + SkillRegistry）
```

### 5 个标准生命周期挂载点与执行顺序

| 挂载点 | 触发时机 | 典型职责与短路规则 |
| :--- | :--- | :--- |
| `before_llm` | 每次调用大模型前 | 预算/墙钟硬检查（可短路终止）；保持 `System Prompt + Tools` 前缀稳态；按需注入尾部目标复述 |
| `after_llm` | 收到大模型完整响应后 | 累加 Token 与耗时统计；识别预算即将见底时的收手提示 |
| `before_tool` | 每个工具调用执行前 | **严格按优先级数字升序执行（遇 `reject` 或 `pause` 立即短路）**：<br>1. `10` **安全/权限/白名单校验**<br>2. `20` **预算/防重复/无进展熔断**（`TurnBudgetHook`）<br>3. `30` **人工审批 / `ask_user` 挂起**（`ApprovalHook`） |
| `after_tool` | 单个工具执行完后 | 错误归因（衔接沙箱自愈指纹）；超长输出落盘并替换成文件路径指针（`ContextOffloadHook`） |
| `before_finish` | 模型不再调工具、准备结束前 | 可选后置质量护栏（如企业模式 `CitationGuardHook`），未通过可打回追加纠正指令继续循环 |

> **关键约定**：`before_tool` 必须严格保证“安全(10) → 预算/防重(20) → 人工审批(30)”顺序，杜绝用户点完“允许”后又被防重规则拦截的错乱体验。

---

## 三、硬盘持久化三表设计（严禁污染旧业务表 `messages`）

### 为什么绝不能复用旧表 `app/models/message.py`？
现有 `messages` 表有约束 `CheckConstraint("role IN ('user', 'assistant')", name="ck_messages_role")`，且直接服务于前端历史会话渲染。Agent 运行中的中间 `system` 提示、工具调用请求（`assistant.tool_calls`）和原始 `tool` 返回不能混入该表。

因此新建模型文件 `app/models/agent_runtime.py`，并通过 Alembic 迁移（基于执行时 `alembic heads` 最新版本，当前最新修订为 `d7e8f9a0b1c2`）新增以下三张表：

### 表 1：`agent_runs`（一次提问 / 一次运行任务主表）
| 字段 | 类型与约束 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` PK | 运行实例 ID（`run_id`） |
| `user_id` | `UUID` FK → `users.id` (`CASCADE`), index | 多租户归属隔离 |
| `conversation_id` | `UUID` FK → `conversations.id` (`SET NULL`), nullable, index | 关联前端对话（API 无会话调用可为空） |
| `mode_key` | `String(40)` | 运行模式 / 场景包标识（如 `agent`、`enterprise`） |
| `status` | `String(20)` | `RUNNING` / `PAUSED` / `COMPLETED` / `FAILED` / `CANCELED` |
| `latest_seq` | `Integer` default `0` | 当前最新存档档位号（`step_seq`） |
| `parent_run_id` | `UUID` nullable | 若为 Fork 出来的平行时间线，指向源 `run_id` |
| `forked_from_seq` | `Integer` nullable | 从源运行的哪一个 `step_seq` 分叉而来 |
| `created_at` / `updated_at` | `DateTime(timezone=True)` | 继承 `BaseModel` 时间字段 |

### 表 2：`agent_run_messages`（Append-Only 增量消息表）
| 字段 | 类型与约束 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` / `BigInteger` PK | 主键 |
| `run_id` | `UUID` FK → `agent_runs.id` (`CASCADE`) | 所属运行 |
| `seq` | `Integer` | 运行内单调递增行号（`1, 2, 3, ...`）；唯一索引 `(run_id, seq)` |
| `role` | `String(20)` | `system` / `user` / `assistant` / `tool` |
| `payload` | `JSONB` | 完整结构化消息体（含 `content`、`tool_calls`、`tool_call_id` 等） |
| `created_at` | `DateTime(timezone=True)` | 写入时间 |

### 表 3：`agent_checkpoints`（Append-Only 游戏存档快照表）
| 字段 | 类型与约束 | 说明 |
| :--- | :--- | :--- |
| `id` | `UUID` PK | 快照 ID |
| `run_id` | `UUID` FK → `agent_runs.id` (`CASCADE`) | 所属运行 |
| `step_seq` | `Integer` | 档位号（`1, 2, 3, ...`）；唯一索引 `(run_id, step_seq)` |
| `status` | `String(20)` | 存档时运行状态（`RUNNING` / `PAUSED` / `COMPLETED` 等） |
| `round_index` | `Integer` | 当前所处推理轮次 |
| `last_msg_seq` | `Integer` | **关键书签数字**：本档位对应 `agent_run_messages` 的 `seq <= last_msg_seq`（绝不重复拷贝历史消息） |
| `pending_tool_calls` | `JSONB` default `list` | 本轮 LLM 下发但**尚未执行完**的工具调用列表 |
| `hook_state` | `JSONB` default `dict` | **按插件名分区**的无状态 Hook 数据，例如 `{"turn_budget": {...}, "approval": {...}}` |
| `usage_totals` | `JSONB` default `dict` | 累计 `prompt_tokens`、`completion_tokens`、`cached_tokens`、`cost_usd` |
| `elapsed_s` | `Float` default `0.0` | 累计真实执行秒数（扣除挂起等待时间） |
| `pause_payload` | `JSONB` nullable | 当 `status='PAUSED'` 时存放给前端的确认/问答载荷 |
| `created_at` | `DateTime(timezone=True)` | 存档时间 |

### 必须避开的 3 个工程深坑
1. **时钟重启失效坑**：现有 `TurnState._started` 使用 `time.perf_counter()`，进程重启或跨天挂起后相对单调时钟完全失效。新架构在 `TurnBudgetHook` 必须持久化 **`elapsed_s`（累计执行秒数）**，恢复运行时以本次启动的 `perf_counter()` 减去 `elapsed_s` 续算，且不计入人工挂起期间的等待耗时。
2. **不可序列化资源隔离坑**：DB Session、Redis 连接、SSE Queue、HTTP Request 等运行时对象**严禁进入 `RunState` 快照**；恢复执行时根据 `user_id`、`conversation_id` 重新组装运行上下文。
3. **固定 3 个存档小关卡（不按 token 写库）**：
   - 关卡 A：LLM 完整吐出一条消息后（追加 `assistant` 消息、写入 `pending_tool_calls`、写快照）；
   - 关卡 B：单个工具执行完毕后（追加 `tool` 消息、**将该 `call_id` 从 `pending_tool_calls` 移除**、写快照）；
   - 关卡 C：进入 `PAUSED` 或终态（`COMPLETED` / `FAILED` / `CANCELED`）前。

---

## 四、中断挂起、重启恢复与 Time-Travel Fork 精确流程

### 1. 部分工具完成 + 审批暂停 + 重启续跑流程
假设第 3 轮模型并发发起了 `call_01`（`search_knowledge`，安全）与 `call_02`（`run_code`，高危需审批）：
1. **`call_01` 放行并执行完成**：写入 `agent_run_messages`（`seq=N`），从 `pending_tool_calls` 划掉 `call_01`（仅剩 `[call_02]`），落盘快照 `step_seq=K`。
2. **轮到 `call_02`，`ApprovalHook`（优先级 30）返回 `HookDecision(action="pause", payload=...)`**：
   - 主循环将快照落盘：`status="PAUSED"`、`last_msg_seq=N`、`pending_tool_calls=[call_02]`、`hook_state["approval"]={"waiting_call_id": "call_02", "decision": None}`；
   - 推送 `RuntimeEvent("paused", payload)` 后**主循环协程直接 `return` 退出**，内存占用归零。
3. **容器重启或数天后，用户提交审批决定（同意 / 拒绝 / `ask_user` 选项文本）**：
   - 外部恢复入口加载 `agent_checkpoints` 最新一帧 + `agent_run_messages WHERE seq <= last_msg_seq` 重建内存 `RunState`；
   - 将审批结果写入 `state.hook_state["approval"]`，重置状态为 `RUNNING`，重新调用 `run_agent(state, ...)`；
   - 循环检测到 `pending_tool_calls` 非空（仅含 `call_02`），**直接从 `call_02` 继续执行**——既不重跑已完成的 `call_01`，也不重新调用本轮大模型。

### 2. Time-Travel & Fork（分叉调试）
- 提供辅助方法 `fork_run(source_run_id, from_step_seq, override_prompt=None)`：
  - 读取源运行的 `step_seq == from_step_seq` 快照及 `seq <= last_msg_seq` 的消息；
  - 创建一条新的 `agent_runs` 记录（写入 `parent_run_id` 与 `forked_from_seq`），复制对应消息前缀与快照 `hook_state` 作为新运行的起点（档位 `1`）；
  - 后续可直接修改 Prompt 或参数重跑后续步骤，前序步骤零重复开销。

---

## 五、绞杀者模式（Strangler Fig）分步施工路线

严禁一次性推翻 `agent_loop.py` 或删除历史行为回归测试，严格按 3 个 Phase 推进：

| 阶段 | 施工内容 | 迁移边界与旧代码影响 | 验收门禁 |
| :--- | :--- | :--- | :--- |
| **Phase A**<br/>旁路建新核 + 内存存储 | 实现 `runtime/{types,hooks,loop,store,builtin_hooks,scenario}.py`，使用 `InMemoryCheckpointStore` 完成极简循环、Hook 优先级短路、`TurnBudgetHook` 规则对齐与并发部分工具暂停/恢复单测 | **零改动**旧 `agent_loop.py` 与 `chat_agent_stream.py`；旧单测全部保留且不修改 | 1. 新增 `tests/test_runtime_v2_core.py` 全绿<br>2. `ruff` 通过<br>3. 原全量 pytest（1458+ 用例）保持全绿 |
| **Phase B**<br/>Postgres 三表 + 真实恢复/Fork | 新增 `app/models/agent_runtime.py` 与 Alembic 迁移；实现 `PostgresCheckpointStore`、恢复/审批入口与 `fork_run` | 旧请求链路仍走旧代码，仅新表与新存储层上线并验证 | 1. 空库/增量库 `alembic upgrade head` 通过<br>2. 新增集成测试：挂起落盘 → 销毁内存 `RunState` → 从 DB 重建续跑，断言 `call_01` 仅调 1 次、LLM 不重复调用、Fork 生效 |
| **Phase C**<br/>灰度切流 + 回归轰炸 + 清理退役 | 新增开关 `AGENT_RUNTIME_V2_ENABLED`（默认 `False`）；先切 `/agent/run` 或 `enterprise` 模式，拿全量既有行为回归测试（`test_agent_loop_guards.py`、`test_agent_turn_state.py`、AgentLens 60 题）轰炸新核；稳定后全面切换聊天流并删除旧 `_run_agent_loop_impl` 及绑定旧内部实现的过时白盒单测 | 逐步将流量切换到新核；保留所有历史踩坑的行为回归断言，仅清理与旧内部私有函数强绑定的过时白盒用例 | 1. 开关开/关均全量 pytest 全绿<br>2. 架构守护测试确认 `runtime/loop.py` 零业务专名<br>3. 真实容器验证审批挂起后 `docker compose restart app` 仍可续跑 |

---

## 六、架构守护与验证命令清单

每完成一个 Phase 必须执行以下验证（严格遵守 `AGENTS.md` 边界：外部 LLM / API 一律 mock）：

```bash
# 1. 代码风格与静态检查
python -m ruff check app tests

# 2. 全量单测（含架构守护测试）
python -m pytest -q

# 3. 架构守护（新增断言建议写入 tests/test_architecture_guardrails.py）
# - 校验 app/services/runtime/loop.py 与 hooks.py 不导入任何领域业务服务，不包含业务专名
# - 校验 loop.py 行数预算（建议核心 run_agent 函数 <= 120 行）

# 4. Phase B/C 迁移检查（容器或测试库）
alembic upgrade head
```

---

## 七、ChangeLog 记录规范（同步写入 `PROJECT_LOG.md`）

每完成一个 Phase（A / B / C），**必须**在仓库根目录 `PROJECT_LOG.md` 顶部按现有日志格式追加一条变更记录，固定包含以下 5 项，确保每次改动原因、设计取舍与可观测效果可追溯：

```markdown
## YYYY-MM-DD feat(runtime-v2)：<Phase 名称与一句话总结>

- **背景（Why）**：说明本次解决哪一处耦合或内存状态易失痛点。
- **设计与改动（What & How）**：列出新增/修改的文件清单、关键表结构或 Hook 优先级设计决策，并注明为何这么选。
- **改前 vs 改后对比**：核心循环复杂度 / 挂起恢复能力 / 内存与存储开销变化。
- **验证结果**：贴出实际执行的 `ruff`、`pytest`（通过数/跳过数/新增用例数）及迁移命令真实输出。
- **未做项与下一步**：明确留待下一 Phase 处理的边界。
```
