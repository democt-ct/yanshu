import { useEffect, useMemo, useRef, useState } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import rehypeKatex from 'rehype-katex'
import remarkGfm from 'remark-gfm'
import {
  Brain,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  Loader2,
  Terminal,
  XCircle,
} from 'lucide-react'
import type { ChatMessage, ProcessTimelineItem, ToolTraceStep } from '../api/types'

function formatPayload(raw?: string): string {
  if (!raw) return ''
  const trimmed = raw.trim()
  if (!trimmed) return ''
  try {
    return JSON.stringify(JSON.parse(trimmed), null, 2)
  } catch {
    return trimmed
  }
}

function formatDuration(ms?: number | null): string {
  if (typeof ms !== 'number' || ms <= 0) return ''
  if (ms < 1000) return `${ms}ms`
  return `${(ms / 1000).toFixed(1)}s`
}

function buildHistoricalTimeline(msg: ChatMessage): ProcessTimelineItem[] {
  const segments =
    msg.thinking_segments && msg.thinking_segments.length > 0
      ? msg.thinking_segments
      : msg.thinking && msg.thinking.trim()
        ? [{ round: 1, text: msg.thinking.trim(), ms: msg.thinking_ms ?? null }]
        : []

  const tools = msg.tool_trace || []
  const entries: Array<{ sortRound: number; sortOrder: number; item: ProcessTimelineItem }> = []

  segments.forEach((seg, i) => {
    if (!seg.text || !seg.text.trim()) return
    entries.push({
      sortRound: seg.round || i + 1,
      sortOrder: 0,
      item: {
        kind: 'think',
        id: `hist-think-${i}`,
        round: seg.round || i + 1,
        text: seg.text,
        ms: seg.ms ?? null,
        done: true,
      },
    })
  })

  tools.forEach((t, i) => {
    entries.push({
      sortRound: t.round || 1,
      sortOrder: 10 + i,
      item: {
        kind: 'tool',
        id: `hist-tool-${t.call_id || t.step}-${i}`,
        stepKey: t.step,
        callId: t.call_id,
        round: t.round ?? null,
      },
    })
  })

  entries.sort((a, b) => a.sortRound - b.sortRound || a.sortOrder - b.sortOrder)

  const timeline = entries.map((e) => e.item)
  if (msg.prose && msg.prose.length > 0) {
    msg.prose.forEach((p, i) => {
      if (p && p.trim()) {
        timeline.push({ kind: 'prose', id: `hist-prose-${i}`, text: p })
      }
    })
  }
  return timeline
}

interface ThinkingPeekBoxProps {
  text: string
  active: boolean
}

function ThinkingPeekBox({ text, active }: ThinkingPeekBoxProps) {
  const boxRef = useRef<HTMLDivElement | null>(null)
  const stickRef = useRef(true)

  const onScroll = () => {
    const el = boxRef.current
    if (!el) return
    stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 24
  }

  useEffect(() => {
    if (!active) return
    const el = boxRef.current
    if (el && stickRef.current) {
      el.scrollTop = el.scrollHeight
    }
  }, [text, active])

  return (
    <div
      ref={boxRef}
      onScroll={onScroll}
      className={`text-[13px] leading-[1.68] text-[var(--text-secondary)] whitespace-pre-wrap break-words overflow-y-auto pr-1 ${
        active
          ? 'max-h-[144px] studio-think-peek'
          : 'max-h-[260px]'
      }`}
    >
      {text}
      {active && (
        <span
          className="inline-block w-[6px] h-[14px] ml-1 align-middle rounded-[1px] bg-[#111214]/70 animate-pulse"
          aria-hidden="true"
        />
      )}
    </div>
  )
}

interface ThinkingTimelineProps {
  msg: ChatMessage
  markdownComponents: Components
  preprocessCitations: (markdown: string) => string
}

export function ThinkingTimeline({
  msg,
  markdownComponents,
  preprocessCitations,
}: ThinkingTimelineProps) {
  const [manualOpen, setManualOpen] = useState<boolean | null>(null)
  const [openToolKeys, setOpenToolKeys] = useState<Record<string, boolean>>({})
  const [copiedKey, setCopiedKey] = useState<string | null>(null)
  const [nowTick, setNowTick] = useState(() => Date.now())

  const items = useMemo(() => {
    if (msg.timeline && msg.timeline.length > 0) return msg.timeline
    return buildHistoricalTimeline(msg)
  }, [msg])

  const toolMap = useMemo(() => {
    const byCallId = new Map<string, ToolTraceStep>()
    const byStep = new Map<string, ToolTraceStep>()
    for (const step of msg.tool_trace || []) {
      if (step.call_id) byCallId.set(step.call_id, step)
      byStep.set(step.step, step)
    }
    return { byCallId, byStep }
  }, [msg.tool_trace])

  const thinkItems = useMemo(
    () => items.filter((it): it is Extract<ProcessTimelineItem, { kind: 'think' }> => it.kind === 'think'),
    [items]
  )
  const hasActiveThink = Boolean(msg.streaming && thinkItems.some((it) => !it.done))
  const hasRunningTool = Boolean(
    msg.streaming && (msg.tool_trace || []).some((t) => t.status === 'running')
  )
  const isProcessActive = Boolean(
    msg.streaming && (hasActiveThink || hasRunningTool || !msg.content)
  )

  // Live timer ticks smoothly while actively thinking
  useEffect(() => {
    if (!hasActiveThink) return
    const timer = window.setInterval(() => setNowTick(Date.now()), 100)
    return () => window.clearInterval(timer)
  }, [hasActiveThink])

  // Reset manual override once answer finishes streaming so auto-collapse works cleanly
  const prevProcessActiveRef = useRef(isProcessActive)
  useEffect(() => {
    if (prevProcessActiveRef.current && !isProcessActive) {
      setManualOpen(null)
    }
    prevProcessActiveRef.current = isProcessActive
  }, [isProcessActive])

  if (items.length === 0) return null

  const isOpen = manualOpen !== null ? manualOpen : isProcessActive

  const totalThinkChars = thinkItems.reduce((acc, it) => acc + it.text.length, 0)
  const totalThinkMs = thinkItems.reduce((acc, it) => {
    if (!it.done && it.startedAt) {
      return acc + Math.max(0, nowTick - it.startedAt)
    }
    return acc + (it.ms || 0)
  }, 0)
  const effectiveThinkMs = totalThinkMs || msg.thinking_ms || 0
  const toolCount = (msg.tool_trace || []).length
  const failedToolCount = (msg.tool_trace || []).filter((t) => t.status === 'failed').length

  const copyText = async (key: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopiedKey(key)
      window.setTimeout(() => setCopiedKey((cur) => (cur === key ? null : cur)), 1500)
    } catch {
      // ignore clipboard errors
    }
  }

  const allThinkingText = thinkItems.map((it) => it.text).join('\n\n')

  // Build concise, calm summary label
  const buildHeaderLabel = (): string => {
    const dur = formatDuration(effectiveThinkMs)
    if (hasActiveThink) {
      return dur ? `正在深度思考 · ${dur}` : '正在深度思考…'
    }
    if (hasRunningTool) {
      const activeTool = (msg.tool_trace || []).find((t) => t.status === 'running')
      return activeTool ? `正在调用 ${activeTool.tool}…` : '正在执行工具…'
    }
    const parts: string[] = []
    if (thinkItems.length > 0) {
      parts.push(dur ? `已完成思考 · ${dur}` : `已完成思考（${totalThinkChars} 字）`)
    }
    if (toolCount > 0) {
      parts.push(
        failedToolCount > 0
          ? `调用 ${toolCount} 个工具（${failedToolCount} 项失败）`
          : `调用 ${toolCount} 个工具`
      )
    }
    if (parts.length === 0) {
      return '推理过程'
    }
    return parts.join(' · ')
  }

  const headerLabel = buildHeaderLabel()
  const multiThinkRounds = thinkItems.length > 1

  return (
    <div className="mb-3.5">
      {/* Compact collapsed pill (when collapsed) or top bar of expanded card */}
      {!isOpen ? (
        <button
          type="button"
          onClick={() => setManualOpen(true)}
          className="inline-flex items-center gap-2 px-3 py-1.5 rounded-full border border-[var(--border-subtle)] bg-[#fafafa] hover:bg-[var(--bg-subtle)] hover:border-[var(--border-strong)] text-[13px] text-[var(--text-secondary)] hover:text-[#111214] transition-[background-color,border-color,color] duration-150 cursor-pointer"
        >
          {thinkItems.length > 0 ? (
            <Brain className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
          ) : (
            <Terminal className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
          )}
          <span className="tabular-nums">{headerLabel}</span>
          <ChevronRight className="w-3.5 h-3.5 text-[var(--text-muted)] shrink-0" />
        </button>
      ) : (
        <div className="rounded-[12px] border border-[var(--border-subtle)] bg-[#fafafa]/85 overflow-hidden">
          {/* Card header */}
          <div className="px-3.5 py-2.5 flex items-center justify-between gap-2 border-b border-[var(--border-subtle)]/80 bg-[#f4f5f6]/70">
            <button
              type="button"
              onClick={() => setManualOpen(false)}
              className="flex items-center gap-2 min-w-0 text-left text-[13px] font-medium text-[#111214] cursor-pointer"
            >
              {isProcessActive ? (
                <Loader2 className="w-3.5 h-3.5 text-[#111214] animate-spin shrink-0" />
              ) : thinkItems.length > 0 ? (
                <Brain className="w-3.5 h-3.5 text-[var(--text-secondary)] shrink-0" />
              ) : (
                <Terminal className="w-3.5 h-3.5 text-[var(--text-secondary)] shrink-0" />
              )}
              <span className="truncate tabular-nums">{headerLabel}</span>
            </button>

            <div className="flex items-center gap-1.5 shrink-0">
              {allThinkingText && !hasActiveThink && (
                <button
                  type="button"
                  onClick={() => void copyText('all-think', allThinkingText)}
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded-[6px] text-[12px] text-[var(--text-muted)] hover:text-[#111214] hover:bg-white transition-colors cursor-pointer"
                  title="复制思考过程"
                >
                  {copiedKey === 'all-think' ? (
                    <Check className="w-3 h-3" />
                  ) : (
                    <Copy className="w-3 h-3" />
                  )}
                  <span>{copiedKey === 'all-think' ? '已复制' : '复制思考'}</span>
                </button>
              )}
              <button
                type="button"
                onClick={() => setManualOpen(false)}
                className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-[6px] text-[12px] text-[var(--text-muted)] hover:text-[#111214] hover:bg-white transition-colors cursor-pointer"
                aria-label="收起推理过程"
              >
                <span>收起</span>
                <ChevronDown className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>

          {/* Chronological timeline body */}
          <div className="px-3.5 py-3 max-h-[380px] overflow-y-auto">
            <div className="relative pl-4 space-y-3 before:content-[''] before:absolute before:left-[5px] before:top-2 before:bottom-2 before:w-px before:bg-[var(--border-subtle)]">
              {items.map((item) => {
                if (item.kind === 'think') {
                  const isActiveNode = Boolean(msg.streaming && !item.done)
                  const nodeMs =
                    isActiveNode && item.startedAt
                      ? Math.max(0, nowTick - item.startedAt)
                      : item.ms
                  const nodeDur = formatDuration(nodeMs)
                  return (
                    <div key={item.id} className="relative">
                      <span
                        className={`absolute -left-4 top-[6px] w-[11px] h-[11px] rounded-full border-2 border-[#fafafa] ${
                          isActiveNode
                            ? 'bg-[#111214] ring-2 ring-[#111214]/20'
                            : 'bg-[#9ca3af]'
                        }`}
                        aria-hidden="true"
                      />
                      <div className="flex items-center justify-between gap-2 mb-1">
                        <span className="text-[12px] font-medium text-[var(--text-muted)]">
                          {multiThinkRounds ? `第 ${item.round} 轮思考` : '思考过程'}
                        </span>
                        <span className="text-[12px] text-[var(--text-muted)] tabular-nums">
                          {nodeDur ? `${nodeDur} · ` : ''}
                          {item.text.length} 字
                        </span>
                      </div>
                      <ThinkingPeekBox text={item.text} active={isActiveNode} />
                    </div>
                  )
                }

                if (item.kind === 'tool') {
                  const step =
                    (item.callId ? toolMap.byCallId.get(item.callId) : undefined) ||
                    toolMap.byStep.get(item.stepKey)
                  if (!step) return null

                  const toolKey = item.id
                  const isToolOpen = Boolean(openToolKeys[toolKey])
                  const inputText = formatPayload(step.raw_args || step.args_summary)
                  const outputText = formatPayload(step.raw_output || step.result_preview)
                  const statusLabel =
                    step.status === 'running'
                      ? '运行中'
                      : step.status === 'failed'
                        ? '失败'
                        : '完成'

                  return (
                    <div key={toolKey} className="relative">
                      <span
                        className={`absolute -left-4 top-[13px] w-[11px] h-[11px] rounded-full border-2 border-[#fafafa] ${
                          step.status === 'running'
                            ? 'bg-[#111214]'
                            : step.status === 'failed'
                              ? 'bg-[var(--err-text)]'
                              : 'bg-[var(--ok-text)]'
                        }`}
                        aria-hidden="true"
                      />
                      <div className="rounded-[10px] border border-[var(--border-subtle)] bg-white overflow-hidden">
                        <button
                          type="button"
                          onClick={() =>
                            setOpenToolKeys((prev) => ({
                              ...prev,
                              [toolKey]: !prev[toolKey],
                            }))
                          }
                          className="w-full px-3 py-2 flex items-center justify-between gap-2 text-left hover:bg-[var(--bg-subtle)] transition-colors duration-150 cursor-pointer"
                        >
                          <div className="flex items-center gap-2 min-w-0">
                            {step.status === 'running' ? (
                              <Loader2 className="w-3.5 h-3.5 text-[#111214] animate-spin shrink-0" />
                            ) : step.status === 'failed' ? (
                              <XCircle className="w-3.5 h-3.5 text-[var(--err-text)] shrink-0" />
                            ) : (
                              <CheckCircle2 className="w-3.5 h-3.5 text-[var(--ok-text)] shrink-0" />
                            )}
                            <code className="font-mono text-[13px] font-medium text-[#111214] truncate">
                              {step.tool}
                            </code>
                            <span
                              className={`text-[12px] ${
                                step.status === 'failed'
                                  ? 'text-[var(--err-text)]'
                                  : 'text-[var(--text-muted)]'
                              }`}
                            >
                              {statusLabel}
                            </span>
                            {typeof step.result_count === 'number' && (
                              <span className="text-[12px] text-[var(--text-muted)] tabular-nums">
                                · {step.result_count} 条
                              </span>
                            )}
                          </div>

                          <div className="flex items-center gap-2 shrink-0 text-[12px] text-[var(--text-muted)] tabular-nums">
                            {typeof step.ms === 'number' && <span>{step.ms}ms</span>}
                            {isToolOpen ? (
                              <ChevronDown className="w-3.5 h-3.5" />
                            ) : (
                              <ChevronRight className="w-3.5 h-3.5" />
                            )}
                          </div>
                        </button>

                        {isToolOpen && (
                          <div className="border-t border-[var(--border-subtle)] bg-[#fafafa] p-3 space-y-2.5 text-[12px]">
                            <div>
                              <div className="flex items-center justify-between mb-1">
                                <span className="text-[11px] font-medium text-[var(--text-muted)]">
                                  Input
                                </span>
                                <button
                                  type="button"
                                  onClick={() => void copyText(`${toolKey}-in`, inputText || '{}')}
                                  className="inline-flex items-center gap-1 text-[11px] text-[var(--text-muted)] hover:text-[#111214] cursor-pointer"
                                >
                                  {copiedKey === `${toolKey}-in` ? (
                                    <Check className="w-3 h-3" />
                                  ) : (
                                    <Copy className="w-3 h-3" />
                                  )}
                                  <span>{copiedKey === `${toolKey}-in` ? '已复制' : '复制'}</span>
                                </button>
                              </div>
                              <pre className="p-2.5 rounded-lg bg-white border border-[var(--border-subtle)] font-mono text-[11.5px] leading-relaxed text-[var(--text-primary)] overflow-x-auto max-h-48 whitespace-pre-wrap break-all m-0">
                                {inputText || '{}'}
                              </pre>
                            </div>
                            <div>
                              <div className="flex items-center justify-between mb-1">
                                <span className="text-[11px] font-medium text-[var(--text-muted)]">
                                  Output
                                </span>
                                {outputText && (
                                  <button
                                    type="button"
                                    onClick={() => void copyText(`${toolKey}-out`, outputText)}
                                    className="inline-flex items-center gap-1 text-[11px] text-[var(--text-muted)] hover:text-[#111214] cursor-pointer"
                                  >
                                    {copiedKey === `${toolKey}-out` ? (
                                      <Check className="w-3 h-3" />
                                    ) : (
                                      <Copy className="w-3 h-3" />
                                    )}
                                    <span>{copiedKey === `${toolKey}-out` ? '已复制' : '复制'}</span>
                                  </button>
                                )}
                              </div>
                              <pre className="p-2.5 rounded-lg bg-white border border-[var(--border-subtle)] font-mono text-[11.5px] leading-relaxed text-[var(--text-primary)] overflow-x-auto max-h-60 whitespace-pre-wrap break-all m-0">
                                {outputText || (step.status === 'running' ? '等待返回…' : '（无输出）')}
                              </pre>
                            </div>
                          </div>
                        )}
                      </div>
                    </div>
                  )
                }

                // prose node
                return (
                  <div key={item.id} className="relative">
                    <span
                      className="absolute -left-4 top-[7px] w-[11px] h-[11px] rounded-full border-2 border-[#fafafa] bg-[#d1d5db]"
                      aria-hidden="true"
                    />
                    <div className="studio-prose text-[13px] text-[var(--text-secondary)]">
                      <ReactMarkdown
                        remarkPlugins={[remarkGfm]}
                        rehypePlugins={[rehypeKatex]}
                        urlTransform={(url) => (url.startsWith('cite://') ? url : url)}
                        components={markdownComponents}
                      >
                        {preprocessCitations(item.text)}
                      </ReactMarkdown>
                    </div>
                  </div>
                )
              })}
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
