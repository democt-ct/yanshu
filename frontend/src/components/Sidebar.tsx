import { useState } from 'react'
import {
  BookOpen,
  Check,
  FlaskConical,
  History,
  MessageSquare,
  Pencil,
  Plus,
  Search,
  Settings,
  Trash2,
  X,
} from 'lucide-react'
import { useChatStore } from '../store/chatStore'

export function Sidebar() {
  const {
    conversations,
    activeConversationId,
    runningMap,
    sidebarOpen,
    searchQuery,
    setSearchQuery,
    selectConversation,
    newConversation,
    renameConversation,
    removeConversation,
  } = useChatStore()

  const [editingId, setEditingId] = useState<string | null>(null)
  const [editTitle, setEditTitle] = useState('')

  if (!sidebarOpen) return null

  const startRename = (id: string, title: string) => {
    setEditingId(id)
    setEditTitle(title)
  }

  const commitRename = async () => {
    if (editingId && editTitle.trim()) {
      await renameConversation(editingId, editTitle.trim())
    }
    setEditingId(null)
  }

  return (
    <aside className="w-[240px] shrink-0 h-full flex flex-col border-r border-[var(--border-subtle)] bg-[var(--bg-sidebar)] select-none">
      {/* Top: New Conversation */}
      <div className="p-3 pb-2">
        <button
          type="button"
          onClick={() => void newConversation()}
          className="w-full h-9 px-3 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] hover:bg-[var(--bg-hover)] text-[13.5px] font-medium text-[var(--text-primary)] flex items-center justify-center gap-1.5 transition-colors cursor-pointer"
        >
          <Plus className="w-4 h-4" />
          <span>新建对话</span>
        </button>

        <div className="mt-2.5 relative">
          <Search className="w-3.5 h-3.5 text-[var(--text-muted)] absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="搜索历史对话"
            className="w-full h-8 pl-8 pr-2.5 rounded-md bg-[var(--bg-surface)] border border-[var(--border-subtle)] text-[12.5px] text-[var(--text-primary)] placeholder:text-[var(--text-muted)] focus:outline-none focus:border-[var(--border-strong)]"
          />
        </div>
      </div>

      {/* Middle: Recent Conversations */}
      <div className="px-3 pt-1 pb-1 text-[11px] font-medium tracking-wide text-[var(--text-muted)]">
        最近对话
      </div>
      <div className="flex-1 overflow-y-auto px-2 pb-2 space-y-0.5">
        {conversations.length === 0 ? (
          <div className="px-3 py-6 text-center text-[12.5px] text-[var(--text-muted)]">
            暂无历史对话
          </div>
        ) : (
          conversations.map((conv) => {
            const isActive = conv.id === activeConversationId
            const isRunning = Boolean(runningMap[conv.id])
            const isEditing = editingId === conv.id

            return (
              <div
                key={conv.id}
                onClick={() => {
                  if (!isEditing) void selectConversation(conv.id)
                }}
                className={`group relative flex items-center gap-2 px-2.5 py-2 rounded-lg text-[13px] cursor-pointer transition-colors ${
                  isActive
                    ? 'bg-[var(--bg-surface)] text-[var(--text-primary)] font-medium shadow-[0_1px_2px_rgba(0,0,0,0.04)]'
                    : 'text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]'
                }`}
              >
                {isRunning ? (
                  <span
                    title="后台运行中"
                    className="w-2 h-2 rounded-full bg-[var(--run-dot)] shrink-0 pulse-run-dot"
                  />
                ) : (
                  <MessageSquare className="w-3.5 h-3.5 shrink-0 text-[var(--text-muted)]" />
                )}

                {isEditing ? (
                  <div
                    className="flex-1 flex items-center gap-1 min-w-0"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <input
                      autoFocus
                      value={editTitle}
                      onChange={(e) => setEditTitle(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') void commitRename()
                        if (e.key === 'Escape') setEditingId(null)
                      }}
                      className="flex-1 min-w-0 h-6 px-1.5 text-[12.5px] bg-[var(--bg-canvas)] border border-[var(--border-strong)] rounded focus:outline-none"
                    />
                    <button
                      type="button"
                      onClick={() => void commitRename()}
                      className="p-0.5 text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                      title="保存"
                    >
                      <Check className="w-3.5 h-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => setEditingId(null)}
                      className="p-0.5 text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                      title="取消"
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  </div>
                ) : (
                  <>
                    <span className="flex-1 truncate">{conv.title || '新对话'}</span>
                    <div
                      className="hidden group-hover:flex items-center gap-0.5 shrink-0"
                      onClick={(e) => e.stopPropagation()}
                    >
                      <button
                        type="button"
                        onClick={() => startRename(conv.id, conv.title || '新对话')}
                        className="p-1 rounded hover:bg-[var(--bg-subtle)] text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                        title="重命名"
                      >
                        <Pencil className="w-3 h-3" />
                      </button>
                      <button
                        type="button"
                        onClick={() => void removeConversation(conv.id)}
                        className="p-1 rounded hover:bg-[var(--bg-subtle)] text-[var(--text-muted)] hover:text-[var(--err-text)]"
                        title="删除"
                      >
                        <Trash2 className="w-3 h-3" />
                      </button>
                    </div>
                  </>
                )}
              </div>
            )
          })
        )}
      </div>

      {/* Bottom: Minimalist Navigation Links */}
      <nav className="border-t border-[var(--border-subtle)] p-2 grid grid-cols-2 gap-1 text-[12px] text-[var(--text-secondary)]">
        <a
          href="/documents"
          className="flex items-center gap-1.5 px-2 py-1.5 rounded-md hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors"
        >
          <BookOpen className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          <span>知识库</span>
        </a>
        <a
          href="/eval"
          className="flex items-center gap-1.5 px-2 py-1.5 rounded-md hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors"
        >
          <FlaskConical className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          <span>评测</span>
        </a>
        <a
          href="/settings"
          className="flex items-center gap-1.5 px-2 py-1.5 rounded-md hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors"
        >
          <Settings className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          <span>设置</span>
        </a>
        <a
          href="/chat"
          className="flex items-center gap-1.5 px-2 py-1.5 rounded-md hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors"
        >
          <History className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          <span>旧版界面</span>
        </a>
      </nav>
    </aside>
  )
}
