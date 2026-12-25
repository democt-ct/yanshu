import { useEffect, useState } from 'react'
import { Check, CheckCircle2, ChevronDown, ChevronRight, Copy, Loader2, Terminal, XCircle } from 'lucide-react'
import type { ToolTraceStep } from '../api/types'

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

interface ToolStepListProps {
  steps: ToolTraceStep[]
  streaming?: boolean
}

export function ToolStepList({ steps, streaming }: ToolStepListProps) {
  const [groupExpanded, setGroupExpanded] = useState(Boolean(streaming))
  const [openSteps, setOpenSteps] = useState<Record<string, boolean>>({})
  const [copiedKey, setCopiedKey] = useState<string | null>(null)

  const copyText = async (id: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopiedKey(id)
      window.setTimeout(() => setCopiedKey((cur) => (cur === id ? null : cur)), 1400)
    } catch {
      // ignore clipboard errors
    }
  }

  // Auto-expand while streaming; auto-collapse into a subtle 1-line summary once finished
  useEffect(() => {
    setGroupExpanded(Boolean(streaming))
  }, [streaming])

  if (!steps || steps.length === 0) return null

  const toggleStep = (key: string) => {
    setOpenSteps((prev) => ({ ...prev, [key]: !prev[key] }))
  }

  const runningCount = steps.filter((s) => s.status === 'running').length
  const failedCount = steps.filter((s) => s.status === 'failed').length

  return (
    <div className="mb-3">
      {!streaming && (
        <button
          type="button"
          onClick={() => setGroupExpanded((v) => !v)}
          className="inline-flex items-center gap-1.5 text-[13px] text-[var(--text-secondary)] hover:text-[#111214] border border-[var(--border-subtle)] bg-white hover:bg-[var(--bg-subtle)] rounded-full px-3 py-1 transition-colors duration-150 cursor-pointer"
        >
          {groupExpanded ? (
            <ChevronDown className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          ) : (
            <ChevronRight className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          )}
          <Terminal className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          <span>
            已调用 {steps.length} 个工具
            {failedCount > 0 ? `（${failedCount} 项失败）` : ''}
          </span>
        </button>
      )}

      {(streaming || groupExpanded) && (
        <div className="mt-2 space-y-1.5">
          {steps.map((step, i) => {
            const key = `${step.step}-${i}`
            const isOpen = Boolean(openSteps[key])
            const inputText = formatPayload(step.raw_args || step.args_summary)
            const outputText = formatPayload(step.raw_output || step.result_preview)
            const statusLabel =
              step.status === 'running'
                ? '运行中'
                : step.status === 'failed'
                  ? '失败'
                  : '完成'

            return (
              <div
                key={key}
                className="rounded-[10px] border border-[var(--border-subtle)] bg-white overflow-hidden"
              >
                <button
                  type="button"
                  onClick={() => toggleStep(key)}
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
                      className={`text-[13px] ${
                        step.status === 'failed'
                          ? 'text-[var(--err-text)]'
                          : 'text-[var(--text-muted)]'
                      }`}
                    >
                      {statusLabel}
                    </span>
                    {typeof step.result_count === 'number' && (
                      <span className="text-[13px] text-[var(--text-muted)] tabular-nums">
                        · {step.result_count} 条
                      </span>
                    )}
                  </div>

                  <div className="flex items-center gap-2 shrink-0 text-[13px] text-[var(--text-muted)] tabular-nums">
                    {typeof step.ms === 'number' && <span>{step.ms}ms</span>}
                    {isOpen ? (
                      <ChevronDown className="w-3.5 h-3.5" />
                    ) : (
                      <ChevronRight className="w-3.5 h-3.5" />
                    )}
                  </div>
                </button>

                {isOpen && (
                  <div className="border-t border-[var(--border-subtle)] bg-[#fafafa] p-3 space-y-2.5 text-[13px]">
                    <div>
                      <div className="flex items-center justify-between mb-1">
                        <span className="text-[10.5px] font-medium uppercase tracking-wider text-[var(--text-muted)]">
                          Input
                        </span>
                        <button
                          type="button"
                          onClick={() => void copyText(`${key}-in`, inputText || '{}')}
                          className="inline-flex items-center gap-1 text-[11px] text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
                        >
                          {copiedKey === `${key}-in` ? (
                            <Check className="w-3 h-3" />
                          ) : (
                            <Copy className="w-3 h-3" />
                          )}
                          <span>{copiedKey === `${key}-in` ? '已复制' : '复制'}</span>
                        </button>
                      </div>
                      <pre className="p-2.5 rounded-lg bg-[var(--bg-surface)] border border-[var(--border-subtle)] font-mono text-[11.5px] leading-relaxed text-[var(--text-primary)] overflow-x-auto max-h-56 whitespace-pre-wrap break-all m-0">
                        {inputText || '{}'}
                      </pre>
                    </div>
                    <div>
                      <div className="flex items-center justify-between mb-1">
                        <span className="text-[10.5px] font-medium uppercase tracking-wider text-[var(--text-muted)]">
                          Output
                        </span>
                        {outputText && (
                          <button
                            type="button"
                            onClick={() => void copyText(`${key}-out`, outputText)}
                            className="inline-flex items-center gap-1 text-[11px] text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
                          >
                            {copiedKey === `${key}-out` ? (
                              <Check className="w-3 h-3" />
                            ) : (
                              <Copy className="w-3 h-3" />
                            )}
                            <span>{copiedKey === `${key}-out` ? '已复制' : '复制'}</span>
                          </button>
                        )}
                      </div>
                      <pre className="p-2.5 rounded-lg bg-[var(--bg-surface)] border border-[var(--border-subtle)] font-mono text-[11.5px] leading-relaxed text-[var(--text-primary)] overflow-x-auto max-h-72 whitespace-pre-wrap break-all m-0">
                        {outputText || (step.status === 'running' ? '等待返回…' : '（无输出）')}
                      </pre>
                    </div>
                  </div>
                )}
              </div>
            )
          })}

          {streaming && runningCount > 0 && (
            <div className="text-[11.5px] text-[var(--text-muted)] pl-1">
              正在执行工具调用…
            </div>
          )}
        </div>
      )}
    </div>
  )
}
