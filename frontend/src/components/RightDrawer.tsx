import { useEffect, useRef, useState } from 'react'
import { ExternalLink, FileText, FolderOpen, Loader2, X } from 'lucide-react'
import {
  getDocumentExcerpt,
  listWorkspaceFiles,
  readWorkspaceFile,
} from '../api/client'
import type { DocumentExcerptResponse, WorkspaceFileItem } from '../api/types'
import { useChatStore } from '../store/chatStore'

export function RightDrawer() {
  const { drawer, closeDrawer } = useChatStore()
  const [width, setWidth] = useState(420)
  const draggingRef = useRef(false)

  // Citation state
  const [excerptLoading, setExcerptLoading] = useState(false)
  const [excerptData, setExcerptData] = useState<DocumentExcerptResponse | null>(null)
  const [excerptError, setExcerptError] = useState<string | null>(null)

  // File / workspace state
  const [wsFiles, setWsFiles] = useState<WorkspaceFileItem[]>([])
  const [selectedWsFile, setSelectedWsFile] = useState<string | null>(null)
  const [wsContent, setWsContent] = useState<{
    kind?: string
    content?: string
    data_url?: string
    error?: string
  } | null>(null)
  const [fileLoading, setFileLoading] = useState(false)

  // Drag resize handlers
  useEffect(() => {
    const onMove = (e: MouseEvent) => {
      if (!draggingRef.current) return
      const next = Math.min(720, Math.max(320, window.innerWidth - e.clientX))
      setWidth(next)
    }
    const onUp = () => {
      draggingRef.current = false
    }
    window.addEventListener('mousemove', onMove)
    window.addEventListener('mouseup', onUp)
    return () => {
      window.removeEventListener('mousemove', onMove)
      window.removeEventListener('mouseup', onUp)
    }
  }, [])

  // Load citation excerpt when drawer opens in citation mode
  useEffect(() => {
    if (!drawer.open || drawer.tab !== 'citation') return
    let cancelled = false
    setExcerptLoading(true)
    setExcerptError(null)
    setExcerptData(null)
    void getDocumentExcerpt(drawer.docRef, { page: drawer.page, chunk: drawer.chunk })
      .then((res) => {
        if (!cancelled) setExcerptData(res)
      })
      .catch((err) => {
        if (!cancelled) setExcerptError(err instanceof Error ? err.message : '加载原文片段失败')
      })
      .finally(() => {
        if (!cancelled) setExcerptLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [drawer])

  // Load file preview or workspace files when drawer opens in file mode
  useEffect(() => {
    if (!drawer.open || drawer.tab !== 'file') return
    let cancelled = false
    setWsContent(null)
    setExcerptData(null)
    setFileLoading(true)

    if (drawer.docId) {
      void getDocumentExcerpt(drawer.docId, { chunk: 0 })
        .then((res) => {
          if (!cancelled) setExcerptData(res)
        })
        .catch(() => {})
        .finally(() => {
          if (!cancelled) setFileLoading(false)
        })
    } else {
      void listWorkspaceFiles(drawer.conversationId)
        .then((res) => {
          if (cancelled) return
          const files = res.files || res.items || []
          setWsFiles(files)
          const target = drawer.workspaceFile || files[0]?.name || null
          setSelectedWsFile(target)
          if (target) {
            return readWorkspaceFile(drawer.conversationId, target).then((content) => {
              if (!cancelled) setWsContent(content)
            })
          }
        })
        .catch(() => {})
        .finally(() => {
          if (!cancelled) setFileLoading(false)
        })
    }
    return () => {
      cancelled = true
    }
  }, [drawer])

  if (!drawer.open) return null

  const openWorkspaceFile = async (cid: string, name: string) => {
    setSelectedWsFile(name)
    setFileLoading(true)
    try {
      const res = await readWorkspaceFile(cid, name)
      setWsContent(res)
    } catch {
      setWsContent({ error: '读取文件失败' })
    } finally {
      setFileLoading(false)
    }
  }

  const headerTitle =
    drawer.tab === 'citation'
      ? '引用溯源'
      : drawer.tab === 'trace'
        ? '执行轨迹'
        : drawer.docId
          ? drawer.filename || '文档预览'
          : '工作区产物'

  return (
    <aside
      style={{ '--drawer-w': `${width}px` } as React.CSSProperties}
      className="fixed inset-0 z-50 w-full md:static md:z-auto md:w-[var(--drawer-w)] md:shrink-0 h-full md:ml-2 md:rounded-[14px] border-0 md:border md:border-[var(--border-subtle)] bg-white md:shadow-[0_1px_2px_rgba(17,18,20,0.03)] flex flex-col overflow-hidden"
    >
      {/* Draggable left resize handle (desktop only) */}
      <div
        onMouseDown={() => {
          draggingRef.current = true
        }}
        title="拖拽调整宽度"
        className="hidden md:block absolute left-0 top-0 bottom-0 w-1.5 cursor-col-resize hover:bg-[var(--border-strong)]/60 transition-colors duration-150"
      />

      {/* Drawer header */}
      <div className="h-[48px] shrink-0 px-4 border-b border-[var(--border-subtle)] flex items-center justify-between gap-2">
        <span className="text-[13px] font-semibold text-[#111214] truncate">
          {headerTitle}
        </span>
        <button
          type="button"
          onClick={closeDrawer}
          title="关闭"
          className="p-1 rounded-md text-[var(--text-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
        >
          <X className="w-4 h-4" />
        </button>
      </div>

      {/* Drawer body */}
      <div className="flex-1 overflow-y-auto p-4 text-[13.5px]">
        {drawer.tab === 'citation' && (
          <div className="space-y-3">
            {excerptLoading ? (
              <div className="flex items-center gap-2 text-[var(--text-muted)] py-8 justify-center">
                <Loader2 className="w-4 h-4 animate-spin" />
                <span>正在加载原文片段…</span>
              </div>
            ) : excerptData?.target ? (
              <>
                <div className="flex items-center justify-between gap-2 pb-2 border-b border-[var(--border-subtle)]">
                  <div className="min-w-0">
                    <div className="font-medium text-[var(--text-primary)] truncate">
                      {excerptData.document.title || excerptData.document.filename}
                    </div>
                    <div className="text-[12px] text-[var(--text-muted)] mt-0.5">
                      {excerptData.target.page ? `第 ${excerptData.target.page} 页 · ` : ''}
                      分块 #{excerptData.target.chunk_index}
                    </div>
                  </div>
                  <a
                    href={`/documents/${excerptData.document.id}/file`}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-1 text-[12px] text-[var(--cite-text)] hover:underline shrink-0"
                  >
                    <span>原文件</span>
                    <ExternalLink className="w-3 h-3" />
                  </a>
                </div>

                {excerptData.before.map((c) => (
                  <div
                    key={`b-${c.chunk_index}`}
                    className="p-3 rounded-lg bg-[var(--bg-canvas)] text-[13px] leading-relaxed text-[var(--text-muted)] whitespace-pre-wrap"
                  >
                    {c.content}
                  </div>
                ))}

                <div className="p-3.5 rounded-[10px] bg-[var(--bg-subtle)] border-l-[3px] border-[#111214] text-[13px] leading-[1.72] text-[#111214] whitespace-pre-wrap">
                  {excerptData.target.content}
                </div>

                {excerptData.after.map((c) => (
                  <div
                    key={`a-${c.chunk_index}`}
                    className="p-3 rounded-lg bg-[var(--bg-canvas)] text-[13px] leading-relaxed text-[var(--text-muted)] whitespace-pre-wrap"
                  >
                    {c.content}
                  </div>
                ))}
              </>
            ) : drawer.fallback?.content ? (
              <div className="space-y-2">
                <div className="font-medium text-[var(--text-primary)]">
                  {drawer.fallback.doc_title || drawer.anchorKey}
                </div>
                <div className="p-3.5 rounded-lg bg-amber-50/80 border border-amber-200 leading-[1.72] whitespace-pre-wrap">
                  {drawer.fallback.content}
                </div>
              </div>
            ) : (
              <div className="text-[var(--text-muted)] py-6 text-center">
                {excerptError || '未找到对应原文片段'}
              </div>
            )}
          </div>
        )}

        {drawer.tab === 'file' && (
          <div className="space-y-3">
            {drawer.docId ? (
              fileLoading ? (
                <div className="flex items-center gap-2 text-[var(--text-muted)] py-8 justify-center">
                  <Loader2 className="w-4 h-4 animate-spin" />
                  <span>正在加载文档预览…</span>
                </div>
              ) : (
                <div className="space-y-3">
                  <div className="flex items-center justify-between pb-2 border-b border-[var(--border-subtle)]">
                    <span className="font-medium truncate">
                      {excerptData?.document.title || drawer.filename}
                    </span>
                    <a
                      href={`/documents/${drawer.docId}/file`}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1 text-[12px] text-[var(--cite-text)] hover:underline shrink-0"
                    >
                      <span>打开原文件</span>
                      <ExternalLink className="w-3 h-3" />
                    </a>
                  </div>
                  {excerptData?.target ? (
                    <div className="p-3 rounded-lg bg-[var(--bg-canvas)] border border-[var(--border-subtle)] text-[13px] leading-[1.7] whitespace-pre-wrap">
                      {[excerptData.target, ...excerptData.after]
                        .map((c) => c.content)
                        .join('\n\n')}
                    </div>
                  ) : (
                    <div className="text-[12.5px] text-[var(--text-muted)]">
                      该文档暂未生成文本分块，可点击右上角打开原文件查看。
                    </div>
                  )}
                </div>
              )
            ) : (
              <div className="space-y-3">
                {wsFiles.length === 0 && !fileLoading ? (
                  <div className="py-10 text-center text-[var(--text-muted)] space-y-1.5">
                    <FolderOpen className="w-6 h-6 mx-auto opacity-50" />
                    <div>当前会话暂无工作区产物</div>
                  </div>
                ) : (
                  <>
                    <div className="flex flex-wrap gap-1.5 pb-2 border-b border-[var(--border-subtle)]">
                      {wsFiles.map((f) => (
                        <button
                          key={f.name}
                          type="button"
                          onClick={() => void openWorkspaceFile(drawer.conversationId, f.name)}
                          className={`inline-flex items-center gap-1 px-2.5 py-1 rounded-md text-[12px] border cursor-pointer ${
                            selectedWsFile === f.name
                              ? 'border-[var(--accent)] bg-[var(--accent)] text-white'
                              : 'border-[var(--border-subtle)] bg-[var(--bg-canvas)] text-[var(--text-primary)] hover:bg-[var(--bg-hover)]'
                          }`}
                        >
                          <FileText className="w-3 h-3" />
                          <span>{f.name}</span>
                        </button>
                      ))}
                    </div>

                    {fileLoading ? (
                      <div className="flex items-center gap-2 text-[var(--text-muted)] py-6 justify-center">
                        <Loader2 className="w-4 h-4 animate-spin" />
                        <span>正在读取文件…</span>
                      </div>
                    ) : wsContent?.data_url ? (
                      <img
                        src={wsContent.data_url}
                        alt={selectedWsFile || '预览图片'}
                        className="max-w-full rounded-lg border border-[var(--border-subtle)]"
                      />
                    ) : wsContent?.content ? (
                      <pre className="p-3 rounded-lg bg-[var(--bg-canvas)] border border-[var(--border-subtle)] font-mono text-[12px] leading-relaxed overflow-x-auto whitespace-pre-wrap">
                        {wsContent.content}
                      </pre>
                    ) : wsContent?.error ? (
                      <div className="text-[var(--err-text)] text-[12.5px]">{wsContent.error}</div>
                    ) : null}
                  </>
                )}
              </div>
            )}
          </div>
        )}

        {drawer.tab === 'trace' && (() => {
          const base = (
            (window as unknown as { __AGENTLENS_PUBLIC_URL?: string }).__AGENTLENS_PUBLIC_URL ||
            'http://127.0.0.1:8800'
          ).replace(/\/+$/, '')
          const traceUrl = `${base}/traces/${encodeURIComponent(drawer.traceId)}?embed=1&project=yanshu`
          return (
            <div className="h-full -m-4">
              <iframe
                title="执行轨迹"
                src={traceUrl}
                className="w-full h-full border-0"
              />
            </div>
          )
        })()}
      </div>
    </aside>
  )
}
