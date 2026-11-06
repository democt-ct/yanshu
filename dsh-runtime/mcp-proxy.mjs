// MCP stdio 代理：把 DSH 的工具调用转发到 FastAPI 的 /internal/tools。
// 每次 DSH 会话启动时由 profile 拉起，MCP_TOKEN 是本次任务的短期 JWT。
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
import {
  CallToolRequestSchema,
  ListToolsRequestSchema,
} from '@modelcontextprotocol/sdk/types.js'

const BASE = process.env.LAB_API_URL
const TOKEN = process.env.MCP_TOKEN
if (!BASE || !TOKEN) {
  console.error('mcp-proxy: missing LAB_API_URL or MCP_TOKEN')
  process.exit(1)
}
const headers = {
  Authorization: `Bearer ${TOKEN}`,
  'Content-Type': 'application/json',
}

const manifestResp = await fetch(`${BASE}/internal/tools/manifest`, { headers })
if (!manifestResp.ok) {
  console.error('mcp-proxy: manifest failed', manifestResp.status, await manifestResp.text())
  process.exit(1)
}
const { tools = [] } = await manifestResp.json()

const server = new Server(
  { name: 'lab-tools', version: '0.1.0' },
  { capabilities: { tools: {} } },
)

server.setRequestHandler(ListToolsRequestSchema, async () => ({
  tools: tools.map((t) => ({
    name: t.name,
    description: t.description,
    inputSchema: t.inputSchema,
  })),
}))

server.setRequestHandler(CallToolRequestSchema, async (request) => {
  const name = request.params.name
  const args = request.params.arguments ?? {}
  try {
    const resp = await fetch(`${BASE}/internal/tools/${encodeURIComponent(name)}`, {
      method: 'POST',
      headers,
      body: JSON.stringify(args),
    })
    const data = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }))
    return {
      content: [{ type: 'text', text: JSON.stringify(data) }],
      isError: !data.ok,
    }
  } catch (exc) {
    return {
      content: [{ type: 'text', text: JSON.stringify({ ok: false, error: String(exc) }) }],
      isError: true,
    }
  }
})

await server.connect(new StdioServerTransport())
