import { useState } from 'react'
import { Activity, FolderOpen, PanelLeft } from 'lucide-react'
import { useChatStore } from '../store/chatStore'

export function TopBar() {
  const {
    conversations,
    activeConversationId,
    sessions,
    toggleSidebar,
    renameConversation,
    setDrawer,
  } = useChatStore()

  const [editing, setEditing] = useState(false)
  const [draftTitle, setDraftTitle] = useState('')

  const conv = conversations.find((c) => c.id === activeConversationId) || null
  const session = activeConversationId ? sessions[activeConversationId] : undefined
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
    <header className="h-[48px] shrink-0 px-4 border-b border-[var(--border-subtle)] bg-white flex items-center justify-between gap-3">
      {/* Left: Sidebar Toggle + Clean Conversation Title */}
      <div className="flex items-center gap-2 min-w-0">
        <button
          type="button"
          onClick={toggleSidebar}
          title="切换侧边栏"
          aria-label="切换侧边栏"
          className="p-1.5 rounded-[7px] text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)] transition-colors duration-150 cursor-pointer shrink-0"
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
            className="h-7 px-2 text-[13px] font-medium bg-[var(--bg-subtle)] border border-[#111214] rounded-[6px] focus:outline-none w-64"
          />
        ) : (
          <button
            type="button"
            onClick={startEdit}
            onDoubleClick={startEdit}
            title={conv ? '点击重命名对话' : undefined}
            className="text-[13px] font-medium text-[var(--text-primary)] truncate max-w-[340px] px-1.5 py-1 rounded-[6px] hover:bg-[var(--bg-subtle)] transition-colors duration-150 text-left cursor-pointer"
          >
            {conv?.title || '新对话'}
          </button>
        )}
      </div>

      {/* Right: Workspace Artifacts + On-Demand Trace */}
      <div className="flex items-center gap-1.5 shrink-0">
        {activeConversationId && (
          <button
            type="button"
            onClick={() =>
              setDrawer({ open: true, tab: 'file', conversationId: activeConversationId })
            }
            title="查看工作区文件与产物"
            className="h-8 px-2.5 rounded-[8px] border border-[var(--border-subtle)] bg-white hover:bg-[var(--bg-subtle)] text-[13px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] flex items-center gap-1.5 transition-colors duration-150 cursor-pointer"
          >
            <FolderOpen className="w-3.5 h-3.5" />
            <span>产物</span>
          </button>
        )}

        {traceId && (
          <button
            type="button"
            onClick={() => setDrawer({ open: true, tab: 'trace', traceId })}
            className="h-8 px-2.5 rounded-[8px] border border-[var(--border-subtle)] bg-white hover:bg-[var(--bg-subtle)] text-[13px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] flex items-center gap-1.5 transition-colors duration-150 cursor-pointer"
          >
            <Activity className="w-3.5 h-3.5" />
            <span>执行轨迹</span>
          </button>
        )}
      </div>
    </header>
  )
}
