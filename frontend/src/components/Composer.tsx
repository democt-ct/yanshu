import { useEffect, useRef, useState } from 'react'
import {
  ArrowUp,
  BookOpen,
  Check,
  ChevronDown,
  FileText,
  Globe,
  Layers,
  Loader2,
  Plus,
  Square,
  Upload,
  X,
} from 'lucide-react'
import { listDocuments } from '../api/client'
import type { AttachedDocument, ScenarioInfo } from '../api/types'
import { useChatStore } from '../store/chatStore'

const FALLBACK_SCENARIOS: ScenarioInfo[] = [
  { id: 'general_agent', label: '通用助手', subtitle: '通用问答、联网与文档检索及代码辅助', manifest_hash: '' },
  { id: 'research', label: '科研工作', subtitle: '论文检索、文献精读、科研绘图与综述分析', manifest_hash: '' },
  { id: 'enterprise', label: '企业核查', subtitle: '招投标与合同合规核查、原表沙箱验算与强引用溯源', manifest_hash: '' },
  { id: 'learning_tutor', label: '架构教学', subtitle: '第一性原理拆解、生活直觉类比与费曼反问式精讲', manifest_hash: '' },
]

interface ComposerProps {
  variant?: 'dock' | 'welcome'
}

export function Composer({ variant = 'dock' }: ComposerProps) {
  const isWelcome = variant === 'welcome'
  const {
    scenarios,
    activeConversationId,
    sessions,
    newConversation,
    switchScenario,
    toggleIncludeWeb,
    setDraft,
    sendMessage,
    stopCurrent,
    attachDocument,
    detachDocument,
    uploadFile,
    setDrawer,
  } = useChatStore()

  const [fileMenuOpen, setFileMenuOpen] = useState(false)
  const [scenarioMenuOpen, setScenarioMenuOpen] = useState(false)
  const [kbDocs, setKbDocs] = useState<AttachedDocument[]>([])
  const [kbQuery, setKbQuery] = useState('')
  const [uploading, setUploading] = useState(false)
  const [dragActive, setDragActive] = useState(false)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement | null>(null)
  const toolbarRef = useRef<HTMLDivElement | null>(null)

  const scenarioOptions = scenarios.length > 0 ? scenarios : FALLBACK_SCENARIOS
  const session = activeConversationId ? sessions[activeConversationId] : undefined
  const draft = session?.draft || ''
  const isStreaming = Boolean(session?.isStreaming)
  const attachedDocs = session?.attachedDocs || []
  const currentMode = session?.mode || scenarioOptions[0]?.id || 'general_agent'
  const currentScenario =
    scenarioOptions.find(
      (s) => s.id === currentMode || (s.aliases || []).includes(currentMode)
    ) || scenarioOptions[0]
  const includeWeb = session?.includeWeb ?? false

  useEffect(() => {
    if (!fileMenuOpen) return
    let cancelled = false
    void listDocuments(kbQuery, 30)
      .then((res) => {
        if (!cancelled) setKbDocs(res.documents || [])
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [fileMenuOpen, kbQuery])

  // Close popovers when clicking outside
  useEffect(() => {
    if (!fileMenuOpen && !scenarioMenuOpen) return
    const handleOutside = (e: MouseEvent) => {
      if (toolbarRef.current && !toolbarRef.current.contains(e.target as Node)) {
        setFileMenuOpen(false)
        setScenarioMenuOpen(false)
      }
    }
    document.addEventListener('mousedown', handleOutside)
    return () => document.removeEventListener('mousedown', handleOutside)
  }, [fileMenuOpen, scenarioMenuOpen])

  // Auto-resize textarea
  useEffect(() => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`
  }, [draft])

  const ensureConversation = async (): Promise<string> => {
    if (activeConversationId) return activeConversationId
    return newConversation(currentMode)
  }

  const handleFiles = async (files: FileList | null) => {
    if (!files || files.length === 0) return
    setErrorMsg(null)
    setUploading(true)
    try {
      const cid = await ensureConversation()
      for (const file of Array.from(files)) {
        await uploadFile(cid, file)
      }
      setFileMenuOpen(false)
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : '文件上传失败')
    } finally {
      setUploading(false)
      if (fileInputRef.current) fileInputRef.current.value = ''
    }
  }

  const handlePickKbDoc = async (doc: AttachedDocument) => {
    setErrorMsg(null)
    try {
      const cid = await ensureConversation()
      await attachDocument(cid, doc)
      setFileMenuOpen(false)
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : '关联文档失败')
    }
  }

  const handleSend = () => {
    if (!draft.trim() || isStreaming) return
    setErrorMsg(null)
    void sendMessage()
  }

  const handleToggleWeb = async () => {
    if (activeConversationId) {
      toggleIncludeWeb(activeConversationId)
      return
    }
    const cid = await ensureConversation()
    toggleIncludeWeb(cid)
  }

  const popoverPos = isWelcome ? 'top-full mt-2' : 'bottom-full mb-2'

  return (
    <div
      className={
        isWelcome
          ? 'w-full'
          : 'shrink-0 border-t border-[var(--border-subtle)] bg-white px-4 py-3.5'
      }
    >
      <div
        ref={toolbarRef}
        className={`${isWelcome ? 'max-w-[700px]' : 'max-w-[760px]'} w-full mx-auto relative`}
      >
        {/* Floating attached file tags (ONLY shown when >=1 file attached) */}
        {attachedDocs.length > 0 && (
          <div className="mb-2 flex flex-wrap gap-1.5">
            {attachedDocs.map((doc) => (
              <div
                key={doc.id}
                className="inline-flex items-center gap-1.5 pl-2.5 pr-1.5 py-1 rounded-md border border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[12px] text-[var(--text-primary)]"
              >
                <button
                  type="button"
                  onClick={() => {
                    if (activeConversationId) {
                      setDrawer({
                        open: true,
                        tab: 'file',
                        conversationId: activeConversationId,
                        docId: doc.id,
                        filename: doc.filename,
                      })
                    }
                  }}
                  className="inline-flex items-center gap-1.5 hover:underline cursor-pointer"
                >
                  <FileText className="w-3.5 h-3.5 text-[var(--text-muted)]" />
                  <span className="max-w-[180px] truncate">{doc.filename || doc.title}</span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    if (activeConversationId) void detachDocument(activeConversationId, doc.id)
                  }}
                  title="取消本次关联"
                  className="p-0.5 rounded hover:bg-[var(--bg-hover)] text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
                >
                  <X className="w-3 h-3" />
                </button>
              </div>
            ))}
          </div>
        )}

        {/* Popover menu for + 资料 */}
        {fileMenuOpen && (
          <div className={`absolute ${popoverPos} left-0 w-80 rounded-xl border border-[var(--border-strong)] bg-[var(--bg-surface)] shadow-lg z-30 overflow-hidden`}>
            <div className="p-2 border-b border-[var(--border-subtle)]">
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                className="w-full px-3 py-2 rounded-lg hover:bg-[var(--bg-hover)] text-[13px] text-[var(--text-primary)] flex items-center gap-2 cursor-pointer"
              >
                <Upload className="w-4 h-4 text-[var(--text-secondary)]" />
                <span>上传本地文件（PDF / Word / 表格）</span>
              </button>
            </div>
            <div className="p-2.5">
              <div className="flex items-center gap-1.5 text-[11.5px] font-medium text-[var(--text-muted)] mb-1.5">
                <BookOpen className="w-3.5 h-3.5" />
                <span>从知识库选择</span>
              </div>
              <input
                type="text"
                value={kbQuery}
                onChange={(e) => setKbQuery(e.target.value)}
                placeholder="筛选知识库文档…"
                className="w-full h-7 px-2 mb-2 rounded border border-[var(--border-subtle)] text-[12px] bg-[var(--bg-canvas)] focus:outline-none focus:border-[var(--border-strong)]"
              />
              <div className="max-h-48 overflow-y-auto space-y-0.5">
                {kbDocs.length === 0 ? (
                  <div className="py-4 text-center text-[12px] text-[var(--text-muted)]">
                    暂无可选文档
                  </div>
                ) : (
                  kbDocs.map((doc) => {
                    const already = attachedDocs.some((d) => d.id === doc.id)
                    return (
                      <button
                        key={doc.id}
                        type="button"
                        disabled={already}
                        onClick={() => void handlePickKbDoc(doc)}
                        className={`w-full px-2 py-1.5 rounded text-left text-[12.5px] flex items-center justify-between gap-2 ${
                          already
                            ? 'text-[var(--text-muted)] cursor-default'
                            : 'hover:bg-[var(--bg-hover)] text-[var(--text-primary)] cursor-pointer'
                        }`}
                      >
                        <span className="truncate">{doc.title || doc.filename}</span>
                        <span className="text-[11px] text-[var(--text-muted)] shrink-0">
                          {already ? '已挂载' : doc.file_type.toUpperCase()}
                        </span>
                      </button>
                    )
                  })
                )}
              </div>
            </div>
          </div>
        )}

        {/* Popover menu for scenario selector */}
        {scenarioMenuOpen && (
          <div className={`absolute ${popoverPos} left-0 w-80 max-w-[calc(100vw-2rem)] rounded-xl border border-[var(--border-strong)] bg-[var(--bg-surface)] shadow-lg z-30 p-1.5`}>
            <div className="px-2.5 py-1.5 text-[11.5px] font-medium text-[var(--text-muted)]">
              切换场景模式
            </div>
            <div className="max-h-72 overflow-y-auto space-y-0.5">
              {scenarioOptions.map((opt) => {
                const active =
                  currentMode === opt.id || (opt.aliases || []).includes(currentMode)
                return (
                  <button
                    key={opt.id}
                    type="button"
                    onClick={() => {
                      setScenarioMenuOpen(false)
                      void switchScenario(opt.id)
                    }}
                    className={`w-full px-2.5 py-2 rounded-lg text-left flex items-start justify-between gap-2 transition-colors cursor-pointer ${
                      active
                        ? 'bg-[var(--bg-subtle)] text-[var(--text-primary)]'
                        : 'hover:bg-[var(--bg-hover)] text-[var(--text-primary)]'
                    }`}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="text-[13px] font-medium leading-snug">{opt.label}</div>
                      {opt.subtitle && (
                        <div className="text-[11.5px] text-[var(--text-muted)] leading-snug mt-0.5 line-clamp-1">
                          {opt.subtitle}
                        </div>
                      )}
                    </div>
                    {active && (
                      <Check className="w-4 h-4 text-[var(--accent)] shrink-0 mt-0.5" />
                    )}
                  </button>
                )
              })}
            </div>
          </div>
        )}

        <input
          ref={fileInputRef}
          type="file"
          multiple
          className="hidden"
          onChange={(e) => void handleFiles(e.target.files)}
        />

        {/* Two-layer unified input card with drag-and-drop */}
        <div
          onDragOver={(e) => {
            e.preventDefault()
            setDragActive(true)
          }}
          onDragLeave={() => setDragActive(false)}
          onDrop={(e) => {
            e.preventDefault()
            setDragActive(false)
            void handleFiles(e.dataTransfer.files)
          }}
          className={`rounded-[16px] border bg-white transition-[border-color,box-shadow] duration-150 ${
            isWelcome
              ? 'shadow-[0_2px_16px_rgba(17,18,20,0.05)]'
              : 'shadow-[0_1px_4px_rgba(17,18,20,0.03)]'
          } ${
            dragActive
              ? 'border-[#111214] ring-2 ring-[#111214]/15'
              : 'border-[var(--border-strong)] focus-within:border-[#111214] focus-within:ring-2 focus-within:ring-[#111214]/8'
          }`}
        >
          {/* Upper layer: auto-resizing textarea */}
          <textarea
            ref={textareaRef}
            rows={1}
            value={draft}
            onChange={(e) => {
              const val = e.target.value
              if (activeConversationId) {
                setDraft(activeConversationId, val)
              } else {
                void newConversation(currentMode).then((cid) => setDraft(cid, val))
              }
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                handleSend()
              }
            }}
            placeholder="输入问题或任务，Enter 发送，Shift + Enter 换行"
            className="w-full px-4 pt-3.5 pb-2 bg-transparent resize-none text-[15px] leading-relaxed text-[var(--text-primary)] placeholder:text-[var(--text-muted)] focus:outline-none max-h-[180px]"
          />

          {/* Lower layer: compact toolbar */}
          <div className="px-3 pb-3 pt-1 flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 flex-wrap min-w-0">
              {/* 1. + 资料 */}
              <button
                type="button"
                onClick={() => {
                  setScenarioMenuOpen(false)
                  setFileMenuOpen((v) => !v)
                }}
                disabled={uploading}
                className="h-8 px-2.5 rounded-[8px] border border-[var(--border-subtle)] bg-white hover:bg-[var(--bg-subtle)] text-[13px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] inline-flex items-center gap-1.5 transition-colors duration-150 cursor-pointer"
              >
                {uploading ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Plus className="w-3.5 h-3.5" />
                )}
                <span>{uploading ? '上传中…' : '资料'}</span>
              </button>

              {/* 2. Scenario dropdown selector */}
              <button
                type="button"
                onClick={() => {
                  setFileMenuOpen(false)
                  setScenarioMenuOpen((v) => !v)
                }}
                title={currentScenario?.subtitle || '切换场景模式'}
                className={`h-8 px-2.5 rounded-[8px] border text-[13px] inline-flex items-center gap-1.5 transition-colors duration-150 cursor-pointer ${
                  scenarioMenuOpen
                    ? 'border-[#111214] bg-[var(--bg-subtle)] text-[#111214]'
                    : 'border-[var(--border-subtle)] bg-white hover:bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:text-[#111214]'
                }`}
              >
                <Layers className="w-3.5 h-3.5 text-[var(--text-muted)]" />
                <span className="font-medium text-[#111214]">
                  {currentScenario?.label || '通用助手'}
                </span>
                <ChevronDown className="w-3.5 h-3.5 text-[var(--text-muted)]" />
              </button>

              {/* 3. Web search toggle pill (default off across all modes; user toggles freely) */}
              <button
                type="button"
                onClick={() => void handleToggleWeb()}
                title={includeWeb ? '联网搜索已开启（点击关闭）' : '联网搜索已关闭（点击开启）'}
                aria-pressed={includeWeb}
                className={`h-8 px-2.5 rounded-[8px] border text-[13px] inline-flex items-center gap-1.5 transition-colors duration-150 cursor-pointer ${
                  includeWeb
                    ? 'border-[#111214] bg-[#111214] text-white font-medium'
                    : 'border-[var(--border-subtle)] bg-white text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[#111214]'
                }`}
              >
                <Globe className="w-3.5 h-3.5" />
                <span>联网</span>
              </button>

              {errorMsg && (
                <span className="text-[13px] text-[var(--err-text)] truncate">{errorMsg}</span>
              )}
            </div>

            {isStreaming ? (
              <button
                type="button"
                onClick={() => void stopCurrent()}
                title="停止生成"
                className="h-8 px-3 rounded-[8px] bg-[#111214] text-white text-[13px] inline-flex items-center gap-1.5 hover:bg-[#262930] transition-colors duration-150 cursor-pointer shrink-0"
              >
                <Square className="w-3 h-3 fill-current" />
                <span>停止</span>
              </button>
            ) : (
              <button
                type="button"
                disabled={!draft.trim()}
                onClick={handleSend}
                title="发送"
                className={`h-8 w-8 rounded-[8px] inline-flex items-center justify-center transition-[background-color,color] duration-150 shrink-0 ${
                  draft.trim()
                    ? 'bg-[#111214] text-white hover:bg-[#262930] cursor-pointer'
                    : 'bg-[var(--bg-subtle)] text-[#9ca3af] cursor-not-allowed'
                }`}
              >
                <ArrowUp className="w-4 h-4" />
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
