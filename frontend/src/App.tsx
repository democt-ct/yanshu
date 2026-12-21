import { useEffect } from 'react'
import { Composer } from './components/Composer'
import { GlobalHeader } from './components/GlobalHeader'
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
    <div className="h-screen w-full flex flex-col overflow-hidden bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      <GlobalHeader />
      <div className="h-[calc(100vh-48px)] w-full flex overflow-hidden">
        <Sidebar />
        <main className="flex-1 min-w-0 h-full flex flex-col overflow-hidden">
          <TopBar />
          <MessageStream />
          <Composer />
        </main>
        <RightDrawer />
      </div>
    </div>
  )
}

export default App
