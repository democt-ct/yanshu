export type ChatMode = string

export interface ScenarioInfo {
  id: string
  label: string
  subtitle: string
  manifest_hash: string
  aliases?: string[]
  supports_web?: boolean
  default_include_web?: boolean
}

export interface ConversationItem {
  id: string
  title: string
  mode: string
  document_ids?: string[]
  created_at?: string | null
  updated_at?: string | null
}

export interface ActiveRunInfo {
  request_id: string
  conversation_id: string
  mode: string
  started_at: number
  last_seq: number
}

export interface AttachedDocument {
  id: string
  filename: string
  title: string
  file_type: string
  status: string
  is_temporary?: boolean
  chunk_count?: number
  page_count?: number
  created_at?: string | null
}

export interface ToolTraceStep {
  step: string
  call_id?: string
  idx?: number | null
  round?: number | null
  tool: string
  status: 'running' | 'ok' | 'failed' | string
  detail: string
  args_summary?: string
  raw_args?: string
  raw_output?: string
  result_preview?: string
  result_count?: number | null
  ms?: number | null
  ok?: boolean | null
}

export interface SourceItem {
  title?: string
  doc_title?: string
  document_id?: string
  page_num?: number | null
  url?: string
  citation_anchor?: string
  content?: string
}

export interface InlineConfirmPrompt {
  kind: 'confirm'
  idx: number
  tool: string
  detail: string
  argsSummary?: string
  runId?: string
  callId?: string
  resolved?: 'allowed' | 'denied'
}

export interface InlineAskPrompt {
  kind: 'ask'
  idx: number
  question: string
  options: string[]
  selected?: string
}

export type InlinePrompt = InlineConfirmPrompt | InlineAskPrompt

export interface AnchorInfo {
  doc_title?: string
  document_id?: string
  page_num?: number | null
  version?: string | null
  block_type?: string
  content?: string
}

export interface ThinkingSegment {
  round: number
  text: string
  ms?: number | null
}

export type ProcessTimelineItem =
  | {
      kind: 'think'
      id: string
      round: number
      text: string
      startedAt?: number
      ms?: number | null
      done?: boolean
    }
  | {
      kind: 'tool'
      id: string
      stepKey: string
      callId?: string
      round?: number | null
    }
  | {
      kind: 'prose'
      id: string
      text: string
    }

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant'
  content: string
  thinking?: string
  thinking_ms?: number | null
  thinking_segments?: ThinkingSegment[]
  prose?: string[]
  timeline?: ProcessTimelineItem[]
  tool_trace: ToolTraceStep[]
  sources: SourceItem[]
  attachments?: Array<{ document_id?: string; file_name?: string; file_type?: string }>
  request_id?: string | null
  agentlens_trace_id?: string | null
  anchor_map?: Record<string, AnchorInfo>
  created_at?: string | null
  streaming?: boolean
  statusText?: string
  errorText?: string
  inlinePrompts?: InlinePrompt[]
  artifacts?: Array<{ filename: string; url?: string; size_bytes?: number }>
}

export interface DocumentExcerptChunk {
  chunk_index: number
  page: number | null
  content: string
}

export interface DocumentExcerptResponse {
  document: {
    id: string
    filename: string
    title: string
    file_type: string
  }
  target: DocumentExcerptChunk | null
  before: DocumentExcerptChunk[]
  after: DocumentExcerptChunk[]
}

export interface WorkspaceFileItem {
  name: string
  size?: number
  ext?: string
  is_image?: boolean
}

export type DrawerState =
  | { open: false }
  | {
      open: true
      tab: 'citation'
      docRef: string
      page?: number
      chunk?: number
      anchorKey?: string
      fallback?: AnchorInfo
    }
  | {
      open: true
      tab: 'file'
      conversationId: string
      docId?: string
      filename?: string
      workspaceFile?: string
    }
  | {
      open: true
      tab: 'trace'
      traceId: string
    }
