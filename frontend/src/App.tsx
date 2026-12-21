import { useEffect } from 'react'
import { AppRail } from './components/AppRail'
import { Composer } from './components/Composer'
import { MessageStream } from './components/MessageStream'
import { RightDrawer } from './components/RightDrawer'
import { Sidebar } from './components/Sidebar'
import { TopBar } from './components/TopBar'
import { useChatStore } from './store/chatStore'

export function App() {
  const init = useChatStore((s) => s.init)
  const pollActiveRuns = useChatStore((s) => s.pollActiveRuns)

  useEffect(() => {
    void init()
    const timer = window.setInterval(() => {
      void pollActiveRuns()
    }, 5000)
    return () => window.clearInterval(timer)
  }, [init, pollActiveRuns])

  return (
    <div className="h-screen w-full flex overflow-hidden bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      <AppRail />
      <Sidebar />
      <main className="flex-1 min-w-0 h-full flex flex-col overflow-hidden">
        <TopBar />
        <MessageStream />
        <Composer />
      </main>
      <RightDrawer />
    </div>
  )
}

export default App
