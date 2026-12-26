import { useEffect, useRef, useState } from 'react'
import {
  BookOpen,
  Cpu,
  FlaskConical,
  LayoutGrid,
  LogOut,
  MessageSquareText,
  Settings,
  User,
} from 'lucide-react'
import { getCurrentUser, type CurrentUserInfo } from '../api/client'

const MORE_LINKS = [
  { href: '/search', label: '外部检索' },
  { href: '/wiki', label: '知识卡片' },
  { href: '/library', label: '知识库洞察' },
  { href: '/knowledge-graph', label: '知识图谱' },
  { href: '/notes', label: '我的笔记' },
  { href: '/bookmarks', label: '收藏夹' },
  { href: '/dashboard', label: '仪表盘' },
]

export function AppRail() {
  const [user, setUser] = useState<CurrentUserInfo | null>(null)
  const [moreOpen, setMoreOpen] = useState(false)
  const [userOpen, setUserOpen] = useState(false)
  const moreRef = useRef<HTMLDivElement>(null)
  const userRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    let cancelled = false
    void getCurrentUser()
      .then((u) => {
        if (!cancelled) setUser(u)
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    const onClickOutside = (e: MouseEvent) => {
      if (moreRef.current && !moreRef.current.contains(e.target as Node)) {
        setMoreOpen(false)
      }
      if (userRef.current && !userRef.current.contains(e.target as Node)) {
        setUserOpen(false)
      }
    }
    const onEsc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setMoreOpen(false)
        setUserOpen(false)
      }
    }
    document.addEventListener('mousedown', onClickOutside)
    document.addEventListener('keydown', onEsc)
    return () => {
      document.removeEventListener('mousedown', onClickOutside)
      document.removeEventListener('keydown', onEsc)
    }
  }, [])

  const isStaff = user?.role === 'teacher' || user?.role === 'admin'
  const avatarChar = user
    ? (user.username || user.email || 'U').trim().charAt(0).toUpperCase() || 'U'
    : ''

  const itemBase =
    'relative w-[40px] h-[40px] rounded-[10px] flex items-center justify-center transition-[background-color,color] duration-150 no-underline cursor-pointer select-none'
  const itemActive =
    'bg-[var(--rail-active)] text-[var(--rail-fg-active)] ring-1 ring-white/10'
  const itemIdle =
    'bg-transparent text-[var(--rail-fg)] hover:bg-[var(--rail-hover)] hover:text-white'

  return (
    <nav
      aria-label="主导航"
      className="w-[56px] shrink-0 h-full bg-[var(--rail-bg)] border-r border-[var(--rail-border)] py-3.5 flex flex-col items-center justify-between z-40"
    >
      {/* Top: Inverted crisp white Brand Mark + Primary Navigation */}
      <div className="flex flex-col items-center gap-2">
        <a
          href="/studio"
          title="研枢工作台"
          aria-label="研枢工作台"
          className="w-[34px] h-[34px] mb-3 rounded-[9px] bg-white text-[#111214] flex items-center justify-center hover:opacity-90 transition-opacity duration-150 no-underline shrink-0"
        >
          <Cpu className="w-[18px] h-[18px]" strokeWidth={2.1} />
        </a>

        <a href="/studio" title="工作台" aria-label="工作台" className={`${itemBase} ${itemActive}`}>
          <MessageSquareText className="w-[18px] h-[18px]" strokeWidth={1.85} />
        </a>

        <a href="/documents" title="知识库" aria-label="知识库" className={`${itemBase} ${itemIdle}`}>
          <BookOpen className="w-[18px] h-[18px]" strokeWidth={1.75} />
        </a>

        <a href="/eval" title="评测中心" aria-label="评测中心" className={`${itemBase} ${itemIdle}`}>
          <FlaskConical className="w-[18px] h-[18px]" strokeWidth={1.75} />
        </a>

        <div className="relative" ref={moreRef}>
          <button
            type="button"
            title="更多功能"
            aria-label="更多功能"
            aria-expanded={moreOpen}
            onClick={() => {
              setMoreOpen((v) => !v)
              setUserOpen(false)
            }}
            className={`${itemBase} ${moreOpen ? itemActive : itemIdle}`}
          >
            <LayoutGrid className="w-[18px] h-[18px]" strokeWidth={1.75} />
          </button>

          {moreOpen && (
            <div className="absolute left-[calc(100%+10px)] top-0 w-[168px] max-h-[calc(100vh-140px)] overflow-y-auto rounded-[11px] border border-[var(--border-subtle)] bg-white shadow-[0_12px_32px_rgba(17,18,20,0.12)] p-1.5 z-50">
              {MORE_LINKS.map((item) => (
                <a
                  key={item.href}
                  href={item.href}
                  className="block px-2.5 py-1.5 rounded-[7px] text-[13px] text-[var(--text-primary)] hover:bg-[var(--bg-subtle)] transition-colors duration-150 no-underline"
                >
                  {item.label}
                </a>
              ))}
              {isStaff && (
                <>
                  <div className="my-1 border-t border-[var(--border-subtle)]" />
                  <a
                    href="/teacher/resources"
                    className="block px-2.5 py-1.5 rounded-[7px] text-[13px] text-[var(--text-primary)] hover:bg-[var(--bg-subtle)] transition-colors duration-150 no-underline"
                  >
                    资料管理
                  </a>
                  <a
                    href="/teacher/students"
                    className="block px-2.5 py-1.5 rounded-[7px] text-[13px] text-[var(--text-primary)] hover:bg-[var(--bg-subtle)] transition-colors duration-150 no-underline"
                  >
                    学生列表
                  </a>
                </>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Bottom: Settings + Account */}
      <div className="flex flex-col items-center gap-2">
        <a href="/settings" title="设置" aria-label="设置" className={`${itemBase} ${itemIdle}`}>
          <Settings className="w-[18px] h-[18px]" strokeWidth={1.75} />
        </a>

        <div className="relative" ref={userRef}>
          <button
            type="button"
            title={user?.username || '账户'}
            aria-label="账户菜单"
            aria-expanded={userOpen}
            onClick={() => {
              setUserOpen((v) => !v)
              setMoreOpen(false)
            }}
            className="w-[34px] h-[34px] mt-1 rounded-full bg-[#272930] hover:bg-[#343741] text-white text-[13px] font-semibold flex items-center justify-center ring-1 ring-white/15 transition-colors duration-150 cursor-pointer select-none"
          >
            {avatarChar || <User className="w-4 h-4 text-white/80" />}
          </button>

          {userOpen && (
            <div className="absolute left-[calc(100%+10px)] bottom-0 w-[196px] rounded-[11px] border border-[var(--border-subtle)] bg-white shadow-[0_12px_32px_rgba(17,18,20,0.12)] p-1.5 z-50">
              <div className="px-2.5 py-2 border-b border-[var(--border-subtle)] mb-1">
                <div className="text-[13px] font-semibold text-[var(--text-primary)] truncate">
                  {user?.username || '账户'}
                </div>
                {user?.email && (
                  <div className="text-[13px] text-[var(--text-muted)] truncate mt-0.5">
                    {user.email}
                  </div>
                )}
              </div>
              <a
                href="/auth/profile"
                className="flex items-center gap-2 px-2.5 py-1.5 rounded-[7px] text-[13px] text-[var(--text-primary)] hover:bg-[var(--bg-subtle)] transition-colors duration-150 no-underline"
              >
                <User className="w-3.5 h-3.5 text-[var(--text-muted)]" />
                <span>个人资料</span>
              </a>
              <div className="my-1 border-t border-[var(--border-subtle)]" />
              <form action="/auth/logout" method="post">
                <button
                  type="submit"
                  className="w-full flex items-center gap-2 px-2.5 py-1.5 rounded-[7px] text-[13px] text-[var(--err-text)] hover:bg-[var(--bg-subtle)] transition-colors duration-150 cursor-pointer text-left"
                >
                  <LogOut className="w-3.5 h-3.5" />
                  <span>退出登录</span>
                </button>
              </form>
            </div>
          )}
        </div>
      </div>
    </nav>
  )
}
