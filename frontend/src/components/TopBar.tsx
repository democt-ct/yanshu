import { useState } from 'react'
import { Activity, FolderOpen, PanelLeft, ShieldCheck } from 'lucide-react'
import type { ScenarioInfo } from '../api/types'
import { useChatStore } from '../store/chatStore'

const FALLBACK_SCENARIOS: ScenarioInfo[] = [
  { id: 'general_agent', label: '通用助手', subtitle: '通用问答、联网与文档检索及代码辅助', manifest_hash: '', supports_web: true },
  { id: 'research', label: '科研工作', subtitle: '论文检索、文献精读、科研绘图与综述分析', manifest_hash: '', supports_web: true },
  { id: 'enterprise', label: '企业核查', subtitle: '招投标与合同合规核查、原表沙箱验算与强引用溯源', manifest_hash: '', supports_web: false },
  { id: 'learning_tutor', label: '架构教学', subtitle: '第一性原理拆解、生活直觉类比与费曼反问式精讲', manifest_hash: '', supports_web: true },
]

export function TopBar() {
  const {
    scenarios,
    conversations,
    activeConversationId,
    sessions,
    toggleSidebar,
    renameConversation,
    setDrawer,
  } = useChatStore()

  const [editing, setEditing] = useState(false)
  const [draftTitle, setDraftTitle] = useState('')

  const scenarioOptions = scenarios.length > 0 ? scenarios : FALLBACK_SCENARIOS
  const conv = conversations.find((c) => c.id === activeConversationId) || null
  const session = activeConversationId ? sessions[activeConversationId] : undefined
  const currentMode = session?.mode || scenarioOptions[0]?.id || 'general_agent'
  const currentScenario =
    scenarioOptions.find(
      (s) => s.id === currentMode || (s.aliases || []).includes(currentMode)
    ) || scenarioOptions[0]
  const traceId = session?.agentlensTraceId || null

  const startEdit = () => {
    if (!conv) return
    setDraftTitle(conv.title || '新对话')
    setEditing(true)
  }

  const commitEdit = async () => {
    if (conv && draftTitle.trim() && draftTitle.trim() !== conv.title) {
      await renameConversation(conv.id, draftTitle.trim())
    }
    setEditing(false)
  }

  return (
    <header className="h-[44px] shrink-0 px-3 border-b border-[var(--border-subtle)] bg-[var(--bg-surface)]/90 backdrop-blur-sm flex items-center justify-between gap-3">
      {/* Left: Toggle + Title + Subtle Read-Only Scenario Pill */}
      <div className="flex items-center gap-2 min-w-0">
        <button
          type="button"
          onClick={toggleSidebar}
          title="切换侧边栏"
          className="p-1.5 rounded-md text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer shrink-0"
        >
          <PanelLeft className="w-4 h-4" />
        </button>

        {editing ? (
          <input
            autoFocus
            value={draftTitle}
            onChange={(e) => setDraftTitle(e.target.value)}
            onBlur={() => void commitEdit()}
            onKeyDown={(e) => {
              if (e.key === 'Enter') void commitEdit()
              if (e.key === 'Escape') setEditing(false)
            }}
            className="h-7 px-2 text-[13.5px] font-medium bg-[var(--bg-canvas)] border border-[var(--border-strong)] rounded-md focus:outline-none w-64"
          />
        ) : (
          <button
            type="button"
            onClick={startEdit}
            onDoubleClick={startEdit}
            title={conv ? '点击重命名对话' : undefined}
            className="text-[13.5px] font-medium text-[var(--text-primary)] truncate max-w-[320px] px-1.5 py-0.5 rounded hover:bg-[var(--bg-subtle)] transition-colors text-left cursor-pointer"
          >
            {conv?.title || '研枢工作台'}
          </button>
        )}

        {currentScenario && (
          <span
            title={
              currentScenario.supports_web === false
                ? `${currentScenario.subtitle || currentScenario.label}（仅限本地文档）`
                : currentScenario.subtitle || currentScenario.label
            }
            className="shrink-0 inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-[var(--bg-subtle)] border border-[var(--border-subtle)] text-[11.5px] text-[var(--text-muted)] select-none"
          >
            {currentScenario.supports_web === false && (
              <ShieldCheck className="w-3 h-3 text-[#57534e]" />
            )}
            <span>{currentScenario.label}</span>
          </span>
        )}
      </div>

      {/* Right: Workspace Artifacts + On-Demand Trace */}
      <div className="flex items-center gap-2 shrink-0">
        {activeConversationId && (
          <button
            type="button"
            onClick={() =>
              setDrawer({ open: true, tab: 'file', conversationId: activeConversationId })
            }
            title="查看工作区文件与产物"
            className="h-7 px-2.5 rounded-md border border-[var(--border-subtle)] bg-[var(--bg-surface)] hover:bg-[var(--bg-hover)] text-[12px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] flex items-center gap-1.5 transition-colors cursor-pointer"
          >
            <FolderOpen className="w-3.5 h-3.5" />
            <span>产物</span>
          </button>
        )}

        {traceId && (
          <button
            type="button"
            onClick={() => setDrawer({ open: true, tab: 'trace', traceId })}
            className="h-7 px-2.5 rounded-md border border-[var(--border-subtle)] bg-[var(--bg-surface)] hover:bg-[var(--bg-hover)] text-[12px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] flex items-center gap-1.5 transition-colors cursor-pointer"
          >
            <Activity className="w-3.5 h-3.5" />
            <span>执行轨迹</span>
          </button>
        )}
      </div>
    </header>
  )
}
