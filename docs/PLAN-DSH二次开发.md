# PLAN · 基于 DeepSeek Harness 的二次开发（讨论稿，待评审）

> **❌ 状态：已作废（2026-11-12）。** 用户拍板自研，DSH 运行时整体移除（提交 998789d：dsh-runtime/、dsh-spike/、适配层、内部工具桥、相关测试与 compose 服务全部删除），P0-P2 的产出随之消灭。**本文档仅存档，不得作为新窗口开工依据。** 现行 agent 工作模式见 `docs/PLAN-架构级功能.md` 与 `docs/开发分工.md`。

> 2026-11-06 起草。结论先行：**用 DSH 的插件体系做二次开发，不 fork 内核；DSH 当 agent 运行时，我们保留领域服务与 Web 产品层。**
> 本文档只是计划，未写业务代码。事实依据见 §1。

---

## 1. 已核实的事实（2026-11-06）

- DSH 开源、MIT：仓库 `deepseek-ai/deepseek-harness`，"everything is a plugin"（Cordis）。
- **agent loop 是独立包** `@deepseek-ai/dsh-agent-loop`（MIT）：可配置（agents/模型/并发工具数/会话恢复）、可通过 `ctx.agents.create()/resume()` 编程接入、README 明确支持自定义 `Agent` 实现；必要时可 fork 该包（只 fork 这一层，不 fork 整个仓库）。
- DSH 本体 Node.js，支持 `npx @deepseek-ai/dsh web` 起 Web UI（默认 127.0.0.1:3080），**不绑定 Windows 桌面**；桌面只是壳之一。
- 项目状态 developer preview：会有破坏性变更，必须锁版本 + 适配层隔离。
- 尚未核实（P0 spike 要验）：MCP 工具接入方式、执行审批交互、单进程多会话/多用户隔离、usage/成本事件。

## 2. 路线选型（为什么 plugin-first）

| 方案 | 控制力 | 升级成本 | 推荐度 |
|---|---|---|---|
| fork 整个 deepseek-harness | 最高 | 极高（monorepo 大、持续分叉） | 不建议 |
| **上游 DSH + 我们的插件包 + MCP 工具桥** | 高（工具/提示词/模型/预设都能改） | 低（锁版本、插件隔离） | **推荐** |
| 只跑 DSH 当外部服务、不写插件 | 低（只能用现成能力） | 最低 | 仅 PoC |

需要改 loop 深层行为时，再 fork `dsh-agent-loop` 单包（MIT），作为我们插件包的依赖替换，不动其它包。

## 3. 目标架构

```
[Web 前端(我们的页面)] ──SSE──> [FastAPI 领域服务] ──HTTP/ACP──> [DSH 运行时(Node)] 
                                      │                              │
                                      ├─ Postgres/Redis/权限/观测      ├─ 我们的插件包
                                      ├─ X-MOL/文献检索/引用            │   ├─ lab-tools (MCP client)
                                      └─ 产物存储/沙箱                  │   ├─ lab-preset (提示词/工具白名单)
                                                                       │   └─ lab-model (MiniMax)
                                                                       └─ 只挂我们的工具，禁用 bash/文件等 OS 工具
```

- **DSH 运行时**：独立容器（node:24-slim），不暴露公网端口，只允许 FastAPI 内网访问。
- **我们的插件包**：`dsh-runtime/plugins/lab-*`，通过 MCP 调我们的工具服务；profile 固定为 `lab`，工具白名单只有领域工具。
- **FastAPI 领域服务**：唯一事实源（用户、权限、文献、X-MOL、引用、产物、观测）。新增 `dsh_runtime_service` 做会话映射与事件转换。
- **前端**：保留我们的页面；聊天页仍连我们的 SSE，后端把 DSH 事件映射成现有 `[TRACE]/[STEPS]/文本/[DONE]` 协议。这样面试版与桌面版共用同一前端契约。

## 4. 职责划分

| 能力 | DSH 负责 | 我们负责 |
|---|---|---|
| agent loop / 工具调度 / 上下文压缩 | ✅ | 回滚用的自研 loop 保留 |
| 模型调用与流式 | ✅（MiniMax 已在 profile 可配） | 成本统计、配额 |
| 工具实现 | 只做 MCP 客户端 | ✅ 全部领域工具（检索/文献/入库/推送/产物） |
| 会话存储 | DSH session | conversation_id ↔ session_id 映射、历史落库 |
| 用户/角色/组权限 | ❌ | ✅ 签发短期 token，工具层强制 user_id |
| X-MOL 登录态 | ❌ | ✅ 按 token 取本人 storage_state |
| 文献检索/引用/摘要 | ❌ | ✅ 现有链路 |
| 产物生成与下载 | 调用工具 | ✅ 沙箱 + 产物存储 + 权限校验 |
| 可观测 | 事件流 | ✅ 落 pipeline_runs / qa_runs |

## 5. 多用户隔离与安全（Web 的生死线）

1. **每个用户一个 DSH session + 独立工作目录**（`/data/dsh/users/{user_id}`），Web profile 禁用 bash/文件/桌面工具，只允许 MCP 领域工具。
2. **短期 token**：FastAPI 为每次会话签发 5-10 分钟 JWT（绑定 user_id、组、方向），MCP server 校验后才执行；参数里禁止出现 user_id/group_id。
3. **DSH 服务不对外**：仅 compose 内网；nginx 不暴露；管理端点白名单。
4. **配额**：每用户每分钟请求数、每日 token 上限（沿用现有预算思路）。
5. **审计**：MCP 层记录 actor/tool/参数摘要/结果状态；不落正文敏感内容。
6. **回滚开关**：`AGENT_RUNTIME=local|dsh`，一键切回自研 loop；DSH 故障不影响问答基础功能。

## 6. 分阶段实施

### P0 · 可行性 spike（1-2 天，不改生产）
- Linux 容器跑 `@deepseek-ai/dsh`（锁版本），profile 只挂一个 MCP 只读工具 `search_knowledge`，接 MiniMax。
- 验收四条：①按用户会话隔离 ②工具白名单/审批可控 ③事件流能映射到我们的 SSE ④双并发不串会话。
- 输出：跑通记录 + 事件样例 + 资源占用（冷启动/内存）。**过三条才进 P1。**

**P0 结果（2026-11-06 已验证，脚手架 `dsh-spike/`）**：
- ✅ Linux（node:24-slim）无头运行 DSH 0.2.2-rc.1；依赖必须在 Linux 容器内安装（Windows 原生模块不兼容）。
- ✅ MiniMax 通过 `dsh-llm-pi-ai` 的 `openai-completions` 路由接入（apiKeyEnv 引用，不落盘）。
- ✅ MCP stdio 工具注册成功，模型侧名为 `mcp__lab__search_knowledge`；OS 工具（bash/pwsh/fs 等）已禁用。
- ✅ `--json` NDJSON 事件：`session / status(turn_start,step_start,step_end) / thinking / tool_call / tool_result / text / final`，每步带 usage（input/output/totalTokens），可直接映射我们的 `[TRACE]/[STEPS]`。
- ✅ 双并发：同一 DSH_HOME 两个会话并行 26s 各自完成，工具调用与输出不串。
- ⚠️ 待 P1 验证：审批交互（`--approval-policy ask|never`）、按用户 DSH_HOME 隔离的资源占用、断线/取消。
- 坑：新插件必须用 `- insert:` 包裹，直接写 `id` 会被当作覆盖已有条目报 "not found"。

### P1 · 工具桥与运行时适配（约 1 周）
- 新增 `lab-tools-mcp`：5 个只读工具（search_knowledge、search_web_papers、list_documents、read_document、export_citation），JWT 鉴权，跨用户 404。
- 新增 `dsh_runtime_service`：建会话/发消息/取消/事件转换；`conversation_id ↔ session_id` 落 Redis。
- `AGENT_RUNTIME` 开关 + 双运行时测试；DSH 不可用自动回退。
- 验收：agent 模式在 DSH 下完成"检索→总结→给链接"，前端协议不变。

**P1 结果（2026-11-06 已完成）**：
- 侧车 `dsh-runtime/`（MCP stdio 代理 → FastAPI `/internal/tools`）；FastAPI 内部路由短 JWT + 只读白名单，nginx 对 `/internal/` 返回 404。
- `dsh_agent_service` 完成 NDJSON → AgentLoopResult 映射，复用原 SSE/轨迹/落库/观测；`AGENT_RUNTIME=local|dsh`，DSH 不可用自动回退。
- 真实 Web 链路验收：`search_knowledge` 6 条本地结果、轨迹 running→ok、12.8s、消息落库；901 passed。
- 已补（2026-11-06）：会话 ID 持久映射——`conversations.agent_session_id` 落库，下一轮 `--session-id` 恢复；两轮“记住 42”验收通过。
- 未做（顺延 P2/P3）：取消透传、写工具/审批、产物与引用映射、按用户 DSH_HOME 隔离、删除会话时清理 DSH session。

### P2 · 写工具与产物闭环（约 1 周）
- 接入 save_note / save_to_library / run_code（仍走我们的沙箱）/ read_artifact。
- 执行审批：优先用 DSH 原生审批；没有就由 MCP 层拦截（run_code 先挂起，走现有 confirm 服务）。
- 产物卡、引用、自检（artifact_verifier）保持现有体验。
- 验收：PPT 任务在 DSH 运行时下产出、预览、下载，stop 可中断。

**P2 结果（2026-11-07 已完成）**：
- 写工具已开放（save_note/save_to_library/run_code）；run_code 走 tool_gate + 现有 confirm 服务，审批帧回投聊天 SSE。
- 产物闭环已通：真实 UI 允许后一次 run_code 生成 29KB PPT，产物卡/落库正常；903 passed。
- 未做：artifact_verifier 在 DSH 路径未接、save_to_library 仅靠提示词约束、stop 取消透传。

### P3 · 聊天与身份交互（约 1 周）
- 组内推送/周报工具进 MCP，按 token 的 role/group 限制；
- 前端轨迹展示对齐 DSH 事件（步骤/耗时/参数摘要）；
- 面试演示脚本三幕跑通。

### P4 · 桌面最终形态
- 桌面壳（DSH desktop 或 WebView2 套壳）+ 同一插件包 + 同一 MCP 工具；
- 单机模式可选本地模型/本地 DSH，仍以实验室服务端为数据源（瘦客户端优先）。

## 7. 仓库与部署布局

- 当前仓库新增 `dsh-runtime/`：`profiles/lab.yml`（agent/model/工具白名单）、`plugins/lab-tools/`、`Dockerfile`、`package.json`（锁 DSH 版本）。
- `docker-compose.yml` 增加 `lab-dsh` 服务（内网、无公网端口、健康检查）；`lab-app` 通过 `DSH_RUNTIME_URL` 访问。
- 若插件包变大，再拆独立仓库；面试前先放同仓，方便一键起。

## 8. 观测与成本

- DSH 事件 → `pipeline_steps`（工具/耗时/状态），usage → 现有 tokens 字段；
- 每次任务记录 runtime=dsh/local、rounds、stopped_reason；
- 成本上限：沿用 300s/40 万 token 的思路，在 MCP 层与运行时双层限流。

## 9. 风险与回滚

- **preview 破坏性变更**：锁版本（桌面内置 0.2.2-rc.1 与 npm 0.1.0-rc.6 线不同，P0 先统一）；适配层只在一个 service 里。
- **插件能力缺口**：自定义 UI/审批/MCP 若受限，退到"DSH 只做 agent，前端与审批仍我们"。
- **多租户隔离不达标**：Web 保持自研 loop，DSH 仅桌面用。
- **性能**：Node 冷启动与内存纳入 P0 验收；必要时常驻进程池。
- **许可证**：MIT 可商用，保留版权与许可声明；不修改 DSH 品牌对外宣称。

## 10. 待拍板

1. P0 spike 是否现在开工（只加试验容器，不动生产）？
2. 前端：保留我们的页面（推荐，产品感强）还是面试先用 DSH 的 Web UI（快但像通用工具）？
3. 切换范围：先只切 agent 模式，还是一步把快速问答也切 DSH？（建议先 agent）
4. 仓库：`dsh-runtime/` 放当前仓库，还是单独建插件仓库？（建议先同仓）
