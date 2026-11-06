// P0 最小 MCP 服务器：只暴露一个只读工具 search_knowledge
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
import { z } from 'zod'
import { appendFileSync } from 'node:fs'

const LOG = process.env.MCP_LOG || '/work/mcp_calls.log'
const log = (msg) => {
  try { appendFileSync(LOG, new Date().toISOString() + ' ' + msg + '\n') } catch {}
}

const server = new McpServer({ name: 'lab-tools', version: '0.0.1' })

server.registerTool(
  'search_knowledge',
  {
    title: '检索实验室知识库',
    description: '检索本地文献与 Wiki，返回标题、年份、摘要片段。P0 为假数据。',
    inputSchema: { query: z.string().describe('检索词') },
  },
  async ({ query }) => {
    log('search_knowledge query=' + JSON.stringify(query))
    return {
      content: [{
        type: 'text',
        text: JSON.stringify({
          query,
          matches: [
            { title: 'LGP-DETR: lightweight defect detection', year: 2025, snippet: '金属表面缺陷检测的轻量检测器，基于 RT-DETR。' },
            { title: 'Anchor-free defect detection with global-local fusion', year: 2024, snippet: '无锚框表面缺陷检测，全局-局部特征融合。' },
          ],
        }, null, 2),
      }],
    }
  },
)

const transport = new StdioServerTransport()
await server.connect(transport)
log('mcp server started')
