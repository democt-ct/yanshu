import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import rehypeKatex from 'rehype-katex'
import remarkGfm from 'remark-gfm'
import {
  AlertCircle,
  ArrowDown,
  Check,
  Copy,
  Download,
  FileText,
  Paperclip,
} from 'lucide-react'
import type { AnchorInfo, ChatMessage } from '../api/types'
import { useChatStore } from '../store/chatStore'
import { InlineCards } from './InlineCards'
import { ThinkingTimeline } from './ThinkingTimeline'

const ANCHOR_RE = /`?\[([A-Za-z0-9_-]{2,64})(?:#p(\d+))?#c(\d+)\]`?/g
const FENCED_CODE_SPLIT_RE = /(```[\s\S]*?```)/g

function preprocessCitations(markdown: string): string {
  if (!markdown) return ''
  return markdown
    .split(FENCED_CODE_SPLIT_RE)
    .map((segment, idx) => {
      // Preserve fenced code blocks untouched
      if (idx % 2 === 1) return segment
      return segment.replace(
        ANCHOR_RE,
        (_full, docRef: string, page?: string, chunk?: string) => {
          const key = page ? `${docRef}#p${page}#c${chunk}` : `${docRef}#c${chunk}`
          const label = page ? `p${page}·c${chunk}` : `c${chunk}`
          const params = new URLSearchParams({ doc: docRef, key })
          if (page) params.set('page', page)
          if (chunk !== undefined) params.set('chunk', chunk)
          return `[${label}](cite://anchor?${params.toString()})`
        }
      )
    })
    .join('')
}

function CodeBlock({
  className,
  children,
}: {
  className?: string
  children?: React.ReactNode
}) {
  const [copied, setCopied] = useState(false)
  const match = /language-([\w-]+)/.exec(className || '')
  const lang = match?.[1] || 'text'
  const codeText = String(children || '').replace(/\n$/, '')

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(codeText)
      setCopied(true)
      setTimeout(() => setCopied(false), 1600)
    } catch {
      // ignore clipboard errors
    }
  }

  return (
    <div className="my-3 rounded-[10px] border border-[#262930] bg-[#111214] text-[#f4f4f5] overflow-hidden">
      <div className="px-3.5 py-2 bg-[#1a1c20] border-b border-white/10 flex items-center justify-between text-[13px] text-[#a1a1aa]">
        <span className="font-mono">{lang}</span>
        <button
          type="button"
          onClick={() => void copy()}
          className="inline-flex items-center gap-1 hover:text-white transition-colors duration-150 cursor-pointer"
        >
          {copied ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
          <span>{copied ? '已复制' : '复制'}</span>
        </button>
      </div>
      <pre className="p-3.5 overflow-x-auto text-[13px] leading-relaxed font-mono m-0">
        <code>{codeText}</code>
      </pre>
    </div>
  )
}

function AssistantMessageCard({
  msg,
  conversationId,
  onOpenCitation,
  onOpenArtifact,
  onConfirm,
  onAsk,
}: {
  msg: ChatMessage
  conversationId: string
  onOpenCitation: (docRef: string, page?: number, chunk?: number, key?: string, fallback?: AnchorInfo) => void
  onOpenArtifact: (filename: string) => void
  onConfirm: (idx: number, allow: boolean, runId?: string, callId?: string) => void
  onAsk: (idx: number, choice: string) => void
}) {
  const [copied, setCopied] = useState(false)

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(msg.content || '')
      setCopied(true)
      setTimeout(() => setCopied(false), 1600)
    } catch {
      // ignore
    }
  }

  const markdownComponents: Components = useMemo(
    () => ({
      pre({ children }) {
        return <>{children}</>
      },
      table({ children }) {
        return (
          <div className="studio-table-wrap">
            <table>{children}</table>
          </div>
        )
      },
      code({ className, children, ...props }) {
        const rawText = String(children || '')
        const isBlock = Boolean(className) || rawText.includes('\n')
        if (isBlock) {
          return <CodeBlock className={className}>{children}</CodeBlock>
        }
        const rawCiteMatch = /^\[([^\]]+)\]\(cite:\/\/anchor\?([^)]+)\)$/.exec(rawText.trim())
        if (rawCiteMatch) {
          const label = rawCiteMatch[1]
          const qs = new URLSearchParams(rawCiteMatch[2])
          const docRef = qs.get('doc') || ''
          const pageStr = qs.get('page')
          const chunkStr = qs.get('chunk')
          const key = qs.get('key') || ''
          const page = pageStr ? Number(pageStr) : undefined
          const chunk = chunkStr !== null ? Number(chunkStr) : undefined
          const fallback = msg.anchor_map?.[key]
          return (
            <button
              type="button"
              onClick={() => onOpenCitation(docRef, page, chunk, key, fallback)}
              title={fallback?.doc_title ? `${fallback.doc_title} (${key})` : key}
              className="inline-flex items-center px-1.5 py-0.2 mx-0.5 rounded text-[12px] font-mono bg-[var(--cite-bg)] text-[var(--cite-text)] border border-[var(--cite-border)] hover:bg-[#111214] hover:text-white hover:border-[#111214] transition-[background-color,color,border-color] duration-150 align-baseline cursor-pointer"
            >
              {label}
            </button>
          )
        }
        return (
          <code className={className} {...props}>
            {children}
          </code>
        )
      },
      a({ href, children }) {
        if (href && href.startsWith('cite://anchor?')) {
          const qs = new URLSearchParams(href.slice('cite://anchor?'.length))
          const docRef = qs.get('doc') || ''
          const pageStr = qs.get('page')
          const chunkStr = qs.get('chunk')
          const key = qs.get('key') || ''
          const page = pageStr ? Number(pageStr) : undefined
          const chunk = chunkStr !== null ? Number(chunkStr) : undefined
          const fallback = msg.anchor_map?.[key]
          return (
            <button
              type="button"
              onClick={() => onOpenCitation(docRef, page, chunk, key, fallback)}
              title={fallback?.doc_title ? `${fallback.doc_title} (${key})` : key}
              className="inline-flex items-center px-1.5 py-0.2 mx-0.5 rounded text-[12px] font-mono bg-[var(--cite-bg)] text-[var(--cite-text)] border border-[var(--cite-border)] hover:bg-[#111214] hover:text-white hover:border-[#111214] transition-[background-color,color,border-color] duration-150 align-baseline cursor-pointer"
            >
              {children}
            </button>
          )
        }
        return (
          <a
            href={href}
            target="_blank"
            rel="noreferrer"
            className="text-[var(--cite-text)] underline underline-offset-2 hover:opacity-80"
          >
            {children}
          </a>
        )
      },
    }),
    [msg.anchor_map, onOpenCitation]
  )

  const processed = preprocessCitations(msg.content || '')
  const hasProcessItems = Boolean(
    (msg.timeline && msg.timeline.length > 0) ||
      (msg.thinking_segments && msg.thinking_segments.length > 0) ||
      msg.thinking ||
      (msg.tool_trace && msg.tool_trace.length > 0) ||
      (msg.prose && msg.prose.length > 0)
  )

  return (
    <div className="group py-5 border-b border-[var(--border-subtle)]/60 last:border-b-0 studio-fade-up">
      {/* Unified chronological reasoning & tool timeline (live peek while thinking, auto-collapses when done) */}
      <ThinkingTimeline
        msg={msg}
        markdownComponents={markdownComponents}
        preprocessCitations={preprocessCitations}
      />

      {/* Main Markdown body */}
      {msg.content && (
        <div className="studio-prose">
          <ReactMarkdown
            remarkPlugins={[remarkGfm]}
            rehypePlugins={[rehypeKatex]}
            urlTransform={(url) => (url.startsWith('cite://') ? url : url)}
            components={markdownComponents}
          >
            {processed}
          </ReactMarkdown>
        </div>
      )}

      {/* Live heartbeat / generation status indicator (always visible while still streaming & waiting) */}
      {msg.streaming && (Boolean(msg.statusText) || Boolean(msg.content) || !hasProcessItems) && (
        <div
          className={`${msg.content ? 'mt-3' : ''} inline-flex items-center gap-2.5 px-3 py-1.5 rounded-full bg-[var(--bg-subtle)] border border-[var(--border-subtle)] text-[13px] text-[var(--text-secondary)]`}
        >
          <span className="inline-flex items-center gap-1" aria-hidden="true">
            <span className="w-1.5 h-1.5 rounded-full bg-[#111214] studio-dot-1" />
            <span className="w-1.5 h-1.5 rounded-full bg-[#111214] studio-dot-2" />
            <span className="w-1.5 h-1.5 rounded-full bg-[#111214] studio-dot-3" />
          </span>
          <span>
            {msg.statusText || (msg.content ? '正在执行后续步骤…' : '正在整理与生成回答…')}
          </span>
        </div>
      )}

      {/* Error notice */}
      {msg.errorText && (
        <div className="mt-2.5 flex items-center gap-2 text-[12.5px] text-[var(--err-text)] bg-red-50 border border-red-200 rounded-md px-3 py-2">
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span>{msg.errorText}</span>
        </div>
      )}

      {/* Inline approval / ask_user cards (always placed below main content & error) */}
      <InlineCards
        conversationId={conversationId}
        prompts={msg.inlinePrompts}
        onConfirm={onConfirm}
        onAsk={onAsk}
      />

      {/* Artifacts generated in this turn */}
      {msg.artifacts && msg.artifacts.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-2">
          {msg.artifacts
            .filter((a) => a.filename)
            .map((a, idx) => (
              <button
                key={`${a.filename}-${idx}`}
                type="button"
                onClick={() => onOpenArtifact(a.filename)}
                className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-md border border-[var(--border-subtle)] bg-[var(--bg-surface)] hover:bg-[var(--bg-hover)] text-[12px] text-[var(--text-primary)] cursor-pointer"
              >
                <FileText className="w-3.5 h-3.5 text-[var(--text-muted)]" />
                <span>{a.filename}</span>
              </button>
            ))}
        </div>
      )}

      {/* Subtle hover action bar */}
      {!msg.streaming && msg.content && (
        <div className="mt-2.5 flex items-center gap-1 opacity-0 group-hover:opacity-100 transition-opacity duration-150 text-[13px] text-[var(--text-muted)]">
          <button
            type="button"
            onClick={() => void handleCopy()}
            className="inline-flex items-center gap-1 px-2 py-1 rounded-[6px] hover:bg-[var(--bg-subtle)] hover:text-[#111214] transition-colors duration-150 cursor-pointer"
          >
            {copied ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
            <span>{copied ? '已复制' : '复制'}</span>
          </button>
          {msg.id && !msg.id.startsWith('stream-') && (
            <a
              href={`/chat/conversations/${conversationId}/messages/${msg.id}/export?format=md`}
              className="inline-flex items-center gap-1 px-2 py-1 rounded-[6px] hover:bg-[var(--bg-subtle)] hover:text-[#111214] transition-colors duration-150"
            >
              <Download className="w-3.5 h-3.5" />
              <span>导出 Markdown</span>
            </a>
          )}
        </div>
      )}
    </div>
  )
}

export function MessageStream() {
  const { activeConversationId, sessions, setDrawer, respondConfirm, respondAsk } = useChatStore()
  const scrollContainerRef = useRef<HTMLDivElement | null>(null)
  const bottomRef = useRef<HTMLDivElement | null>(null)
  const isAtBottomRef = useRef(true)
  const prevUserMsgIdRef = useRef<string | null>(null)
  const [showScrollBottom, setShowScrollBottom] = useState(false)

  const session = activeConversationId ? sessions[activeConversationId] : undefined
  const messages = session?.messages || []
  const lastMsg = messages[messages.length - 1]
  const lastUserMsgId = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      if (messages[i].role === 'user') return messages[i].id
    }
    return null
  }, [messages])

  const scrollToBottom = useCallback((smooth: boolean) => {
    isAtBottomRef.current = true
    setShowScrollBottom(false)
    if (smooth) {
      bottomRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' })
    } else if (scrollContainerRef.current) {
      scrollContainerRef.current.scrollTop = scrollContainerRef.current.scrollHeight
    } else {
      bottomRef.current?.scrollIntoView({ behavior: 'auto', block: 'end' })
    }
  }, [])

  const handleScroll = useCallback(() => {
    const el = scrollContainerRef.current
    if (!el) return
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight <= 48
    isAtBottomRef.current = atBottom
    setShowScrollBottom(!atBottom)
  }, [])

  // Reset sticky state when switching conversation
  useEffect(() => {
    isAtBottomRef.current = true
    setShowScrollBottom(false)
    prevUserMsgIdRef.current = lastUserMsgId
    if (scrollContainerRef.current) {
      scrollContainerRef.current.scrollTop = scrollContainerRef.current.scrollHeight
    }
  }, [activeConversationId])

  // Smoothly scroll to bottom whenever user sends a new message
  useEffect(() => {
    if (lastUserMsgId && lastUserMsgId !== prevUserMsgIdRef.current) {
      prevUserMsgIdRef.current = lastUserMsgId
      scrollToBottom(true)
    }
  }, [lastUserMsgId, scrollToBottom])

  // Sticky auto-scroll during streaming: ONLY scroll if user is already at bottom
  useEffect(() => {
    if (!isAtBottomRef.current) return
    const el = scrollContainerRef.current
    if (el) {
      el.scrollTop = el.scrollHeight
    }
  }, [
    messages.length,
    lastMsg?.content?.length,
    lastMsg?.prose?.length,
    lastMsg?.tool_trace?.length,
    lastMsg?.inlinePrompts?.length,
  ])

  if (!activeConversationId || messages.length === 0) {
    return (
      <div className="flex-1 overflow-y-auto flex items-center justify-center px-6">
        <div className="max-w-lg text-center space-y-2.5">
          <h1 className="text-[20px] font-semibold tracking-tight text-[var(--text-primary)]">
            研枢文档与研究工作台
          </h1>
          <p className="text-[14px] leading-relaxed text-[var(--text-secondary)]">
            输入问题，或挂载文档开始分析。
          </p>
        </div>
      </div>
    )
  }

  return (
    <div className="flex-1 min-h-0 relative flex flex-col">
      <div
        ref={scrollContainerRef}
        onScroll={handleScroll}
        className="flex-1 overflow-y-auto"
      >
        <div className="max-w-[1040px] mx-auto px-5 sm:px-8 lg:px-10 pt-6 pb-16">
          {messages.map((msg) => {
            if (msg.role === 'user') {
              return (
                <div key={msg.id} className="py-4 flex justify-end studio-fade-up">
                  <div className="max-w-[76%] ml-auto rounded-[16px] bg-[var(--bg-subtle)] px-4 py-2.5 text-[15px] leading-[1.68] text-[#111214] whitespace-pre-wrap">
                    {msg.content}
                    {msg.attachments && msg.attachments.length > 0 && (
                      <div className="mt-2 pt-2 border-t border-[var(--border-subtle)] flex flex-wrap gap-1.5">
                        {msg.attachments.map((att, i) => (
                          <span
                            key={i}
                            className="inline-flex items-center gap-1 text-[11.5px] text-[var(--text-secondary)] bg-[var(--bg-surface)] px-2 py-0.5 rounded border border-[var(--border-subtle)]"
                          >
                            <Paperclip className="w-3 h-3" />
                            <span>{att.file_name || '附件'}</span>
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              )
            }

            return (
              <AssistantMessageCard
                key={msg.id}
                msg={msg}
                conversationId={activeConversationId}
                onOpenCitation={(docRef, page, chunk, key, fallback) =>
                  setDrawer({
                    open: true,
                    tab: 'citation',
                    docRef,
                    page,
                    chunk,
                    anchorKey: key,
                    fallback,
                  })
                }
                onOpenArtifact={(filename) =>
                  setDrawer({
                    open: true,
                    tab: 'file',
                    conversationId: activeConversationId,
                    workspaceFile: filename,
                  })
                }
                onConfirm={(idx, allow, runId, callId) =>
                  void respondConfirm(activeConversationId, idx, allow, runId, callId)
                }
                onAsk={(idx, choice) => void respondAsk(activeConversationId, idx, choice)}
              />
            )
          })}
          <div ref={bottomRef} className="h-6" />
        </div>
      </div>

      {/* Floating scroll-to-bottom button positioned cleanly above composer without overlapping text */}
      {showScrollBottom && (
        <button
          type="button"
          onClick={() => scrollToBottom(true)}
          className="absolute bottom-3 left-1/2 -translate-x-1/2 z-20 h-8 px-3.5 rounded-full border border-[var(--border-strong)] bg-white/95 backdrop-blur-sm shadow-[0_4px_14px_rgba(17,18,20,0.12)] text-[12px] font-medium text-[#111214] hover:bg-[var(--bg-subtle)] inline-flex items-center gap-1.5 transition-colors cursor-pointer"
        >
          <ArrowDown className="w-3.5 h-3.5" />
          <span>回到底部</span>
        </button>
      )}
    </div>
  )
}
