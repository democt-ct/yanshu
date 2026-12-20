# 研枢（Yanshu）Runtime v2 架构治理评测与真机抽样回归报告

- 评测日期：2026-12-20
- 运行环境：Docker `lab-app`（`AGENT_RUNTIME_V2_ENABLED=true`、`AGENTLENS_ENABLED=1`）+ `lab-postgres` + AgentLens（`127.0.0.1:8800`）
- 说明：本报告全部数据均来自本次实机运行输出，不含估算值。

---

## 表 1：Runtime v2 六大治理能力确定性评测（0 API 成本，100% 可复现）

执行命令：`docker exec lab-app python scripts/eval_runtime_v2_governance.py`（Mock LLM 隔离网络波动，真实 Postgres 断点持久化）。

| 编号 | 治理能力与 Hook | 状态 | 耗时 (ms) | 核心实测指标 |
| :--- | :--- | :--- | ---: | :--- |
| G1 | 场景白名单拦截（`SecurityPolicyHook`） | PASS | 32.64 | `learning_tutor` 场景拦截 `run_code`、`run_shell`，越权拦截率 **100%**（实际执行 0 次） |
| G2 | 死循环与无进展熔断（`TurnBudgetHook`） | PASS | 0.52 | 连续 3 次同参调用 `search_knowledge`，前 2 次放行，第 3 次 **100% 熔断拦截**并收回 `search_knowledge` / `search_web_papers` |
| G3 | 高危审批挂起 + Postgres 断点恢复（`ApprovalHook` + `PostgresCheckpointStore`） | PASS | 65.01 | `enterprise` 场景挂起落库 **34.42 ms**，批准后 Checkpoint 恢复并完成回答 **30.56 ms**，工具精确执行 1 次（恢复成功率 **100%**） |
| G4 | 长上下文两级压缩 + KV-Cache 保护（`ContextCompactionHook`） | PASS | 1.27 | 未超水位线 100% 原样透传（KV 前缀零破坏）；超水位线估算 Token **9,580 → 2,687（节省 72.0%）**，`state.messages` 与 Store 原始真值 100% 未篡改 |
| G5 | 单条超大输出卸载（`ContextOffloadHook`） | PASS | 0.61 | 30,000 字符工具输出自动落盘，上下文缩减为 3,135 字符（压缩率 **89.5%**），原文文件可回读 |
| G6 | 合规引用护栏打回重试（`CitationGuardHook`） | PASS | 7.46 | `enterprise`（`strict=true`）首次回答缺失 `[doc#p#c]` 锚点触发 `retry=1`，二次补全 `[doc12345#p3#c2]` 后放行 |
| **合计** | **6 项治理专项** | **6/6 PASS** | **107.51** | **通过率 100.0%** |

---

## 表 2：10 题真机五桶均匀抽样回归与排障归因摘要

执行命令（`agent-lens` 仓库）：`python scripts/run_bidding_eval.py --mode live --yanshu-url http://127.0.0.1:8000 --limit 10`
原始报告：`agent-lens/server/data/last_bidding_eval_report.md`（生成时间 `2026-12-20T01:59:07Z`，总耗时 21m36s）。

| 评测桶 | 抽样题数 | 通过 | 失败 | 通过率 | 说明 |
| :--- | ---: | ---: | ---: | ---: | :--- |
| `A_disqualify_star`（实质性废标项） | 2 | 2 | 0 | 100% | 断言全过，无缺工具 |
| `B_quote_sandbox`（报价清单沙箱验算） | 2 | 2 | 0 | 100% | 断言全过，无缺工具 |
| `C_contract_redline`（合同红线条款核查） | 2 | 2 | 0 | 100% | 断言全过，无缺工具（受上游模型长响应影响，2 题耗时 621s / 685s） |
| `D_abstention_guard`（无依据拒答护栏） | 2 | 2 | 0 | 100% | 断言全过，无缺工具 |
| `E_academic_regression`（学术检索回归） | 2 | 2 | 0 | 100% | 断言全过，无缺工具 |
| **合计** | **10** | **10** | **0** | **100%** | 排障 Agent 体检分布：`healthy` 6 条、`calc_logic_mismatch`（`tool_loop` 提示证据）4 条 |

---

## 表 3：AgentLens 观测闭环核验（研枢 v2 → AgentLens 8800）

通过 `GET http://127.0.0.1:8800/api/v1/scenarios` 与 `GET http://127.0.0.1:8800/api/v1/traces?project_id=yanshu&scenario_id=enterprise&scenario_version=babf6090ce2757d7` 实测核对：

| 核验项 | 实测结果 | 结论 |
| :--- | :--- | :--- |
| `GET /api/v1/scenarios` 聚合 | 返回 `{"scenario_id": "enterprise", "scenario_version": "babf6090ce2757d7", "trace_count": 10}` | 场景包 ID 与 16 位 `manifest_hash` 短指纹 10/10 准确入库并可聚合筛选 |
| `traces` 列表元数据 | 10 条真机轨迹 `status=SUCCESS`，Token 范围 23,830–238,395，Span 数 3–9 | 全量轨迹按 `scenario_id` / `scenario_version` 精确命中 |
| `hook_summary` 与 `span_type="hook"` | 本次 10 条真机轨迹均顺利通过未触发拦停/压缩/落盘（`hook_summary=None`、`hook=0`），符合“空放行零刷屏”设计；实质触发路径已由 `tests/test_agentlens_hook.py` 与 `agent-lens/server/tests/test_scenarios_and_hooks.py` 端到端验证通过 | 观测链路与新数据契约闭环正常 |
