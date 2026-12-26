import { create } from 'zustand'
import {
  createConversation,
  deleteConversation,
  getConversationDetail,
  listActiveRuns,
  listConversations,
  listScenarios,
  stopGeneration,
  submitAskChoice,
  submitConfirmDecision,
  submitRunApproval,
  updateConversation,
  uploadConversationFile,
} from '../api/client'
import { openChatStream, type ParsedSSEEvent, type StreamConnection } from '../api/sse'
import type {
  ActiveRunInfo,
  AttachedDocument,
  ChatMessage,
  ChatMode,
  ConversationItem,
  DrawerState,
  ProcessTimelineItem,
  ScenarioInfo,
  ToolTraceStep,
} from '../api/types'

export interface SessionState {
  messages: ChatMessage[]
  attachedDocs: AttachedDocument[]
  draft: string
  mode: ChatMode
  includeWeb: boolean
  isStreaming: boolean
  activeRequestId: string | null
  lastEventId: number
  agentlensTraceId: string | null
  loaded: boolean
}

function emptySession(mode: ChatMode = 'general_agent'): SessionState {
  return {
    messages: [],
    attachedDocs: [],
    draft: '',
    mode,
    includeWeb: false,
    isStreaming: false,
    activeRequestId: null,
    lastEventId: 0,
    agentlensTraceId: null,
    loaded: false,
  }
}

function resolveScenarioMode(raw: string | undefined, scenarios: ScenarioInfo[]): ChatMode {
  const cleaned = (raw || '').trim().toLowerCase()
  if (cleaned) {
    const exact = scenarios.find((s) => s.id.toLowerCase() === cleaned)
    if (exact) return exact.id
    const aliased = scenarios.find((s) =>
      (s.aliases || []).some((a) => a.toLowerCase() === cleaned)
    )
    if (aliased) return aliased.id
    if (cleaned === 'deep_research') {
      const general = scenarios.find((s) => s.id === 'general_agent')
      if (general) return general.id
    }
    return raw!.trim()
  }
  return scenarios[0]?.id || 'general_agent'
}

// Active EventSource belongs outside serializable store state; switching conversations
// silently closes the subscription WITHOUT calling /stop.
let currentStream: { conversationId: string; conn: StreamConnection } | null = null

function closeCurrentSubscription(): void {
  if (currentStream) {
    currentStream.conn.close()
    currentStream = null
  }
}

function genRequestId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `req-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

function sealActiveThinking(
  timeline: ProcessTimelineItem[] | undefined,
  now: number
): ProcessTimelineItem[] {
  if (!timeline || timeline.length === 0) return []
  let changed = false
  const next = timeline.map((item) => {
    if (item.kind === 'think' && !item.done) {
      changed = true
      const elapsed = item.startedAt ? Math.max(1, now - item.startedAt) : item.ms ?? null
      return { ...item, done: true, ms: elapsed }
    }
    return item
  })
  return changed ? next : timeline
}

interface ChatStore {
  scenarios: ScenarioInfo[]
  conversations: ConversationItem[]
  activeConversationId: string | null
  sessions: Record<string, SessionState>
  runningMap: Record<string, ActiveRunInfo>
  sidebarOpen: boolean
  searchQuery: string
  drawer: DrawerState
  loadingList: boolean

  init: () => Promise<void>
  loadScenarios: () => Promise<void>
  refreshConversations: (q?: string) => Promise<void>
  pollActiveRuns: () => Promise<void>
  setSearchQuery: (q: string) => void
  toggleSidebar: () => void
  setDrawer: (drawer: DrawerState) => void
  closeDrawer: () => void

  selectConversation: (id: string) => Promise<void>
  newConversation: (mode?: ChatMode) => Promise<string>
  renameConversation: (id: string, title: string) => Promise<void>
  removeConversation: (id: string) => Promise<void>

  setDraft: (cid: string, text: string) => void
  setMode: (cid: string, mode: ChatMode) => Promise<void>
  switchScenario: (scenarioId: ChatMode) => Promise<void>
  toggleIncludeWeb: (cid: string) => void

  attachDocument: (cid: string, doc: AttachedDocument) => Promise<void>
  detachDocument: (cid: string, docId: string) => Promise<void>
  uploadFile: (cid: string, file: File) => Promise<void>

  sendMessage: (text?: string) => Promise<void>
  stopCurrent: () => Promise<void>
  respondConfirm: (cid: string, idx: number, allow: boolean, runId?: string, callId?: string) => Promise<void>
  respondAsk: (cid: string, idx: number, choice: string) => Promise<void>
}

export const useChatStore = create<ChatStore>((set, get) => {
  function patchSession(cid: string, updater: (prev: SessionState) => SessionState) {
    set((state) => {
      const prev = state.sessions[cid] || emptySession()
      return {
        sessions: {
          ...state.sessions,
          [cid]: updater(prev),
        },
      }
    })
  }

  function upsertStreamingAssistant(
    cid: string,
    requestId: string,
    updater: (msg: ChatMessage) => ChatMessage
  ) {
    patchSession(cid, (sess) => {
      const msgs = [...sess.messages]
      const last = msgs[msgs.length - 1]
      if (last && last.role === 'assistant' && last.streaming) {
        msgs[msgs.length - 1] = updater({ ...last })
      } else if (last && last.role === 'assistant' && last.request_id === requestId) {
        // 续流重放时原地复用后端写入的「执行中」占位消息，避免产生两条重复气泡
        const isPlaceholder = (last.content || '').trim().startsWith('（执行中')
        const base: ChatMessage = isPlaceholder
          ? {
              ...last,
              content: '',
              thinking: '',
              thinking_ms: null,
              thinking_segments: [],
              prose: [],
              timeline: [],
              tool_trace: [],
              streaming: true,
              inlinePrompts: [],
            }
          : { ...last, streaming: true }
        msgs[msgs.length - 1] = updater(base)
      } else {
        const fresh: ChatMessage = {
          id: `stream-${requestId}`,
          role: 'assistant',
          content: '',
          thinking: '',
          thinking_ms: null,
          thinking_segments: [],
          prose: [],
          timeline: [],
          tool_trace: [],
          sources: [],
          request_id: requestId,
          streaming: true,
          inlinePrompts: [],
        }
        msgs.push(updater(fresh))
      }
      return { ...sess, messages: msgs }
    })
  }

  function handleSSEEvent(cid: string, requestId: string, ev: ParsedSSEEvent, eventId: number) {
    if (eventId > 0) {
      patchSession(cid, (s) => ({ ...s, lastEventId: Math.max(s.lastEventId, eventId) }))
    }

    switch (ev.type) {
      case 'start':
        upsertStreamingAssistant(cid, requestId, (m) => m)
        break
      case 'status':
        upsertStreamingAssistant(cid, requestId, (m) => ({ ...m, statusText: ev.text }))
        break
      case 'think':
        upsertStreamingAssistant(cid, requestId, (m) => {
          const now = Date.now()
          const round = ev.round || 1
          const timeline = [...(m.timeline || [])]
          const last = timeline[timeline.length - 1]
          let joinedThinking = m.thinking || ''

          if (last && last.kind === 'think' && !last.done && last.round === round) {
            const startedAt = last.startedAt || now
            timeline[timeline.length - 1] = {
              ...last,
              text: last.text + ev.delta,
              ms: Math.max(1, now - startedAt),
            }
            joinedThinking += ev.delta
          } else {
            const sealed = sealActiveThinking(timeline, now)
            sealed.push({
              kind: 'think',
              id: `think-${sealed.length}-${round}`,
              round,
              text: ev.delta,
              startedAt: now,
              ms: 0,
              done: false,
            })
            timeline.length = 0
            timeline.push(...sealed)
            joinedThinking = joinedThinking ? `${joinedThinking}\n\n${ev.delta}` : ev.delta
          }

          return {
            ...m,
            thinking: joinedThinking,
            timeline,
          }
        })
        break
      case 'prose':
        upsertStreamingAssistant(cid, requestId, (m) => {
          const now = Date.now()
          const timeline = [...sealActiveThinking(m.timeline, now)]
          timeline.push({
            kind: 'prose',
            id: `prose-${timeline.length}`,
            text: ev.text,
          })
          return {
            ...m,
            prose: [...(m.prose || []), ev.text],
            timeline,
          }
        })
        break
      case 'token':
        upsertStreamingAssistant(cid, requestId, (m) => {
          const now = Date.now()
          const timeline = sealActiveThinking(m.timeline, now)
          return {
            ...m,
            statusText: undefined,
            timeline,
            content: m.content + ev.delta,
          }
        })
        break
      case 'clarify':
        upsertStreamingAssistant(cid, requestId, (m) => ({
          ...m,
          content: m.content ? `${m.content}\n\n${ev.text}` : ev.text,
        }))
        break
      case 'tool':
        upsertStreamingAssistant(cid, requestId, (m) => {
          const now = Date.now()
          const list: ToolTraceStep[] = [...m.tool_trace]
          const existingIdx = list.findIndex((t) =>
            Boolean(t.call_id && ev.step.call_id && t.call_id === ev.step.call_id)
          )
          const matchIdx =
            existingIdx >= 0
              ? existingIdx
              : list.findIndex((t) => t.step === ev.step.step)
          if (matchIdx >= 0) {
            const prev = list[matchIdx]
            list[matchIdx] = {
              ...prev,
              ...ev.step,
              args_summary: ev.step.args_summary || prev.args_summary,
              raw_args: ev.step.raw_args || prev.raw_args,
            }
          } else {
            list.push(ev.step)
          }

          const timeline = [...sealActiveThinking(m.timeline, now)]
          const hasToolEntry = timeline.some(
            (item) =>
              item.kind === 'tool' &&
              ((ev.step.call_id && item.callId === ev.step.call_id) ||
                (!ev.step.call_id && item.stepKey === ev.step.step))
          )
          if (!hasToolEntry) {
            timeline.push({
              kind: 'tool',
              id: `tool-${ev.step.call_id || ev.step.step}-${timeline.length}`,
              stepKey: ev.step.step,
              callId: ev.step.call_id,
              round: ev.step.round ?? null,
            })
          }

          return { ...m, tool_trace: list, timeline }
        })
        break
      case 'confirm':
        upsertStreamingAssistant(cid, requestId, (m) => {
          const prompts = [...(m.inlinePrompts || [])]
          if (!prompts.some((p) => p.kind === 'confirm' && p.idx === ev.idx)) {
            prompts.push({
              kind: 'confirm',
              idx: ev.idx,
              tool: ev.tool,
              detail: ev.detail,
              argsSummary: ev.argsSummary,
            })
          }
          return { ...m, inlinePrompts: prompts }
        })
        break
      case 'confirm_done':
        upsertStreamingAssistant(cid, requestId, (m) => ({
          ...m,
          inlinePrompts: (m.inlinePrompts || []).map((p) =>
            p.kind === 'confirm' && p.idx === ev.idx
              ? { ...p, resolved: ev.allowed ? 'allowed' : 'denied' }
              : p
          ),
        }))
        break
      case 'ask':
        upsertStreamingAssistant(cid, requestId, (m) => {
          const prompts = [...(m.inlinePrompts || [])]
          if (!prompts.some((p) => p.kind === 'ask' && p.idx === ev.idx)) {
            prompts.push({
              kind: 'ask',
              idx: ev.idx,
              question: ev.question,
              options: ev.options,
            })
          }
          return { ...m, inlinePrompts: prompts }
        })
        break
      case 'ask_done':
        upsertStreamingAssistant(cid, requestId, (m) => ({
          ...m,
          inlinePrompts: (m.inlinePrompts || []).filter(
            (p) => !(p.kind === 'ask' && p.idx === ev.idx && !p.selected)
          ),
        }))
        break
      case 'citations':
        upsertStreamingAssistant(cid, requestId, (m) => ({
          ...m,
          sources: ev.sources,
        }))
        break
      case 'artifacts':
        upsertStreamingAssistant(cid, requestId, (m) => ({
          ...m,
          artifacts: ev.items,
        }))
        break
      case 'msg_id':
        upsertStreamingAssistant(cid, requestId, (m) => ({
          ...m,
          id: ev.messageId,
        }))
        break
      case 'run': {
        const traceId = ev.payload?.agentlens_trace_id
        if (typeof traceId === 'string' && traceId) {
          patchSession(cid, (s) => ({ ...s, agentlensTraceId: traceId }))
          upsertStreamingAssistant(cid, requestId, (m) => ({
            ...m,
            agentlens_trace_id: traceId,
          }))
        }
        break
      }
      case 'error':
        upsertStreamingAssistant(cid, requestId, (m) => ({
          ...m,
          errorText: ev.message,
          streaming: false,
          statusText: undefined,
          timeline: sealActiveThinking(m.timeline, Date.now()),
        }))
        break
      case 'done': {
        upsertStreamingAssistant(cid, requestId, (m) => ({
          ...m,
          streaming: false,
          statusText: undefined,
          timeline: sealActiveThinking(m.timeline, Date.now()),
          tool_trace: m.tool_trace.map((t) =>
            t.status === 'running'
              ? { ...t, status: t.ok === false ? 'failed' : 'ok' }
              : t
          ),
        }))
        patchSession(cid, (s) => ({
          ...s,
          isStreaming: false,
          activeRequestId: null,
        }))
        if (currentStream?.conversationId === cid) {
          currentStream = null
        }
        // Sync persisted metadata (message_id, anchor_map, title) & active runs
        void get().pollActiveRuns()
        void get().refreshConversations(get().searchQuery)
        void getConversationDetail(cid)
          .then((detail) => {
            patchSession(cid, (s) => {
              if (s.isStreaming) return s
              const latestTrace =
                [...detail.messages].reverse().find((m) => m.agentlens_trace_id)?.agentlens_trace_id ||
                s.agentlensTraceId
              return {
                ...s,
                messages: detail.messages,
                attachedDocs: detail.attached_documents,
                agentlensTraceId: latestTrace,
                loaded: true,
              }
            })
          })
          .catch(() => {})
        break
      }
    }
  }

  function attachStream(cid: string, requestId: string, url: string) {
    closeCurrentSubscription()
    patchSession(cid, (s) => ({
      ...s,
      isStreaming: true,
      activeRequestId: requestId,
    }))
    const conn = openChatStream(url, {
      onEvent: (ev, id) => handleSSEEvent(cid, requestId, ev, id),
      onError: () => {
        if (currentStream?.conversationId === cid) {
          currentStream = null
        }
        patchSession(cid, (s) => ({
          ...s,
          isStreaming: false,
        }))
        void get().pollActiveRuns()
      },
    })
    currentStream = { conversationId: cid, conn }
  }

  return {
    scenarios: [],
    conversations: [],
    activeConversationId: null,
    sessions: {},
    runningMap: {},
    sidebarOpen: typeof window !== 'undefined' ? window.innerWidth >= 768 : true,
    searchQuery: '',
    drawer: { open: false },
    loadingList: false,

    loadScenarios: async () => {
      try {
        const res = await listScenarios()
        if (Array.isArray(res.scenarios) && res.scenarios.length > 0) {
          set({ scenarios: res.scenarios })
        }
      } catch {
        // 保持当前场景列表或默认兜底
      }
    },

    init: async () => {
      await Promise.all([get().loadScenarios(), get().refreshConversations()])
      const convs = get().conversations
      if (convs.length > 0) {
        await get().selectConversation(convs[0].id)
      }
    },

    refreshConversations: async (q?: string) => {
      set({ loadingList: true })
      try {
        const res = await listConversations(q)
        const runningMap: Record<string, ActiveRunInfo> = {}
        for (const r of res.active_runs || []) {
          runningMap[r.conversation_id] = r
        }
        set({ conversations: res.conversations, runningMap, loadingList: false })
      } catch {
        set({ loadingList: false })
      }
    },

    pollActiveRuns: async () => {
      try {
        const res = await listActiveRuns()
        const runningMap: Record<string, ActiveRunInfo> = {}
        for (const r of res.runs || []) {
          runningMap[r.conversation_id] = r
        }
        set({ runningMap })
      } catch {
        // silent background poll
      }
    },

    setSearchQuery: (q: string) => {
      set({ searchQuery: q })
      void get().refreshConversations(q)
    },

    toggleSidebar: () => set((s) => ({ sidebarOpen: !s.sidebarOpen })),
    setDrawer: (drawer) =>
      set((s) => ({
        drawer,
        // 在常规笔记本宽屏（<1480px）打开右侧抽屉时自动收起左会话栏，避免挤压主对话区
        sidebarOpen:
          drawer.open && typeof window !== 'undefined' && window.innerWidth < 1480
            ? false
            : s.sidebarOpen,
      })),
    closeDrawer: () => set({ drawer: { open: false } }),

    selectConversation: async (id: string) => {
      if (get().activeConversationId === id && get().sessions[id]?.loaded) {
        return
      }
      // Critical: silently detach old EventSource without calling /stop!
      closeCurrentSubscription()
      set({ activeConversationId: id })

      const detail = await getConversationDetail(id)
      const latestTrace =
        [...detail.messages].reverse().find((m) => m.agentlens_trace_id)?.agentlens_trace_id || null

      patchSession(id, (prev) => ({
        ...prev,
        messages: detail.messages,
        attachedDocs: detail.attached_documents,
        mode: resolveScenarioMode(detail.conversation.mode, get().scenarios),
        includeWeb: prev.includeWeb,
        agentlensTraceId: latestTrace,
        loaded: true,
        isStreaming: Boolean(detail.active_run),
        activeRequestId: detail.active_run?.request_id || null,
      }))

      // If target conversation is still running in background, reconnect via /stream/resume
      const activeRun = detail.active_run || get().runningMap[id]
      if (activeRun && activeRun.request_id) {
        const lastId = get().sessions[id]?.lastEventId || 0
        const params = new URLSearchParams({
          request_id: activeRun.request_id,
          last_event_id: String(lastId),
        })
        attachStream(
          id,
          activeRun.request_id,
          `/chat/conversations/${id}/stream/resume?${params.toString()}`
        )
      }
    },

    newConversation: async (mode?: ChatMode) => {
      closeCurrentSubscription()
      const targetMode = mode || get().scenarios[0]?.id || 'general_agent'
      const conv = await createConversation({ mode: targetMode })
      set((s) => ({
        conversations: [conv, ...s.conversations],
        activeConversationId: conv.id,
        sessions: {
          ...s.sessions,
          [conv.id]: {
            ...emptySession(resolveScenarioMode(conv.mode, get().scenarios)),
            loaded: true,
          },
        },
        drawer: { open: false },
      }))
      return conv.id
    },

    renameConversation: async (id: string, title: string) => {
      const cleaned = title.trim()
      if (!cleaned) return
      const updated = await updateConversation(id, { title: cleaned })
      set((s) => ({
        conversations: s.conversations.map((c) => (c.id === id ? updated : c)),
      }))
    },

    removeConversation: async (id: string) => {
      if (currentStream?.conversationId === id) {
        closeCurrentSubscription()
      }
      await deleteConversation(id)
      const nextList = get().conversations.filter((c) => c.id !== id)
      const nextSessions = { ...get().sessions }
      delete nextSessions[id]
      const nextActive =
        get().activeConversationId === id ? nextList[0]?.id || null : get().activeConversationId
      set({
        conversations: nextList,
        sessions: nextSessions,
        activeConversationId: nextActive,
      })
      if (nextActive && !nextSessions[nextActive]?.loaded) {
        await get().selectConversation(nextActive)
      }
    },

    setDraft: (cid, text) => patchSession(cid, (s) => ({ ...s, draft: text })),

    setMode: async (cid, mode) => {
      patchSession(cid, (s) => ({ ...s, mode }))
      try {
        const updated = await updateConversation(cid, { mode })
        set((s) => ({
          conversations: s.conversations.map((c) => (c.id === cid ? updated : c)),
        }))
      } catch {
        // ignore transient mode save failure
      }
    },

    switchScenario: async (scenarioId) => {
      const activeId = get().activeConversationId
      if (!activeId) {
        await get().newConversation(scenarioId)
        return
      }
      const sess = get().sessions[activeId]
      if (sess && sess.messages.length === 0 && !sess.isStreaming) {
        if (sess.mode !== scenarioId) {
          await get().setMode(activeId, scenarioId)
        }
        return
      }
      // 当前会话已有消息或正在后台运行时，自动新建该场景的对话（原会话与后台流保持不变）
      await get().newConversation(scenarioId)
    },

    toggleIncludeWeb: (cid) =>
      patchSession(cid, (s) => ({ ...s, includeWeb: !s.includeWeb })),

    attachDocument: async (cid, doc) => {
      const prev = get().sessions[cid]?.attachedDocs || []
      if (prev.some((d) => d.id === doc.id)) return
      const nextDocs = [...prev, doc]
      patchSession(cid, (s) => ({ ...s, attachedDocs: nextDocs }))
      await updateConversation(cid, { document_ids: nextDocs.map((d) => d.id) })
    },

    detachDocument: async (cid, docId) => {
      const prev = get().sessions[cid]?.attachedDocs || []
      const nextDocs = prev.filter((d) => d.id !== docId)
      patchSession(cid, (s) => ({ ...s, attachedDocs: nextDocs }))
      await updateConversation(cid, { document_ids: nextDocs.map((d) => d.id) })
    },

    uploadFile: async (cid, file) => {
      const res = await uploadConversationFile(cid, file)
      const doc: AttachedDocument = {
        id: res.document_id,
        filename: res.file_name,
        title: res.file_name,
        file_type: res.file_name.split('.').pop()?.toLowerCase() || 'file',
        status: res.status,
        is_temporary: true,
      }
      patchSession(cid, (s) => ({
        ...s,
        attachedDocs: s.attachedDocs.some((d) => d.id === doc.id)
          ? s.attachedDocs
          : [...s.attachedDocs, doc],
      }))
    },

    sendMessage: async (explicitText?: string) => {
      let cid = get().activeConversationId
      if (!cid) {
        cid = await get().newConversation(get().scenarios[0]?.id || 'general_agent')
      }
      const sess = get().sessions[cid] || emptySession()
      const text = (explicitText ?? sess.draft).trim()
      if (!text || sess.isStreaming) return

      const requestId = genRequestId()
      const userMsg: ChatMessage = {
        id: `user-${requestId}`,
        role: 'user',
        content: text,
        tool_trace: [],
        sources: [],
        created_at: new Date().toISOString(),
      }
      patchSession(cid, (s) => ({
        ...s,
        draft: '',
        lastEventId: 0,
        messages: [...s.messages, userMsg],
      }))

      const params = new URLSearchParams({
        query: text,
        include_web: sess.includeWeb ? 'true' : 'false',
        rewrite_query: 'false',
        request_id: requestId,
        skip_user_message: 'false',
        mode: sess.mode,
        trace: 'true',
      })
      for (const d of sess.attachedDocs) {
        params.append('document_ids', d.id)
      }

      set((s) => ({
        runningMap: {
          ...s.runningMap,
          [cid!]: {
            request_id: requestId,
            conversation_id: cid!,
            mode: sess.mode,
            started_at: Date.now() / 1000,
            last_seq: 0,
          },
        },
      }))

      attachStream(cid, requestId, `/chat/conversations/${cid}/stream?${params.toString()}`)
    },

    stopCurrent: async () => {
      const cid = get().activeConversationId
      if (!cid) return
      const sess = get().sessions[cid]
      const reqId = sess?.activeRequestId || get().runningMap[cid]?.request_id
      if (reqId) {
        try {
          await stopGeneration(cid, reqId)
        } catch {
          // ignore if already finished
        }
      }
      closeCurrentSubscription()
      patchSession(cid, (s) => ({
        ...s,
        isStreaming: false,
        activeRequestId: null,
        messages: s.messages.map((m) => (m.streaming ? { ...m, streaming: false } : m)),
      }))
      void get().pollActiveRuns()
    },

    respondConfirm: async (cid, idx, allow, runId, callId) => {
      const reqId = get().sessions[cid]?.activeRequestId || get().runningMap[cid]?.request_id
      if (runId && callId) {
        await submitRunApproval(runId, callId, allow ? 'approve' : 'reject')
      } else if (reqId) {
        await submitConfirmDecision(cid, reqId, idx, allow)
      }
      patchSession(cid, (s) => ({
        ...s,
        messages: s.messages.map((m) => ({
          ...m,
          inlinePrompts: (m.inlinePrompts || []).map((p) =>
            p.kind === 'confirm' && p.idx === idx
              ? { ...p, resolved: allow ? 'allowed' : 'denied' }
              : p
          ),
        })),
      }))
    },

    respondAsk: async (cid, idx, choice) => {
      const reqId = get().sessions[cid]?.activeRequestId || get().runningMap[cid]?.request_id
      if (!reqId) return
      await submitAskChoice(cid, reqId, idx, choice)
      patchSession(cid, (s) => ({
        ...s,
        messages: s.messages.map((m) => ({
          ...m,
          inlinePrompts: (m.inlinePrompts || []).map((p) =>
            p.kind === 'ask' && p.idx === idx ? { ...p, selected: choice } : p
          ),
        })),
      }))
    },
  }
})
