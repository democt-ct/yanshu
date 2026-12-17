import { useEffect, useRef, useState } from 'react'
import { ArrowUp, BookOpen, FileText, Loader2, Plus, Square, Upload, X } from 'lucide-react'
import { listDocuments } from '../api/client'
import type { AttachedDocument } from '../api/types'
import { useChatStore } from '../store/chatStore'

export function Composer() {
  const {
    activeConversationId,
    sessions,
    newConversation,
    setDraft,
    sendMessage,
    stopCurrent,
    attachDocument,
    detachDocument,
    uploadFile,
    setDrawer,
  } = useChatStore()

  const [menuOpen, setMenuOpen] = useState(false)
  const [kbDocs, setKbDocs] = useState<AttachedDocument[]>([])
  const [kbQuery, setKbQuery] = useState('')
  const [uploading, setUploading] = useState(false)
  const [dragActive, setDragActive] = useState(false)
  const [errorMsg, setErrorMsg] = useState<string | null>(null)
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement | null>(null)

  const session = activeConversationId ? sessions[activeConversationId] : undefined
  const draft = session?.draft || ''
  const isStreaming = Boolean(session?.isStreaming)
  const attachedDocs = session?.attachedDocs || []

  useEffect(() => {
    if (!menuOpen) return
    let cancelled = false
    void listDocuments(kbQuery, 30)
      .then((res) => {
        if (!cancelled) setKbDocs(res.documents || [])
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [menuOpen, kbQuery])

  // Auto-resize textarea
  useEffect(() => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`
  }, [draft])

  const ensureConversation = async (): Promise<string> => {
    if (activeConversationId) return activeConversationId
    return newConversation('agent')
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
      setMenuOpen(false)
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
      setMenuOpen(false)
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : '关联文档失败')
    }
  }

  const handleSend = () => {
    if (!draft.trim() || isStreaming) return
    setErrorMsg(null)
    void sendMessage()
  }

  return (
    <div className="shrink-0 border-t border-[var(--border-subtle)] bg-[var(--bg-canvas)] px-4 py-3">
      <div className="max-w-[780px] mx-auto relative">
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
        {menuOpen && (
          <div className="absolute bottom-full left-0 mb-2 w-80 rounded-xl border border-[var(--border-strong)] bg-[var(--bg-surface)] shadow-lg z-30 overflow-hidden">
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

        <input
          ref={fileInputRef}
          type="file"
          multiple
          className="hidden"
          onChange={(e) => void handleFiles(e.target.files)}
        />

        {/* Input box with drag-and-drop */}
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
          className={`rounded-xl border bg-[var(--bg-surface)] transition-colors ${
            dragActive
              ? 'border-[var(--run-dot)] ring-2 ring-blue-100'
              : 'border-[var(--border-strong)] focus-within:border-[var(--accent)]'
          }`}
        >
          <textarea
            ref={textareaRef}
            rows={1}
            value={draft}
            onChange={(e) => {
              const val = e.target.value
              if (activeConversationId) {
                setDraft(activeConversationId, val)
              } else {
                void newConversation('agent').then((cid) => setDraft(cid, val))
              }
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                handleSend()
              }
            }}
            placeholder="输入问题或任务，Enter 发送，Shift + Enter 换行（支持拖拽文件）"
            className="w-full px-4 pt-3 pb-2 bg-transparent resize-none text-[14.5px] leading-relaxed text-[var(--text-primary)] placeholder:text-[var(--text-muted)] focus:outline-none max-h-[180px]"
          />

          <div className="px-2.5 pb-2.5 flex items-center justify-between">
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => setMenuOpen((v) => !v)}
                disabled={uploading}
                className="h-7 px-2.5 rounded-lg border border-[var(--border-subtle)] hover:bg-[var(--bg-hover)] text-[12.5px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] inline-flex items-center gap-1 transition-colors cursor-pointer"
              >
                {uploading ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Plus className="w-3.5 h-3.5" />
                )}
                <span>{uploading ? '上传中…' : '资料'}</span>
              </button>
              {errorMsg && <span className="text-[12px] text-[var(--err-text)]">{errorMsg}</span>}
            </div>

            {isStreaming ? (
              <button
                type="button"
                onClick={() => void stopCurrent()}
                title="停止生成"
                className="h-8 px-3 rounded-lg bg-[var(--accent)] text-white text-[12.5px] inline-flex items-center gap-1.5 hover:opacity-90 cursor-pointer"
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
                className={`h-8 w-8 rounded-lg inline-flex items-center justify-center transition-colors ${
                  draft.trim()
                    ? 'bg-[var(--accent)] text-white hover:opacity-90 cursor-pointer'
                    : 'bg-[var(--bg-subtle)] text-[var(--text-muted)] cursor-not-allowed'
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
