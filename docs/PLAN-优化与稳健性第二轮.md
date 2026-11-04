# 执行计划：优化与稳健性第二轮（回路之后）

> 定稿：2026-11-04（回路批次 1-4 落地、845 passed 之后）
> 状态：**待评审**
> 配套：`docs/PLAN-架构与稳健性.md`（本计划承接其 A/B/C/E 模块）、`docs/PLAN-功能演进.md`（F4）

---

## 0. 现状快照（计划依据）

- **已闭合**：执行/安全/观测/产物迭代/交付自检 五回路；10 工具白名单；845 passed / ruff 清零；12+ 本地提交未推送
- **三个恶化中的债**：
  1. **chat.py 3214 行**（计划时 2449）——两轮会话又长 700+ 行，定位/合并成本持续恶化
  2. **Docker Desktop 当日两次崩溃**（夜间 + 上午）——引擎挂=全栈瘫，nginx/celery 不自动恢复
  3. **镜像 2 个月未重建**——defusedxml 等容器内手装，重建即丢；无数据库备份
- **一个紧迫窗口**：**轨迹评测窗口 11/1–11/10**，今天 11/04 剩 6 天；runner/种子集/第四桶数据源（escalation_suggested）全部就绪但未接线
- **挂起的用户决策**：Agent 预算 240s/4轮（建议：交互回路落地后先实测再定）、注册准入方式

## 批次 A · 环境与质量收口（约半天，先做——防"再白干一天"）

| 项 | 内容 | 验收 |
|---|---|---|
| A1 Docker 崩溃排查 | 看 Docker Desktop 日志定位两次退出原因（内存/WSL/版本）；compose 加 `restart: unless-stopped` 普查（现有服务补齐）；**重启自恢复演练**（kill 引擎→up -d→全栈自愈清单） | 引擎重启后 `docker compose up -d` 一条命令全栈回来 |
| A2 镜像重建固化 | `docker compose build app celery-worker celery-beat`（defusedxml/playwright 烤进镜像）；重建后全量 pytest 复跑 | 重建容器 845 不红 |
| A3 make check + pre-commit | Makefile：`make check` = ruff + pytest + `node --check` 前端 JS；本地 pre-commit 钩子（--no-verify 可跳） | 提交前自动全绿 |
| A4 数据库备份 | 每日 pg_dump（Celery beat）→ uploads/backups 轮换保留 7 份；恢复演练一次 | 备份文件存在且可导入验证 |
| A5 存档引导收尾模板 | 深度综述/对比类任务回答模板追加"要把结论存为笔记吗？"（提示词零代码） | 新任务末尾出现引导 |
| A6 F1 真实点击补验 | 白天来源热，跑 gui_test_night5_cite.py 一次 | 真实卡片复制 toast |

## 批次 B · 评测补课（⏰ 剩 6 天，与 A 并行）

| 项 | 内容 |
|---|---|
| B1 轨迹评测接线 | eval/trajectory_runner.py 接聊天链路（构造会话跑三桶用例：单轮问答/多步串行/开放式升级）；产出 JSONL 报告 |
| B2 第四桶数据核对 | escalation_suggested 落库后跑一批真实问句，核对"该升级未升级"信号是否符合预期（假阳/假阴样本收集） |
| B3 黄金集扩充 | 检索评测黄金集扩到 60 条 + 规则体检表（PLAN-检索提速 阶段 6） |
| B4 评测结论落盘 | eval/ 报告 + PROJECT_LOG 记录，作为 11/10 复盘输入 |

## 批次 C · chat.py 拆分（约 1 天，845 测试是安全网）

按 AGENTS.md 纪律（>400 行多职责应拆）。目标：**chat.py ≤ 1200 行**，拆出：

| 新模块 | 内容 | 行数约 |
|---|---|---|
| `services/agent_chat_service.py` | _agent_event_stream + 产物/引用/自检/确认钩子（本轮新增的大块） | ~500 |
| `services/deep_research_chat_service.py` | _deep_research_event_stream + 参数解析回显 | ~350 |
| `services/qa_stream_service.py` | _qa_event_stream(_inner) 意图/检索/生成编排 | ~700 |
| `services/message_compress.py` | 历史压缩/截断（_compress/_smart_truncate） | ~200 |
| `routers/chat.py` | 只留路由声明/参数校验/调用服务 | ~800 |

纪律：纯搬移不改逻辑；每拆一块跑全量 pytest；ruff 清零。

## 批次 D · SSE 断线续传（约 1 天，用户实测痛点）

- 服务端：SSE 每事件带 `id: <seq>`；事件原文追加 Redis（`sse:{request_id}`，TTL 10 分钟，上限 512KB）
- 前端：EventSource 断线后带 `Last-Event-ID` 重连 `/stream/resume` → 服务端从 Redis 回放缺失事件 → **不重跑 LLM**
- 验收：生成中断网 5 秒重连 → 内容无缺口、不重复扣费

## 批次 E · 写作模式 F4（约 1-2 天，AI-native 下一个大功能）

- 三模式状态机扩第四入口"写作"：贴段落+选库内参考文献 → 润色/中英互译/审稿回复/改写
- 复用：流式链路/文献上下文组装/意图分流；输出标注参考了哪些文献
- 与 Agent 关系：写作模式是固定流水线（不自主调工具），与三模式并列

## 明确缓做

像素级 PPT 预览、子任务编排、白名单配置化、token 硬限额、F3/F5/F6、生产 HTTPS/域名

## 建议执行序

A（半天，防瘫）→ B（窗口紧）→ C（债恶化中）→ D → E；每批独立提交+PROJECT_LOG+845 基线只增不减。
