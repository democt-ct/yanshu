import { useMemo, useState } from 'react'
import {
  BookOpen,
  Check,
  FlaskConical,
  MessageSquare,
  Pencil,
  Plus,
  Search,
  ShieldCheck,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react'
import type { ConversationItem, ScenarioInfo } from '../api/types'
import { useChatStore } from '../store/chatStore'

const FALLBACK_SCENARIOS: ScenarioInfo[] = [
  { id: 'general_agent', label: '通用助手', subtitle: '通用问答、文档检索与代码辅助', manifest_hash: '' },
  { id: 'research', label: '科研工作', subtitle: '论文检索、文献精读、科研绘图与综述分析', manifest_hash: '' },
  { id: 'enterprise', label: '企业核查', subtitle: '招投标与合同合规核查、原表沙箱验算与引用溯源', manifest_hash: '' },
  { id: 'learning_tutor', label: '架构教学', subtitle: '第一性原理拆解、直觉类比与费曼反问式精讲', manifest_hash: '' },
]

const SCENARIO_ICON = {
  general_agent: Sparkles,
  research: FlaskConical,
  enterprise: ShieldCheck,
  learning_tutor: BookOpen,
} as const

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

function groupConversationsByTime(
  items: ConversationItem[]
): Array<{ label: string; items: ConversationItem[] }> {
  const now = new Date()
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  const startOfYesterday = startOfToday - 86_400_000
  const startOfWeek = startOfToday - 6 * 86_400_000

  const buckets: Record<string, ConversationItem[]> = {
    今天: [],
    昨天: [],
    近7天: [],
    更早: [],
  }

  for (const item of items) {
    const ts = Date.parse(item.updated_at || item.created_at || '')
    if (Number.isNaN(ts) || ts >= startOfToday) {
      buckets['今天'].push(item)
    } else if (ts >= startOfYesterday) {
      buckets['昨天'].push(item)
    } else if (ts >= startOfWeek) {
      buckets['近7天'].push(item)
    } else {
      buckets['更早'].push(item)
    }
  }

  return Object.entries(buckets)
    .filter(([, list]) => list.length > 0)
    .map(([label, list]) => ({ label, items: list }))
}

export function Sidebar() {
  const {
    scenarios,
    conversations,
    activeConversationId,
    sessions,
    runningMap,
    sidebarOpen,
    searchQuery,
    setSearchQuery,
    selectConversation,
    newConversation,
    switchScenario,
    renameConversation,
    removeConversation,
    toggleSidebar,
  } = useChatStore()

  const [editingId, setEditingId] = useState<string | null>(null)
  const [editTitle, setEditTitle] = useState('')

  const groupedConversations = useMemo(
    () => groupConversationsByTime(conversations),
    [conversations]
  )

  if (!sidebarOpen) return null

  const scenarioOptions = scenarios.length > 0 ? scenarios : FALLBACK_SCENARIOS
  const activeSession = activeConversationId ? sessions[activeConversationId] : undefined
  const activeMode = activeSession?.mode || scenarioOptions[0]?.id || 'general_agent'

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
      <aside className="fixed inset-y-0 left-[56px] z-30 md:static md:z-auto w-[256px] shrink-0 h-full flex flex-col bg-[var(--bg-sidebar)] shadow-xl md:shadow-none select-none">
        {/* Top: Wordmark + Primary Action + Search */}
        <div className="px-3.5 pt-4 pb-3">
          <div className="flex items-center justify-between mb-3 px-0.5">
            <span className="text-[16px] font-semibold tracking-[-0.02em] text-[#111214]">
              研枢
            </span>
            <span className="text-[13px] text-[var(--text-muted)] tabular-nums">
              {conversations.length} 条会话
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
              placeholder="搜索历史对话"
              className="w-full h-8 pl-8 pr-2.5 rounded-[8px] bg-white border border-[var(--border-subtle)] text-[13px] text-[#111214] placeholder:text-[var(--text-muted)] focus:outline-none focus:border-[#111214] transition-colors duration-150"
            />
          </div>
        </div>

        {/* Scrollable body: Structured Scenarios + Time-Grouped History */}
        <div className="flex-1 overflow-y-auto px-2 pb-4">
          {/* Section 1: Scenario modes (direct 1-click switching, Quire / Status-list style) */}
          <div className="px-2 pt-1 pb-1.5 text-[13px] font-medium text-[var(--text-muted)]">
            场景模式
          </div>
          <div className="space-y-0.5 mb-4">
            {scenarioOptions.map((opt) => {
              const Icon =
                SCENARIO_ICON[opt.id as keyof typeof SCENARIO_ICON] || Sparkles
              const isSelected =
                activeMode === opt.id || (opt.aliases || []).includes(activeMode)

              return (
                <button
                  key={opt.id}
                  type="button"
                  title={opt.subtitle}
                  onClick={() => {
                    void switchScenario(opt.id)
                    closeOnMobile()
                  }}
                  className={`w-full flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-[8px] text-[13px] transition-colors duration-150 cursor-pointer text-left ${
                    isSelected
                      ? 'bg-[#e5e7eb] text-[#111214] font-medium'
                      : 'text-[var(--text-secondary)] hover:bg-[#eaecf0] hover:text-[#111214]'
                  }`}
                >
                  <span className="inline-flex items-center gap-2 min-w-0">
                    <Icon
                      className={`w-3.5 h-3.5 shrink-0 ${
                        isSelected ? 'text-[#111214]' : 'text-[var(--text-muted)]'
                      }`}
                    />
                    <span className="truncate">{opt.label}</span>
                  </span>
                  {isSelected && (
                    <span className="w-1.5 h-1.5 rounded-full bg-[#111214] shrink-0" />
                  )}
                </button>
              )
            })}
          </div>

          <div className="mx-2 mb-3 border-t border-[var(--border-subtle)]" />

          {/* Section 2: Time-grouped Conversations */}
          {groupedConversations.length === 0 ? (
            <div className="px-3 py-6 text-center text-[13px] text-[var(--text-muted)]">
              暂无历史对话
            </div>
          ) : (
            <div className="space-y-3.5">
              {groupedConversations.map((group) => (
                <div key={group.label}>
                  <div className="px-2 pb-1 flex items-center justify-between text-[13px] font-medium text-[var(--text-muted)]">
                    <span>{group.label}</span>
                    <span className="tabular-nums text-[13px] text-[#9ca3af]">
                      {group.items.length}
                    </span>
                  </div>
                  <div className="space-y-0.5">
                    {group.items.map((conv) => {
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
                          className={`group relative flex items-center gap-2 px-2.5 py-1.5 rounded-[8px] text-[13px] cursor-pointer transition-colors duration-150 ${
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
                    })}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </aside>
    </>
  )
}
