import { useEffect, useState } from 'react'
import { CheckCircle2, ChevronDown, ChevronRight, Loader2, Terminal, XCircle } from 'lucide-react'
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
          className="inline-flex items-center gap-1.5 text-[12px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] border border-[var(--border-subtle)] bg-[var(--bg-surface)] hover:bg-[var(--bg-subtle)] rounded-full px-3 py-1 shadow-[0_1px_2px_rgba(28,25,23,0.03)] transition-all cursor-pointer"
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
                className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] shadow-[0_1px_2px_rgba(28,25,23,0.02)] overflow-hidden"
              >
                <button
                  type="button"
                  onClick={() => toggleStep(key)}
                  className="w-full px-3 py-2 flex items-center justify-between gap-2 text-left hover:bg-[var(--bg-subtle)] transition-colors cursor-pointer"
                >
                  <div className="flex items-center gap-2 min-w-0">
                    {step.status === 'running' ? (
                      <Loader2 className="w-3.5 h-3.5 text-[var(--run-dot)] animate-spin shrink-0" />
                    ) : step.status === 'failed' ? (
                      <XCircle className="w-3.5 h-3.5 text-[var(--err-text)] shrink-0" />
                    ) : (
                      <CheckCircle2 className="w-3.5 h-3.5 text-[var(--ok-text)] shrink-0" />
                    )}
                    <code className="font-mono text-[12.5px] font-medium text-[var(--text-primary)] truncate">
                      {step.tool}
                    </code>
                    <span
                      className={`text-[11px] px-1.5 py-0.5 rounded ${
                        step.status === 'running'
                          ? 'bg-blue-50 text-blue-700'
                          : step.status === 'failed'
                            ? 'bg-red-50 text-[var(--err-text)]'
                            : 'bg-[var(--bg-subtle)] text-[var(--text-secondary)]'
                      }`}
                    >
                      {statusLabel}
                    </span>
                    {typeof step.result_count === 'number' && (
                      <span className="text-[11.5px] text-[var(--text-muted)]">
                        {step.result_count} 条
                      </span>
                    )}
                  </div>

                  <div className="flex items-center gap-2 shrink-0 text-[11.5px] text-[var(--text-muted)]">
                    {typeof step.ms === 'number' && <span>{step.ms}ms</span>}
                    {isOpen ? (
                      <ChevronDown className="w-3.5 h-3.5" />
                    ) : (
                      <ChevronRight className="w-3.5 h-3.5" />
                    )}
                  </div>
                </button>

                {isOpen && (
                  <div className="border-t border-[var(--border-subtle)] bg-[#fafaf9] p-3 space-y-2.5 text-[12px]">
                    <div>
                      <div className="text-[10.5px] font-medium uppercase tracking-wider text-[var(--text-muted)] mb-1">
                        Input
                      </div>
                      <pre className="p-2.5 rounded-lg bg-[var(--bg-surface)] border border-[var(--border-subtle)] font-mono text-[11.5px] leading-relaxed text-[var(--text-primary)] overflow-x-auto max-h-56 whitespace-pre-wrap break-all m-0">
                        {inputText || '{}'}
                      </pre>
                    </div>
                    <div>
                      <div className="text-[10.5px] font-medium uppercase tracking-wider text-[var(--text-muted)] mb-1">
                        Output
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
