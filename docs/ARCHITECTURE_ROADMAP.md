# 研枢（Yanshu）& AgentLens 架构复盘与后续演进路线图

> [!NOTE]
> 本文档沉淀了针对 **研枢（Yanshu）** 与 **AgentLens** 的客观评估、2025–2026 全球顶尖 Agent 系统 11 大设计坐标系、与 Pi Agent / DeepSeek Harness (`dsh`) 的战略对比，以及结合单机/小团队真实约束的**架构可实现性分级与分阶段路线图**。仅作技术复盘与架构规划记录，不涉及代码修改。

---

## 一、现状客观复盘（含金量与真实边界）

| 项目 | 当前真实定位 | 核心含金量（真有用、能干活的地方） | 距离业内生产级标准的主要硬伤 |
| :--- | :--- | :--- | :--- |
| **AgentLens** | 高质量内部研发工作台 MVP（`v0.x`） | • **真机链路闭环**：通过 `X-AgentLens-Trace-Id` 缝合协议把 HTTP 评测与异步 Span 树拼合，并内嵌进研枢 `?embed=1` 排障抽屉<br>• **领域无关评测原语**：`expected_number`、`must_contain`、`any_of`、`tool_any_of`、拒答校验与证据池反查，配合 60 题五桶数据集与双树 A/B Diff<br>• **扎实的底层写入**：纯标准库 `contextvars` 异步树、有界环形队列、乱序 Span 桩记录（stub trace）与 `BaseException` 事务回滚 | • **安全边界裸奔**：缺少 API Key 鉴权与登录态；`http`/`openai` Target 存在 SSRF 风险；缺少限流与请求体大小限制<br>• **数据生命周期与查询瓶颈**：SQLite 无 TTL/归档；列表页存在 `LIKE '%q%'` 全表扫描与相关子查询；全局写锁内逐条 execute<br>• **SDK 生态与细节**：私有协议未对齐 OTel GenAI；`urllib` 短连接无 Keep-Alive；SDK 自身未内置 payload 截断<br>• **能力深度与落地缺口**：正则幻觉检测与规则体检底座被包装为“排障 Agent”；文档主打的**回归变差企微/钉钉告警**尚未实现 |
| **研枢（Yanshu）** | 重装 AI 应用工程基座（93 个 Service / 11 容器 / 1458 单测） | • **Harness 驾驭工程扎实**：`ModePreset` 双域隔离（科研 vs 企业核查）、`TurnState` 7 道防失控刹车、拒调不扣预算与结构化替代引导<br>• **脏业务文档治理**：根治 Word 丢表/丢 `★`、PDF 框外漏列、金额换行拆半、部首怪字、假 `.pdf` 重判，实现 `[doc#p页#c块]` 锚点溯源<br>• **确定性兜底与人机协同**：算术强制进断网只读沙箱 + 同错硬熔断 + `ask_user` 挂起审批 + 多维评测（RAG 消融 / 24 黄金任务 / 60 题回归 / 压测） | • **纯架构层偏传统单体**：标准的 FastAPI + Postgres + Redis + Celery + ReAct `while` 循环，缺乏持久化断点续跑等高阶运行时创新<br>• **场景拼盘过窄**：教务管理 + 学术科研 + 政府招投标叠加，高频日常需求不足，连开发者本人缺乏使用动力<br>• **UI/UX 历史包袱**：Jinja2 + Bootstrap 5 + 4500 行 `chat.js`，四层嵌套侧栏/抽屉产生强烈“老后台系统”压迫感，未能释放原文高亮与产物画布价值 |

---

## 二、全球顶尖 Agent 系统 11 大设计坐标系（2025–2026）

对标 Anthropic Claude Code、OpenAI Agents、Cursor、Manus、Devin/Cognition、Temporal、DeepMind CaMeL、E2B/Modal、Braintrust 等一线工程实践：

### A. 执行内核 6 大分水岭

1. **Context Engineering（上下文工程 = OS 内存管理）**
   - **KV-Cache 前缀稳态**：保持 `System Prompt + Tools Schema` 前缀绝对静态与对话 Append-Only。禁止中途动态增删 `tools` JSON Schema（会击穿前序几万 Token 的 KV-Cache，导致成本与延迟成倍恶化），改用采样层约束（Logit Masking）或静态通用工具路由。
   - **Offloading（卸载为指针）**：超大工具返回（长文/日志/大表）落盘，上下文仅保留文件路径与极短摘要，按需读取。
   - **Attention Recitation（尾部注意力复述）**：周期性将全局目标、剩余步骤与红线约束追加到上下文最末尾，对抗长文本“中间遗忘（Lost in the Middle）”。
2. **Durable Execution（持久化执行引擎）**
   - **计算与状态彻底解耦**：每一步推理、工具调用、人工审批作为不可变事件写入 Event Log。
   - **核心能力**：0 内存无限期挂起等待外部审批；容器崩溃/发版重启后重放事件恢复栈且**已完成的 LLM 调用直接读缓存不重复烧钱**；支持 **Time-Travel & Fork**（从第 N 步快照分叉重跑调试）。
3. **执行环境与行动范式：MicroVM + CodeAct**
   - **Firecracker / gVisor MicroVM + CoW 快照**：硬件级隔离、150ms 级冷启动、支持瞬间快照 Fork 并行试跑多方案（Speculative Branching）。
   - **CodeAct（代码即行动）**：将工具封装为沙箱内可调用函数，让模型一次编写 Python 循环批量完成读取、清洗、计算与校验，只吐回精简结果，将交互轮次与 Token 压低一个数量级。
4. **检索代际跃迁：Agentic Search + Vision-Native RAG**
   - **Agentic Search**：针对代码、法律、标书等严谨场景，放弃单一向量 Top-K，赋予模型“目录树 + 精确词法检索 + 跳页精读”自主交叉验证能力。
   - **Vision-Native RAG（如 ColPali / ColQwen + VLM）**：跳过脆弱的 PDF 文本解析与切块，直接对页面图像建多向量索引并将整页图像送入多模态模型，彻底终结“脏排版解析地狱”。
5. **多智能体工业共识：拒绝角色扮演群聊**
   - 坚持 **Context Firewall（上下文防火墙）**（子 Agent 吞掉海量脏资料只吐提纯结论即销毁，保护主上下文）与 **Generator-Verifier 分离**（无确认偏误的独立校验者 + 确定性程序验收）。
6. **Evaluation & Data Flywheel（评测飞轮）**
   - 从离线题库升级为：隐式用户行为信号回收 → 线上坏 Trace 无监督失败聚类 → LLM Judge 针对人类盲标的 TPR/TNR 统计校准 → 全面拥抱 OTel GenAI 协议与 CI/CD 回归门禁。

### B. 内核之外的 5 大决定性拼图

7. **零信任安全与控制流/数据流隔离**：防御文档内隐藏的**间接提示词注入（Indirect Prompt Injection）**（如 CaMeL / Dual-LLM 将无权限数据提取与特权规划隔离 + 污点追踪 + 文档级 RBAC/ABAC 实时权限透传）。
8. **推理经济学与工作流固化**：大小模型动态级联路由（Model Cascading）+ **Workflow Crystallization（技能编译）**（将探索成功的高频轨迹固化为确定性脚本，降低百倍成本）。
9. **时序知识图谱记忆与权重进化（RLVR）**：带有效期的实体关系图谱解决新旧事实冲突；利用确定性验证器筛选的高质量成功轨迹反哺小模型 SFT/RLVR 蒸馏。
10. **跨越“无 API 世界”与开放协议**：MCP / A2A 协议标准化 + 面向无 API 遗留系统的 Hybrid GUI Computer Use。
11. **Agentic UX（交互即架构）**：跳出“单对话框吐 Markdown”，转向**工作区画布 + 原文锚点双向高亮联动 + 异步任务流 + 局部 Diff 审批与随时接管**。

---

## 三、与 Pi Agent / DeepSeek Harness (`dsh`) 的对比与战略定位

| 对比维度 | Pi Agent / DeepSeek Harness (`dsh`) | 研枢（Yanshu）战略定位 |
| :--- | :--- | :--- |
| **核心哲学** | `Agent = Model + Harness`；极简原语（Pi 仅 4 工具）或万物皆插件（Cordis 事件内核 + 极限前缀缓存） | 应用工程级全栈工作台（文档解析 + 混合检索 + 沙箱 + 业务闭环） |
| **服务对象与载体** | 面向开发者的终端/IDE 工具，运行在可信本地环境 | 面向知识工作者与业务用户的浏览器端工作台，多租户隔离 |
| **竞争判断** | **绝不在通用 Harness 层与之比拼轻量或插件化**：通用循环底座正在迅速商品化，从零重写一个 Cordis 级内核没有产品 ROI | **聚焦应用层不可替代的壁垒**：脏文档资产化 + 断网沙箱审批 + 类 NotebookLM/Artifacts 的 Agentic UX + 垂直场景评测护栏 |
| **新产品定位** | — | **通用深度文档与数据工作台（自托管增强版 NotebookLM + 代码沙箱）**；原“科研”“招投标/合同”降级为按需加载的场景 Skill 插件包 |

> [!IMPORTANT]
> **战略取舍原则**：不重复造一个更轻的通用终端 Harness 轮子；而是让现有研枢后端退居二线作为“文档资产与沙箱引擎”，把核心改造集中在**高频可用的 UX 形态、KV-Cache 经济性、轻量级持久化断点续跑与高价值安全防线**上。

---

## 四、架构可实现性分级矩阵（个人 + AI 协同 + 单机/小机约束）

结合**单机/小服务器资源、当前研枢 + AgentLens 代码基础、以及投入产出比**，将顶尖架构要素拆分为三个可实现性梯队：

| 可实现性等级 | 架构能力项 | 为什么可行 / 为何不可行（工程落地判断） |
| :--- | :--- | :--- |
| **🟢 P0/P1<br/>极高可实现、高 ROI**<br/>（可直接落地） | **React + Vite + Tailwind 极简三栏工作台** | 复用现有 FastAPI 业务接口与认证体系；最大工作量不在写前端组件，而在于把旧路由里混用 Jinja2 HTML 的响应补齐为纯 JSON + 统一规范的 SSE 事件流。 |
| **🟢 P0/P1<br/>极高可实现、高 ROI** | **Context Engineering & KV-Cache 治理** | 无需改框架：冻结前端传给模型的静态 `tools` 全集（用轻量状态约束替代动态 `load_tools` 改 schema）、大检索/文件输出落盘传指针、`TurnState` 注入尾部目标复述；AgentLens 补 `cached_tokens` 统计即可量化前后差距。 |
| **🟢 P0/P1<br/>极高可实现、高 ROI** | **轻量级 Durable Execution（Postgres 状态机）** | **不引入 Temporal/Restate**（运维过重）；直接在现有 PostgreSQL 建 `agent_runs` + `agent_checkpoints` 表，每步序列化保存 `messages + TurnState + step_index`，即可实现容器重启续跑、长周期审批挂起与第 N 步 Fork 重跑。 |
| **🟢 P0/P1<br/>极高可实现、高 ROI** | **AgentLens 安全底线与回归告警闭环** | 补 API Key 中间件、Target URL 白名单/禁止内网 IP（防 SSRF）、SDK 改用 `http.client` Keep-Alive + 内置截断、实验结束比对基线自动发 Webhook/企微告警，工程量小且立刻补齐对外交付短板。 |
| **🟡 P2<br/>适合做务实平替**<br/>（中长期演进） | **视觉增强检索（平替 Vision-Native RAG）** | **不部署耗显存的 ColPali 向量服务**；采用**“低成本文本/目录粗定位 + 复杂表格/公式页按需转 PNG 喂 VLM 精读”**，零新增基础设施即可解决 90% 的奇葩 PDF 跨栏/合并单元格问题。 |
| **🟡 P2<br/>适合做务实平替** | **轻量 CodeAct 编排** | 基于现有 `lab-sandbox` 容器，在沙箱内暴露只读文档/表格访问 helper，让模型在高频批量算账或跨表对比时用一段 Python 脚本一次跑完，减少往返轮次。 |
| **🟡 P2<br/>适合做务实平替** | **轻量防间接注入护栏** | 不做复杂的虚拟机级污点追踪，先做**不可信文档 XML/隔离边界包裹 + 系统指令冲突剥离 + 高危外发/写库工具硬门禁 + 红队注入回归题集**。 |
| **🔴 明确不自建**<br/>（避坑区） | **自建 Firecracker MicroVM + CoW 快照** | Windows 开发机与 2G 小服务器均不支持 KVM 嵌套虚拟化且运维极重；若未来强需毫秒级投机分支沙箱，直接通过接口接入 E2B / Modal。 |
| **🔴 明确不自建** | **推倒重写 Cordis 级动态插件内核** | 仿写一套热插拔 IoC 插件总线会消耗数周精力重构现有 93 个 Service，对终端用户价值几乎为零；用现有 `ModePreset` + `SkillRegistry` 足够清晰。 |
| **🔴 明确不自建** | **自建大规模 RLVR 训练与在线聚类集群** | 缺乏海量线上流量与 GPU 训练资源；先通过 AgentLens 离线导出高质量轨迹与 LLM 失败归因代替，后续有数据时再做轻量 LoRA SFT。 |

---

## 五、后续分阶段演进路线图

```mermaid
flowchart LR
    P1["Phase 1：可用性与产品重塑\nReact 极简三栏工作台 + 场景去小众化"] --> P2["Phase 2：成本与观测治理\nKV-Cache 前缀稳态 + AgentLens 安全与告警"]
    P2 --> P3["Phase 3：运行时架构质变\nPostgres Checkpoint 持久化断点续跑与 Fork"]
    P3 --> P4["Phase 4：精读与防线进阶\n按需页转图 VLM 精读 + 轻量 CodeAct + 注入红队"]
```

| 阶段 | 核心目标 | 关键实施动作 | 量化验收标准 |
| :--- | :--- | :--- | :--- |
| **Phase 1<br/>让产品天天想用** | 彻底摆脱“老旧后台感”与窄场景束缚 | 1. 确立「通用文档与数据工作台」主界面，科研/招投标收拢为场景预设包<br>2. 后端剥离/补充纯 JSON 接口与统一 SSE 事件协议<br>3. 新建 React + Vite + Tailwind 三栏工作台（左侧资料拖入/勾选 + 中间极简推理流 + 右侧原文锚点高亮与产物画布） | 日常读技术文档、分析 Excel、调研网页可直接替代传统聊天窗口；点击 `[doc#p页#c块]` 右侧直接定位原文 |
| **Phase 2<br/>打通经济学与闭环** | 看得见成本并把回归告警真正闭环 | 1. AgentLens 补齐 `cached_tokens` 统计、API Key 鉴权、SSRF 防护与回归 Webhook 告警<br>2. 研枢消除动态改 `tools` schema 导致的缓存击穿，大工具输出卸载到文件指针 | 同一长链路多轮任务 KV-Cache 命中率显著拉升，单位任务 Token 成本下降；实验退步自动触发告警 |
| **Phase 3<br/>补齐硬核系统架构** | 告别内存协程脆弱性，实现生产级运行时 | 1. Postgres 增加 `agent_runs` / `agent_checkpoints` 状态表<br>2. 解耦 `chat_agent_stream.py` 巨型协程为“执行器写事件 + SSE 断点消费”<br>3. 支持 `ask_user` 长期挂起、容器重启自动恢复、指定步数 Fork 重跑 | 任务执行中重启 `lab-app` 容器后任务不中断，可从断点续跑或回溯重放 |
| **Phase 4<br/>能力天花板跃迁** | 解决剩余脏解析长尾并筑牢安全边界 | 1. 复杂页按需渲染 PNG 交由 VLM 精读<br>2. 沙箱升级多文件批量 Python 编排（轻量 CodeAct）<br>3. 构造恶意标书/网页进行间接提示词注入红队攻防与拦截加固 | 奇葩排版表格零丢失；红队注入样本拦截率达到 100% 且正常核查零误杀 |
