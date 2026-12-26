import type { SourceItem, ToolTraceStep } from './types'

export type ParsedSSEEvent =
  | { type: 'start' }
  | { type: 'done' }
  | { type: 'error'; message: string }
  | { type: 'status'; text: string }
  | { type: 'think'; delta: string; chars: number; round?: number }
  | { type: 'prose'; text: string }
  | { type: 'token'; delta: string }
  | { type: 'tool'; step: ToolTraceStep }
  | { type: 'confirm'; idx: number; tool: string; detail: string; argsSummary?: string }
  | { type: 'confirm_done'; idx: number; allowed: boolean }
  | { type: 'ask'; idx: number; question: string; options: string[] }
  | { type: 'ask_done'; idx: number }
  | { type: 'run'; payload: Record<string, unknown> }
  | { type: 'citations'; sources: SourceItem[] }
  | { type: 'artifacts'; items: Array<{ filename: string; url?: string; size_bytes?: number }> }
  | { type: 'msg_id'; messageId: string }
  | { type: 'clarify'; text: string }

function parseTracePayload(raw: string): ParsedSSEEvent | null {
  let obj: Record<string, unknown>
  try {
    obj = JSON.parse(raw)
  } catch {
    return null
  }
  const stepKey = String(obj.step || '')
  const status = String(obj.status || 'running')
  const detail = String(obj.detail || '')
  const meta = (obj.meta && typeof obj.meta === 'object' ? obj.meta : {}) as Record<string, unknown>

  if (stepKey.startsWith('tool:')) {
    const toolName = String(meta.tool || stepKey.slice(5) || 'tool')
    return {
      type: 'tool',
      step: {
        step: stepKey,
        call_id: typeof meta.call_id === 'string' && meta.call_id ? meta.call_id : undefined,
        idx: typeof meta.idx === 'number' ? meta.idx : null,
        round: typeof meta.round === 'number' ? meta.round : null,
        tool: toolName,
        status,
        detail,
        args_summary: String(meta.args_summary || ''),
        raw_args: String(meta.raw_args || ''),
        raw_output: String(meta.raw_output || ''),
        result_preview: String(meta.result_preview || ''),
        result_count: typeof meta.result_count === 'number' ? meta.result_count : null,
        ms: typeof meta.ms === 'number' ? meta.ms : null,
        ok: typeof meta.ok === 'boolean' ? meta.ok : null,
      },
    }
  }

  if (stepKey.startsWith('confirm:')) {
    const idx = typeof meta.idx === 'number' ? meta.idx : Number(stepKey.slice(8)) || 0
    if (status === 'running') {
      return {
        type: 'confirm',
        idx,
        tool: String(meta.tool || '工具'),
        detail: detail || '请求执行高风险操作，等待确认',
        argsSummary: String(meta.args_summary || ''),
      }
    }
    return {
      type: 'confirm_done',
      idx,
      allowed: status === 'ok',
    }
  }

  if (stepKey.startsWith('ask:')) {
    const idx = typeof meta.idx === 'number' ? meta.idx : Number(stepKey.slice(4)) || 0
    if (status === 'running' && Array.isArray(meta.options)) {
      return {
        type: 'ask',
        idx,
        question: detail || '请选择一项以继续',
        options: meta.options.map((o) => String(o)),
      }
    }
    return { type: 'ask_done', idx }
  }

  if (detail) {
    return { type: 'status', text: detail }
  }
  return null
}

export function parseSSEData(raw: string): ParsedSSEEvent | null {
  if (!raw) return null
  if (raw === '[DONE]') return { type: 'done' }
  if (raw.startsWith('[START]')) return { type: 'start' }

  if (raw.startsWith('[ERROR]')) {
    return { type: 'error', message: raw.slice(7).trim() || '生成失败，请稍后重试' }
  }
  if (raw.startsWith('[STATUS]')) {
    return { type: 'status', text: raw.slice(8).trim() }
  }
  if (raw.startsWith('[THINK]')) {
    try {
      const payload = JSON.parse(raw.slice(7).trim())
      if (payload?.delta) {
        return {
          type: 'think',
          delta: String(payload.delta),
          chars: Number(payload.chars || 0),
          round: typeof payload.round === 'number' ? payload.round : undefined,
        }
      }
    } catch {
      return null
    }
    return null
  }
  if (raw.startsWith('[PROSE]')) {
    const rest = raw.slice(7).trim()
    try {
      const text = JSON.parse(rest)
      return text ? { type: 'prose', text: String(text) } : null
    } catch {
      return rest ? { type: 'prose', text: rest } : null
    }
  }
  if (raw.startsWith('[TRACE]')) {
    return parseTracePayload(raw.slice(7).trim())
  }
  if (raw.startsWith('[RESEARCH]')) {
    return parseTracePayload(raw.slice(10).trim())
  }
  if (raw.startsWith('[RUN]')) {
    try {
      return { type: 'run', payload: JSON.parse(raw.slice(5).trim()) }
    } catch {
      return null
    }
  }
  if (raw.startsWith('[CITATIONS]')) {
    try {
      const arr = JSON.parse(raw.slice(11).trim())
      return Array.isArray(arr) ? { type: 'citations', sources: arr } : null
    } catch {
      return null
    }
  }
  if (raw.startsWith('[ARTIFACTS]')) {
    try {
      const data = JSON.parse(raw.slice(11).trim())
      const items = Array.isArray(data) ? data : Array.isArray(data?.items) ? data.items : []
      return { type: 'artifacts', items }
    } catch {
      return null
    }
  }
  if (raw.startsWith('[MSG_ID]')) {
    try {
      const obj = JSON.parse(raw.slice(8).trim())
      if (obj?.message_id) return { type: 'msg_id', messageId: String(obj.message_id) }
    } catch {
      return null
    }
    return null
  }
  if (raw.startsWith('[CLARIFY]')) {
    const rest = raw.slice(9).trim()
    try {
      return { type: 'clarify', text: String(JSON.parse(rest)) }
    } catch {
      return { type: 'clarify', text: rest }
    }
  }
  if (
    raw.startsWith('[STEPS]') ||
    raw.startsWith('[SUGGEST]') ||
    raw.startsWith('[ANALYSIS_DONE]') ||
    raw.startsWith('[PROGRESS]')
  ) {
    return null
  }

  // Regular content token (JSON-encoded string from server)
  let delta = raw
  try {
    const parsed = JSON.parse(raw)
    if (typeof parsed === 'string') delta = parsed
  } catch {
    // keep raw
  }
  return { type: 'token', delta }
}

export interface StreamConnection {
  close: () => void
  getLastEventId: () => number
}

export function openChatStream(
  url: string,
  handlers: {
    onEvent: (event: ParsedSSEEvent, eventId: number) => void
    onError: () => void
  }
): StreamConnection {
  let lastEventId = 0
  let closed = false
  const es = new EventSource(url, { withCredentials: true })

  es.onmessage = (ev: MessageEvent) => {
    if (closed) return
    const idNum = Number(ev.lastEventId || 0)
    if (Number.isFinite(idNum) && idNum > lastEventId) {
      lastEventId = idNum
    }
    const parsed = parseSSEData(String(ev.data ?? ''))
    if (!parsed) return
    handlers.onEvent(parsed, lastEventId)
    if (parsed.type === 'done') {
      closed = true
      es.close()
    }
  }

  es.onerror = () => {
    if (closed) return
    closed = true
    es.close()
    handlers.onError()
  }

  return {
    close: () => {
      if (!closed) {
        closed = true
        es.close()
      }
    },
    getLastEventId: () => lastEventId,
  }
}
