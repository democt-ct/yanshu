import { HelpCircle, ShieldAlert } from 'lucide-react'
import type { InlinePrompt } from '../api/types'

interface InlineCardsProps {
  conversationId: string
  prompts?: InlinePrompt[]
  onConfirm: (idx: number, allow: boolean, runId?: string, callId?: string) => void
  onAsk: (idx: number, choice: string) => void
}

export function InlineCards({ prompts, onConfirm, onAsk }: InlineCardsProps) {
  if (!prompts || prompts.length === 0) return null

  return (
    <div className="my-3 space-y-2.5">
      {prompts.map((prompt) => {
        if (prompt.kind === 'confirm') {
          return (
            <div
              key={`confirm-${prompt.idx}`}
              className="rounded-lg border border-amber-200 bg-amber-50/70 p-3.5 text-[13px]"
            >
              <div className="flex items-start gap-2.5">
                <ShieldAlert className="w-4 h-4 text-amber-700 shrink-0 mt-0.5" />
                <div className="flex-1 min-w-0">
                  <div className="font-medium text-[var(--text-primary)] flex items-center gap-2">
                    <span>需要确认高风险操作</span>
                    <code className="font-mono text-[12px] px-1.5 py-0.5 rounded bg-white border border-amber-200">
                      {prompt.tool}
                    </code>
                  </div>
                  <p className="mt-1 text-[12.5px] text-[var(--text-secondary)]">
                    {prompt.detail}
                  </p>
                  {prompt.argsSummary && (
                    <pre className="mt-2 p-2 rounded bg-white/90 border border-amber-200/80 font-mono text-[11.5px] text-[var(--text-secondary)] overflow-x-auto whitespace-pre-wrap">
                      {prompt.argsSummary}
                    </pre>
                  )}

                  {prompt.resolved ? (
                    <div className="mt-2.5 text-[12px] text-[var(--text-muted)]">
                      {prompt.resolved === 'allowed' ? '已批准执行' : '已拒绝执行'}
                    </div>
                  ) : (
                    <div className="mt-3 flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => onConfirm(prompt.idx, true, prompt.runId, prompt.callId)}
                        className="h-7 px-3 rounded-md bg-[var(--accent)] text-white text-[12px] font-medium hover:opacity-90 cursor-pointer"
                      >
                        允许执行
                      </button>
                      <button
                        type="button"
                        onClick={() => onConfirm(prompt.idx, false, prompt.runId, prompt.callId)}
                        className="h-7 px-3 rounded-md border border-[var(--border-strong)] bg-white text-[var(--text-secondary)] text-[12px] hover:bg-[var(--bg-subtle)] cursor-pointer"
                      >
                        拒绝
                      </button>
                    </div>
                  )}
                </div>
              </div>
            </div>
          )
        }

        return (
          <div
            key={`ask-${prompt.idx}`}
            className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] p-3.5 text-[13px]"
          >
            <div className="flex items-start gap-2.5">
              <HelpCircle className="w-4 h-4 text-[var(--text-secondary)] shrink-0 mt-0.5" />
              <div className="flex-1 min-w-0">
                <div className="font-medium text-[var(--text-primary)] whitespace-normal break-words leading-relaxed">
                  {prompt.question}
                </div>
                <div className="mt-2.5 flex flex-col gap-2">
                  {prompt.options.map((option) => {
                    const isSelected = prompt.selected === option
                    return (
                      <button
                        key={option}
                        type="button"
                        disabled={Boolean(prompt.selected)}
                        onClick={() => onAsk(prompt.idx, option)}
                        className={`w-full px-3 py-2 rounded-md border text-[13px] whitespace-normal break-words text-left leading-relaxed transition-colors ${
                          isSelected
                            ? 'border-[var(--accent)] bg-[var(--accent)] text-white'
                            : prompt.selected
                              ? 'border-[var(--border-subtle)] text-[var(--text-muted)] cursor-not-allowed'
                              : 'border-[var(--border-strong)] bg-[var(--bg-canvas)] hover:bg-[var(--bg-hover)] text-[var(--text-primary)] cursor-pointer'
                        }`}
                      >
                        {option}
                      </button>
                    )
                  })}
                </div>
              </div>
            </div>
          </div>
        )
      })}
    </div>
  )
}
