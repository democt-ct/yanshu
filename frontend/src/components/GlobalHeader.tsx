import { useEffect, useRef, useState } from 'react'
import {
  ChevronDown,
  Cpu,
  LogOut,
  User,
} from 'lucide-react'
import { getCurrentUser, type CurrentUserInfo } from '../api/client'

const PRIMARY_LINKS = [
  { href: '/studio', label: '工作台', active: true },
  { href: '/documents', label: '知识库', active: false },
  { href: '/eval', label: '评测中心', active: false },
  { href: '/settings', label: '设置', active: false },
]

const MORE_LINKS = [
  { href: '/search', label: '外部检索' },
  { href: '/wiki', label: '知识卡片' },
  { href: '/library', label: '知识库洞察' },
  { href: '/knowledge-graph', label: '知识图谱' },
  { href: '/bookmarks', label: '收藏夹' },
  { href: '/notes', label: '我的笔记' },
  { href: '/dashboard', label: '仪表盘' },
]

export function GlobalHeader() {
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

  return (
    <header className="h-[48px] shrink-0 px-4 bg-[var(--bg-surface)] border-b border-[var(--border-subtle)] flex items-center justify-between gap-4 select-none z-40">
      {/* Left: Brand + Primary Nav + More Dropdown */}
      <div className="flex items-center gap-1 min-w-0">
        <a
          href="/studio"
          className="inline-flex items-center gap-2 mr-4 text-[15px] font-semibold tracking-[-0.01em] text-[var(--text-primary)] hover:opacity-80 transition-opacity shrink-0 no-underline"
        >
          <Cpu className="w-4 h-4 text-[var(--text-secondary)]" />
          <span>研枢</span>
        </a>

        <nav className="hidden md:flex items-center gap-1" aria-label="主导航">
          {PRIMARY_LINKS.map((item) => (
            <a
              key={item.href}
              href={item.href}
              className={`inline-flex items-center px-2.5 py-1.5 rounded-[7px] text-[13px] transition-colors no-underline whitespace-nowrap ${
                item.active
                  ? 'bg-[var(--bg-subtle)] text-[var(--text-primary)] font-semibold'
                  : 'text-[var(--text-secondary)] font-medium hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]'
              }`}
            >
              {item.label}
            </a>
          ))}

          <div className="relative" ref={moreRef}>
            <button
              type="button"
              onClick={() => {
                setMoreOpen((v) => !v)
                setUserOpen(false)
              }}
              aria-expanded={moreOpen}
              className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-[7px] text-[13px] font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer whitespace-nowrap"
            >
              <span>更多</span>
              <ChevronDown className="w-3.5 h-3.5 opacity-75" />
            </button>

            {moreOpen && (
              <div className="absolute left-0 top-full mt-1.5 w-40 rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] shadow-[0_8px_24px_rgba(28,25,23,0.08)] p-1.5 z-50">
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
        </nav>
      </div>

      {/* Right: User Dropdown */}
      <div className="relative shrink-0" ref={userRef}>
        <button
          type="button"
          onClick={() => {
            setUserOpen((v) => !v)
            setMoreOpen(false)
          }}
          aria-expanded={userOpen}
          className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-[7px] text-[13px] text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
        >
          <User className="w-3.5 h-3.5 text-[var(--text-muted)]" />
          <span className="max-w-[140px] truncate">{user?.username || '账户'}</span>
          <ChevronDown className="w-3.5 h-3.5 opacity-70" />
        </button>

        {userOpen && (
          <div className="absolute right-0 top-full mt-1.5 w-40 rounded-[10px] border border-[var(--border-subtle)] bg-[var(--bg-surface)] shadow-[0_8px_24px_rgba(28,25,23,0.08)] p-1.5 z-50">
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
    </header>
  )
}
