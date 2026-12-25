import { useState } from 'react'
import {
  Check,
  MessageSquare,
  Pencil,
  Plus,
  Search,
  Trash2,
  X,
} from 'lucide-react'
import { useChatStore } from '../store/chatStore'

function formatRelativeTime(iso?: string | null): string {
  if (!iso) return ''
  const ts = Date.parse(iso)
  if (Number.isNaN(ts)) return ''
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000))
  if (diffSec < 60) return '刚刚'
  const diffMin = Math.floor(diffSec / 60)
  if (diffMin < 60) return `${diffMin}m`
  const diffHr = Math.floor(diffMin / 60)
  if (diffHr < 24) return `${diffHr}h`
  const diffDay = Math.floor(diffHr / 24)
  if (diffDay < 30) return `${diffDay}d`
  return `${Math.floor(diffDay / 30)}mo`
}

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
    toggleSidebar,
  } = useChatStore()

  const [editingId, setEditingId] = useState<string | null>(null)
  const [editTitle, setEditTitle] = useState('')

  if (!sidebarOpen) return null

  const closeOnMobile = () => {
    if (typeof window !== 'undefined' && window.innerWidth < 768) {
      toggleSidebar()
    }
  }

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
    <>
      {/* Mobile backdrop overlay (< md) */}
      <div
        aria-hidden="true"
        onClick={toggleSidebar}
        className="fixed inset-0 bg-black/25 z-20 md:hidden"
      />
      <aside className="fixed inset-y-0 left-[56px] z-30 md:static md:z-auto w-[252px] shrink-0 h-full flex flex-col bg-[var(--bg-sidebar)] shadow-xl md:shadow-none select-none">
      {/* Brand Wordmark + Bold Black Primary CTA (Quire-inspired) */}
      <div className="px-3.5 pt-3.5 pb-2.5">
        <div className="flex items-center justify-between mb-3 px-0.5">
          <span className="text-[16px] font-semibold tracking-[-0.02em] text-[var(--text-primary)]">
            研枢
          </span>
          <span className="text-[13px] text-[var(--text-muted)] tabular-nums">
            {conversations.length}
          </span>
        </div>

        <button
          type="button"
          onClick={() => {
            void newConversation()
            closeOnMobile()
          }}
          className="w-full h-9 px-3 rounded-[10px] bg-[#111214] hover:bg-[#262930] text-white text-[13px] font-medium flex items-center justify-between transition-colors duration-150 cursor-pointer"
        >
          <span className="inline-flex items-center gap-2">
            <Plus className="w-4 h-4" strokeWidth={2} />
            <span>新建对话</span>
          </span>
          <span className="text-[13px] text-white/55 font-normal">N</span>
        </button>

        <div className="mt-2.5 relative">
          <Search className="w-3.5 h-3.5 text-[var(--text-muted)] absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="搜索对话"
            className="w-full h-8 pl-8 pr-2.5 rounded-[8px] bg-white border border-[var(--border-subtle)] text-[13px] text-[var(--text-primary)] placeholder:text-[var(--text-muted)] focus:outline-none focus:border-[#111214] transition-colors duration-150"
          />
        </div>
      </div>

      {/* Section label */}
      <div className="px-4 pt-2 pb-1.5 flex items-center justify-between text-[13px] font-medium text-[var(--text-muted)]">
        <span>最近对话</span>
      </div>

      {/* Conversation list */}
      <div className="flex-1 overflow-y-auto px-2 pb-3 space-y-0.5">
        {conversations.length === 0 ? (
          <div className="px-3 py-8 text-center text-[13px] text-[var(--text-muted)]">
            暂无历史对话
          </div>
        ) : (
          conversations.map((conv) => {
            const isActive = conv.id === activeConversationId
            const isRunning = Boolean(runningMap[conv.id])
            const isEditing = editingId === conv.id
            const relTime = formatRelativeTime(conv.updated_at || conv.created_at)

            return (
              <div
                key={conv.id}
                onClick={() => {
                  if (!isEditing) {
                    void selectConversation(conv.id)
                    closeOnMobile()
                  }
                }}
                className={`group relative flex items-center gap-2 px-2.5 py-2 rounded-[8px] text-[13px] cursor-pointer transition-colors duration-150 ${
                  isActive
                    ? 'bg-[#e5e7eb] text-[#111214] font-medium'
                    : 'text-[var(--text-secondary)] hover:bg-[#eaecf0] hover:text-[#111214]'
                }`}
              >
                {isRunning ? (
                  <span
                    title="后台运行中"
                    className="w-2 h-2 rounded-full bg-[#111214] shrink-0 pulse-run-dot"
                  />
                ) : (
                  <MessageSquare
                    className={`w-3.5 h-3.5 shrink-0 ${
                      isActive ? 'text-[#111214]' : 'text-[var(--text-muted)]'
                    }`}
                  />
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
                      className="flex-1 min-w-0 h-6 px-1.5 text-[13px] bg-white border border-[#111214] rounded focus:outline-none"
                    />
                    <button
                      type="button"
                      onClick={() => void commitRename()}
                      className="p-0.5 text-[var(--text-secondary)] hover:text-[#111214] cursor-pointer"
                      title="保存"
                    >
                      <Check className="w-3.5 h-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => setEditingId(null)}
                      className="p-0.5 text-[var(--text-muted)] hover:text-[#111214] cursor-pointer"
                      title="取消"
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  </div>
                ) : (
                  <>
                    <span className="flex-1 truncate">{conv.title || '新对话'}</span>
                    {relTime && (
                      <span className="text-[13px] text-[var(--text-muted)] tabular-nums shrink-0 group-hover:hidden">
                        {relTime}
                      </span>
                    )}
                    <div
                      className="hidden group-hover:flex items-center gap-0.5 shrink-0"
                      onClick={(e) => e.stopPropagation()}
                    >
                      <button
                        type="button"
                        onClick={() => startRename(conv.id, conv.title || '新对话')}
                        className="p-1 rounded hover:bg-white/80 text-[var(--text-muted)] hover:text-[#111214] cursor-pointer"
                        title="重命名"
                      >
                        <Pencil className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => void removeConversation(conv.id)}
                        className="p-1 rounded hover:bg-white/80 text-[var(--text-muted)] hover:text-[var(--err-text)] cursor-pointer"
                        title="删除"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </>
                )}
              </div>
            )
          })
        )}
      </div>
    </aside>
    </>
  )
}
