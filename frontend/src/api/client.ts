import type {
  ActiveRunInfo,
  AttachedDocument,
  ChatMessage,
  ConversationItem,
  DocumentExcerptResponse,
  ScenarioInfo,
  WorkspaceFileItem,
} from './types'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function apiFetch<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, {
    credentials: 'same-origin',
    ...init,
    headers: {
      ...(init?.body instanceof FormData ? {} : { 'Content-Type': 'application/json' }),
      ...(init?.headers || {}),
    },
  })

  if (resp.status === 401) {
    window.location.href = '/auth/login'
    throw new ApiError(401, '未登录')
  }
  if (!resp.ok) {
    let detail = `请求失败 (${resp.status})`
    try {
      const data = await resp.json()
      if (data?.detail) detail = String(data.detail)
    } catch {
      // ignore non-json error body
    }
    throw new ApiError(resp.status, detail)
  }
  if (resp.status === 204) {
    return undefined as T
  }
  return (await resp.json()) as T
}

export interface CurrentUserInfo {
  id: string
  username: string
  email: string
  role: string
}

export async function getCurrentUser(): Promise<CurrentUserInfo> {
  return apiFetch('/api/v2/me')
}

export async function listScenarios(): Promise<{
  scenarios: ScenarioInfo[]
}> {
  return apiFetch('/api/v2/scenarios')
}

export async function listConversations(q?: string): Promise<{
  conversations: ConversationItem[]
  active_runs: ActiveRunInfo[]
}> {
  const params = new URLSearchParams()
  if (q && q.trim()) params.set('q', q.trim())
  const qs = params.toString()
  return apiFetch(`/api/v2/conversations${qs ? `?${qs}` : ''}`)
}

export async function createConversation(payload?: {
  title?: string
  mode?: string
  document_ids?: string[]
}): Promise<ConversationItem> {
  return apiFetch('/api/v2/conversations', {
    method: 'POST',
    body: JSON.stringify(payload || { mode: 'general_agent' }),
  })
}

export async function updateConversation(
  id: string,
  payload: { title?: string; mode?: string; document_ids?: string[] }
): Promise<ConversationItem> {
  return apiFetch(`/api/v2/conversations/${id}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  })
}

export async function deleteConversation(id: string): Promise<{ deleted: boolean; id: string }> {
  return apiFetch(`/api/v2/conversations/${id}`, { method: 'DELETE' })
}

export async function getConversationDetail(id: string): Promise<{
  conversation: ConversationItem
  messages: ChatMessage[]
  attached_documents: AttachedDocument[]
  active_run: { request_id: string; mode: string; started_at: number; last_seq: number } | null
}> {
  return apiFetch(`/api/v2/conversations/${id}`)
}

export async function listActiveRuns(): Promise<{
  runs: ActiveRunInfo[]
  max_concurrent: number
}> {
  return apiFetch('/chat/conversations/active-runs')
}

export async function listDocuments(q?: string, limit = 50): Promise<{
  documents: AttachedDocument[]
}> {
  const params = new URLSearchParams({ limit: String(limit) })
  if (q && q.trim()) params.set('q', q.trim())
  return apiFetch(`/api/v2/documents?${params.toString()}`)
}

export async function getDocumentExcerpt(
  docRef: string,
  opts?: { page?: number; chunk?: number }
): Promise<DocumentExcerptResponse> {
  const params = new URLSearchParams()
  if (opts?.page !== undefined) params.set('page', String(opts.page))
  if (opts?.chunk !== undefined) params.set('chunk', String(opts.chunk))
  const qs = params.toString()
  return apiFetch(`/api/v2/documents/${encodeURIComponent(docRef)}/excerpt${qs ? `?${qs}` : ''}`)
}

export async function uploadConversationFile(
  conversationId: string,
  file: File
): Promise<{ document_id: string; file_name: string; status: string }> {
  const form = new FormData()
  form.append('file', file)
  return apiFetch(`/chat/conversations/${conversationId}/upload`, {
    method: 'POST',
    body: form,
  })
}

export async function stopGeneration(conversationId: string, requestId: string): Promise<void> {
  const params = new URLSearchParams({ request_id: requestId })
  await apiFetch(`/chat/conversations/${conversationId}/stop?${params.toString()}`, {
    method: 'POST',
  })
}

export async function submitConfirmDecision(
  conversationId: string,
  requestId: string,
  seq: number,
  allow: boolean
): Promise<void> {
  const params = new URLSearchParams({
    request_id: requestId,
    seq: String(seq),
    allow: allow ? 'true' : 'false',
  })
  await apiFetch(`/chat/conversations/${conversationId}/confirm?${params.toString()}`, {
    method: 'POST',
  })
}

export async function submitRunApproval(
  runId: string,
  callId: string,
  decision: 'approve' | 'reject',
  reason?: string
): Promise<unknown> {
  return apiFetch(`/agent/runs/${encodeURIComponent(runId)}/approve`, {
    method: 'POST',
    body: JSON.stringify({ call_id: callId, decision, reason }),
  })
}

export async function submitAskChoice(
  conversationId: string,
  requestId: string,
  seq: number,
  choice: string
): Promise<void> {
  const params = new URLSearchParams({
    request_id: requestId,
    seq: String(seq),
    choice,
  })
  await apiFetch(`/chat/conversations/${conversationId}/ask?${params.toString()}`, {
    method: 'POST',
  })
}

export async function listWorkspaceFiles(
  conversationId: string
): Promise<{ files?: WorkspaceFileItem[]; items?: WorkspaceFileItem[] }> {
  return apiFetch(`/chat/conversations/${conversationId}/workspace-files`)
}

export async function readWorkspaceFile(
  conversationId: string,
  name: string
): Promise<{
  ok?: boolean
  name?: string
  kind?: string
  content?: string
  data_url?: string
  mime?: string
  error?: string
}> {
  const params = new URLSearchParams({ name })
  return apiFetch(`/chat/conversations/${conversationId}/workspace-file?${params.toString()}`)
}
