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

function RailActiveIndicator() {
  return (
    <span
      aria-hidden="true"
      className="absolute -left-[6px] top-[10px] bottom-[10px] w-[3px] rounded-r-[3px] bg-[#1c1917]"
    />
  )
}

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
  const avatarChar = (user?.username || user?.email || 'U').trim().charAt(0).toUpperCase() || 'U'

  const itemBase =
    'relative w-[44px] h-[44px] rounded-[9px] flex flex-col items-center justify-center gap-[2px] text-[10px] leading-[1.15] transition-colors no-underline cursor-pointer select-none border'
  const itemActive =
    'bg-[var(--bg-surface)] border-[var(--border-subtle)] text-[var(--text-primary)] font-semibold shadow-[0_1px_2px_rgba(28,25,23,0.05)]'
  const itemIdle =
    'bg-transparent border-transparent text-[var(--text-secondary)] font-medium hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]'

  return (
    <nav
      aria-label="主导航"
      className="w-[56px] shrink-0 h-full bg-[#f5f5f4] border-r border-[#e7e5e4] py-[10px] flex flex-col items-center justify-between z-40"
    >
      {/* Top section */}
      <div className="flex flex-col items-center gap-[6px]">
        {/* Brand Logo */}
        <a
          href="/studio"
          title="研枢工作台"
          aria-label="研枢工作台"
          className="w-[36px] h-[36px] mb-[6px] rounded-[10px] bg-[#1c1917] text-white flex items-center justify-center hover:opacity-90 transition-opacity no-underline shrink-0"
        >
          <Cpu className="w-[18px] h-[18px]" strokeWidth={1.9} />
        </a>

        {/* 工作台（当前高亮） */}
        <a href="/studio" title="工作台" className={`${itemBase} ${itemActive}`}>
          <RailActiveIndicator />
          <MessageSquareText className="w-[17px] h-[17px]" strokeWidth={1.85} />
          <span>工作台</span>
        </a>

        {/* 知识库 */}
        <a href="/documents" title="知识库" className={`${itemBase} ${itemIdle}`}>
          <BookOpen className="w-[17px] h-[17px]" strokeWidth={1.75} />
          <span>知识库</span>
        </a>

        {/* 评测 */}
        <a href="/eval" title="评测中心" className={`${itemBase} ${itemIdle}`}>
          <FlaskConical className="w-[17px] h-[17px]" strokeWidth={1.75} />
          <span>评测</span>
        </a>

        {/* 更多（向右弹出悬浮菜单） */}
        <div className="relative" ref={moreRef}>
          <button
            type="button"
            title="更多功能"
            aria-expanded={moreOpen}
            onClick={() => {
              setMoreOpen((v) => !v)
              setUserOpen(false)
            }}
            className={`${itemBase} ${moreOpen ? itemActive : itemIdle}`}
          >
            <LayoutGrid className="w-[17px] h-[17px]" strokeWidth={1.75} />
            <span>更多</span>
          </button>

          {moreOpen && (
            <div className="absolute left-[calc(100%+8px)] top-0 w-[160px] rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] shadow-[0_10px_28px_rgba(28,25,23,0.1)] p-1.5 z-50">
              {MORE_LINKS.map((item) => (
                <a
                  key={item.href}
                  href={item.href}
                  className="block px-2.5 py-1.5 rounded-[6px] text-[13px] text-[var(--text-primary)] hover:bg-[var(--bg-subtle)] transition-colors no-underline"
                >
                  {item.label}
                </a>
              ))}
              {isStaff && (
                <>
                  <div className="my-1 border-t border-[var(--border-subtle)]" />
                  <a
                    href="/teacher/resources"
                    className="block px-2.5 py-1.5 rounded-[6px] text-[13px] text-[var(--text-primary)] hover:bg-[var(--bg-subtle)] transition-colors no-underline"
                  >
                    资料管理
                  </a>
                  <a
                    href="/teacher/students"
                    className="block px-2.5 py-1.5 rounded-[6px] text-[13px] text-[var(--text-primary)] hover:bg-[var(--bg-subtle)] transition-colors no-underline"
                  >
                    学生列表
                  </a>
                </>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Bottom section */}
      <div className="flex flex-col items-center gap-[6px]">
        <a href="/settings" title="设置" className={`${itemBase} ${itemIdle}`}>
          <Settings className="w-[17px] h-[17px]" strokeWidth={1.75} />
          <span>设置</span>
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
            className="w-[34px] h-[34px] mt-[2px] rounded-full bg-[#e7e5e4] hover:bg-[#d6d3d1] text-[#1c1917] text-[13px] font-semibold flex items-center justify-center transition-colors cursor-pointer select-none"
          >
            {avatarChar}
          </button>

          {userOpen && (
            <div className="absolute left-[calc(100%+8px)] bottom-0 w-[184px] rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] shadow-[0_10px_28px_rgba(28,25,23,0.1)] p-1.5 z-50">
              <div className="px-2.5 py-1.5 border-b border-[var(--border-subtle)] mb-1">
                <div className="text-[13px] font-semibold text-[var(--text-primary)] truncate">
                  {user?.username || '账户'}
                </div>
                {user?.email && (
                  <div className="text-[11px] text-[var(--text-muted)] truncate">
                    {user.email}
                  </div>
                )}
              </div>
              <a
                href="/auth/profile"
                className="flex items-center gap-2 px-2.5 py-1.5 rounded-[6px] text-[13px] text-[var(--text-primary)] hover:bg-[var(--bg-subtle)] transition-colors no-underline"
              >
                <User className="w-3.5 h-3.5 text-[var(--text-muted)]" />
                <span>个人资料</span>
              </a>
              <div className="my-1 border-t border-[var(--border-subtle)]" />
              <form action="/auth/logout" method="post">
                <button
                  type="submit"
                  className="w-full flex items-center gap-2 px-2.5 py-1.5 rounded-[6px] text-[13px] text-[var(--err-text)] hover:bg-[var(--bg-subtle)] transition-colors cursor-pointer text-left"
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
