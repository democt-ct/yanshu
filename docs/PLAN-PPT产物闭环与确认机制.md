# 执行计划：最小产物闭环（论文→PPT）+ 工具确认机制 + 成本观测

> 定稿：2026-11-04（基于用户关于"AI native 方向 / dsh·pi 借鉴边界 / 每步实时展示"的讨论）
> 状态：**待评审**（用户确认后开工）
> 配套：`docs/PLAN-输入区重构与Agent工作模式.md`（模块 C/D 已落地）、`docs/PLAN-功能演进.md`（F4/F5 关联）

---

## 0. 决策记录（2026-11-04 用户拍板）

| # | 决策 | 结论 |
|---|---|---|
| 1 | 产物闭环试点 | **论文→组会 PPT**：最低闭环 = 精读库内文献 → 智能体生成 .pptx → 聊天流可点击下载 |
| 2 | 确认机制 | 分级：只读工具不确认；save_note 亮行不阻塞；**run_code 产物前阻塞确认**（每步实时展示优先，额度不设限） |
| 3 | 成本口径 | **先可见不设限**：token 用量进观测页；read_document 维持字符预算；引导词"读一次→提炼→不重读" |
| 4 | 编排（子任务树）| **明确缓做**：等 PPT/对比等真实长任务跑过、暴露单循环天花板后再议（借鉴 pi 机制，不集成本体） |
| 5 | 白名单配置化 | 缓做（变动频率低，代码内清单 + 测试覆盖更安全） |

## 1. 现状盘点（都已核实，闭环比预想近）

- 沙箱 `python:3.12-slim`：numpy/pandas/matplotlib 已预装；`python -I` 子进程执行；rlimits/断网/只读 rootfs/非 root；**缺 python-pptx**
- run_code 产物链路**完整**：沙箱回收文件 → base64 回传 → `_save_artifacts` 落盘 `uploads/sandbox/<user>/<run>/` → 结果自带 `artifacts[].url`（`/agent/artifacts/{user_id}/{run_id}/{filename}`，本人鉴权）——**只差聊天流渲染**
- SSE 工具步骤流（模块 C）：工具名/参数/耗时/结果数实时滚动，已全模式标配
- 停止信号服务：`stop_signal_service` 按 request_id 注册/触发——**确认机制可复用同款骨架**

## 2. 批次 1：PPT 产物闭环（核心，约半天）

### 2.1 沙箱镜像加 python-pptx
- `sandbox/requirements.txt` 加 `python-pptx==1.0.2`；`docker compose build sandbox && up -d`
- 健康检查已有；重建风险低（沙箱无状态，产物在宿主 uploads）

### 2.2 系统提示词加"PPT 工作法"（CHAT_AGENT_SYSTEM_PROMPT 追加）
```
用户要求把文献做成 PPT/演示时：
1) read_document 读全文一次（禁止反复重读，控制成本）；
2) 提炼 8-12 页组会结构：封面/研究背景/方法/实验结果/结论/致谢；
3) run_code 用 python-pptx 一次生成 report.pptx：每页=标题+3-5条要点，
   中文字体用默认，保存为 artifacts 上报（文件名 report.pptx）；
4) 最终回答报告页数与文件名。
```
- v1 口径（诚实预期）：**要点条目式骨架，不美化**（无母版/配色）；模板美化留后续迭代

### 2.3 产物卡片进聊天流
- 服务端：`_agent_event_stream` 从 run_code 工具结果收集 artifacts，发 `data: [ARTIFACTS]` 事件（文件名/大小/URL）
- 前端：回答下方渲染下载卡片（📎 文件名 · 大小 · 点击下载）；**同时把下载链接追加进最终消息正文**（markdown 链接，落库后历史可回看）
- 验收：问"把《xx》做成组会PPT" → 实时看到 读全文→生成 步骤 → 回答下方出现 PPT 下载卡 → 下载打开无损坏

## 3. 批次 2：工具确认机制（约半天-1天）

### 3.1 后端：确认服务（复用停止信号骨架）
- 新增 `confirm_signal_service`：按 `request_id` 注册；`/chat/conversations/{id}/confirm?request_id=&allow=` 触发
- agent 执行 `run_code` 前等待确认事件，**120s 未响应视为拒绝**（工具返回"用户未确认，已跳过"，循环继续不中断）
- **预算时钟暂停**：等待确认期间不计入 180s 预算（累计 paused_ms 从 elapsed 中扣除）——用户慢慢看代码，不该烧执行预算

### 3.2 前端：流内交互行
- SSE 新事件 `data: [CONFIRM] {tool:"run_code", args_summary:"生成 report.pptx（约30s）"}` → 执行过程区渲染"🤖 请求执行代码生成 PPT [允许] [拒绝]"
- 点击 → POST 确认接口 → 流内该行变为"✔ 已允许 / ✕ 已拒绝"；无 JS 刷新依赖

### 3.3 save_note 亮行（不阻塞）
- 工具行 detail 已显示；补笔记标题进 args_summary（"保存笔记《xx》"），无需确认

## 4. 批次 3：成本观测（约半天）

- `chat_complete` 捕获响应 `usage`（prompt/completion tokens，当前被 `_parse_llm_message` 丢弃）→ 逐轮累计进 `result`
- agent 消息 meta + qa_run + 观测页：本次智能体共 N 轮 / 消耗 X+Y tokens；观测时间线 agent 记录加 tokens 列
- 验收：跑一次 PPT 任务，观测页能看到总 token 与分工具耗时

## 5. 批次 4：export_citation 工具（顺手，半小时级）

- `agent_tools` 新增只读工具：输入论文 title/url，输出 BibTeX + GB/T 7714（复用 `citation_export_service`）
- 白名单与 TOOL_LABELS 各加一行；不涉及确认（只读）

## 6. 明确缓做 / 不做

- 子任务编排（pi 式任务树）：等批次 1-3 跑过真实任务后拿痛点说话
- compare_papers（F5）、写作模式（F4）：单独立项
- PPT 模板美化（母版/配色/图表页）：等骨架版用户验收后迭代
- 白名单配置化、token 硬限额

## 7. 风险与对策

| 风险 | 对策 |
|---|---|
| python-pptx 在沙箱断网环境装不上 | 镜像构建时装（阿里 pypi 镜像已在 Dockerfile 配好），非运行时装 |
| 确认等待把 SSE 拖超时（前端 5 分钟无数据断开） | 等待期间每 15s 发心跳 `[STATUS]`；120s 自动拒绝兜底 |
| 模型一次生成脚本过长失败 | 引导词明确"一次 run_code 完成"；run_code 参数上限 2 万字符已有；失败时模型可自修复重试（现有循环能力） |
| PPT 中文乱码 | python-pptx 默认字体在无中文字体的 slim 镜像可能异常 → 生成后沙箱内不做渲染（pptx 是 XML，字体在打开端解析），风险低；验收时人工打开确认 |

## 8. 执行纪律

- 每批次独立交付：ruff + 全量 pytest（基线 823）+ Playwright 实测 + 本地提交 + PROJECT_LOG
- 改 Python 重启 app；改前端版本号递增并提醒强刷；不动 `.env` 真实值；AGENT 预算参数不碰
