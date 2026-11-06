# DSH P0 验证脚手架（2026-11-06）

目的：验证 DeepSeek Harness 能否作为本系统的 agent 运行时。结论与数据见 `docs/PLAN-DSH二次开发.md` 与 `PROJECT_LOG.md`。

## 已验证

- DSH 0.2.2-rc.1 在 Linux（node:24-slim）可无头运行
- MiniMax（OpenAI-compatible 路由）可接入
- MCP stdio 工具可注册为 `mcp__lab__search_knowledge`
- `--json` 输出 NDJSON：session / status / thinking / tool_call / tool_result / text / final
- 双并发会话互不串扰（26s 内两条任务各自完成）

## 复现

```bash
# 1) 安装（必须在 Linux 容器内装，Windows 原生模块不兼容）
docker run --rm -v "$PWD:/work" -w /work node:24-slim \
  npm install --no-audit --no-fund

# 2) 跑一条任务（密钥从仓库 .env 读取，不落盘）
export MINIMAX_API_KEY=$(grep '^LLM_API_KEY=' ../.env | cut -d= -f2-)
docker run --rm -v "$PWD:/work" -w /work \
  -e MINIMAX_API_KEY -e DSH_HOME=/work/home -e DSH_TELEMETRY_MODE=DISABLED \
  node:24-slim ./node_modules/.bin/dsh --profile lab \
  '调用 search_knowledge 检索“金属表面缺陷检测”，只回答结果条数。'
```

## 配置要点

- `home/profiles/lab/cordis.patch.yml`：MiniMax provider + 禁用 OS 工具 + 插入 MCP 客户端
- **新插件必须用 `- insert:` 包裹**；直接写 `id` 会被当成“覆盖已有条目”而报 not found
- `mcp_lab_server.mjs`：P0 假数据 MCP 服务，调用记录写入 `mcp_calls.log`
