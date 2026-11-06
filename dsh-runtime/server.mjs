// DSH 运行时 HTTP 包装：POST /run 启动一次 dsh headless，stdout 的 NDJSON 原样流回。
// 给 FastAPI 的 dsh_agent_service 消费；不对外暴露（compose 内网）。
import http from 'node:http'
import { spawn } from 'node:child_process'
import { cpSync, existsSync, mkdirSync } from 'node:fs'

const PORT = Number(process.env.PORT || 8099)
const HOME = process.env.DSH_HOME || '/data/dsh'
const PROFILE_SRC = '/app/profile'
const PROFILE_DST = `${HOME}/profiles/lab`
const RUNTIME_TOKEN = process.env.DSH_RUNTIME_TOKEN || ''
const DSH_BIN = '/app/node_modules/.bin/dsh'

function ensureProfile() {
  mkdirSync(`${HOME}/profiles`, { recursive: true })
  if (!existsSync(PROFILE_DST)) cpSync(PROFILE_SRC, PROFILE_DST, { recursive: true })
  else {
    // 配置更新时覆盖 patch 与 package，保留 sessions
    cpSync(`${PROFILE_SRC}/cordis.patch.yml`, `${PROFILE_DST}/cordis.patch.yml`)
    cpSync(`${PROFILE_SRC}/package.json`, `${PROFILE_DST}/package.json`)
  }
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = []
    let size = 0
    req.on('data', (c) => {
      size += c.length
      if (size > 1_000_000) { reject(new Error('body too large')); req.destroy(); return }
      chunks.push(c)
    })
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')))
    req.on('error', reject)
  })
}

ensureProfile()

const server = http.createServer(async (req, res) => {
  if (req.method === 'GET' && req.url === '/health') {
    res.writeHead(200, { 'Content-Type': 'application/json' })
    res.end(JSON.stringify({ ok: true }))
    return
  }
  if (req.method !== 'POST' || req.url !== '/run') {
    res.writeHead(404)
    res.end()
    return
  }
  if (RUNTIME_TOKEN && req.headers['x-runtime-token'] !== RUNTIME_TOKEN) {
    res.writeHead(403)
    res.end()
    return
  }
  let body
  try {
    body = JSON.parse(await readBody(req))
  } catch {
    res.writeHead(400)
    res.end('bad json')
    return
  }
  const task = String(body.task || '').trim()
  const token = String(body.token || '')
  if (!task || !token) {
    res.writeHead(400)
    res.end('task and token required')
    return
  }
  res.writeHead(200, {
    'Content-Type': 'application/x-ndjson; charset=utf-8',
    'Cache-Control': 'no-cache',
    Connection: 'keep-alive',
  })
  const args = [DSH_BIN, '--profile', 'lab', '--json']
  if (body.sessionId) args.push('--session-id', String(body.sessionId))
  args.push(task)
  const child = spawn(process.execPath, args, {
    env: {
      ...process.env,
      DSH_HOME: HOME,
      DSH_TELEMETRY_MODE: 'DISABLED',
      LAB_API_URL: process.env.LAB_API_URL || 'http://app:8000',
      MCP_TOKEN: token,
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  const timeoutMs = Number(body.timeout_s || 300) * 1000
  const timer = setTimeout(() => {
    child.kill('SIGTERM')
    res.write(JSON.stringify({ type: 'runtime_timeout' }) + '\n')
  }, timeoutMs)
  let stderr = ''
  child.stderr.on('data', (chunk) => {
    stderr = (stderr + chunk.toString()).slice(-4000)
  })
  child.stdout.on('data', (chunk) => res.write(chunk))
  child.on('close', (code, signal) => {
    clearTimeout(timer)
    if (code !== 0) console.error('dsh exited', code, signal, stderr)
    res.write(JSON.stringify({ type: 'runtime_exit', code, signal }) + '\n')
    res.end()
  })
  req.on('close', () => {
    clearTimeout(timer)
    child.kill('SIGTERM')
  })
})

server.listen(PORT, '0.0.0.0', () => console.log(`dsh-runtime listening :${PORT}`))
