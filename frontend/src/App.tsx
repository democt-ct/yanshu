import { useEffect } from 'react'
import { ArrowUpRight } from 'lucide-react'
import { AppRail } from './components/AppRail'
import { Composer } from './components/Composer'
import { MessageStream } from './components/MessageStream'
import { RightDrawer } from './components/RightDrawer'
import { Sidebar } from './components/Sidebar'
import { TopBar } from './components/TopBar'
import type { ScenarioInfo } from './api/types'
import { useChatStore } from './store/chatStore'

const FALLBACK_SCENARIOS: ScenarioInfo[] = [
  { id: 'general_agent', label: '通用助手', subtitle: '通用问答、文档检索与代码辅助', manifest_hash: '' },
  { id: 'research', label: '科研工作', subtitle: '论文检索、文献精读、科研绘图与综述分析', manifest_hash: '' },
  { id: 'enterprise', label: '企业核查', subtitle: '招投标与合同合规核查、原表沙箱验算与引用溯源', manifest_hash: '' },
  { id: 'learning_tutor', label: '架构教学', subtitle: '第一性原理拆解、直觉类比与费曼反问式精讲', manifest_hash: '' },
]

const SCENARIO_PROMPTS: Record<string, string[]> = {
  general_agent: [
    '一句话梳理当前知识库里有哪些文档',
    '帮我对比两种常见 Agent 记忆架构的优缺点',
    '检索并总结近期 AI Agent 工程化实践要点',
  ],
  research: [
    '横向对比知识库中检测方向论文的核心方法与指标',
    '精读知识库中一篇论文并提炼创新点与局限',
    '梳理本库文献的共同痛点与改进思路',
  ],
  enterprise: [
    '核查设备采购合同中的超红线条款并标注原文页码',
    '用沙箱验算报价清单中的算术汇总错误',
    '梳理采购合同中的付款比例与违约责任风险',
  ],
  learning_tutor: [
    '从零用生活例子讲清楚什么是 Agent 的 Hook 与断点',
    '讲透长对话为什么需要 KV-Cache 前缀保护',
    '用费曼方式带我理解混合检索与重排原理',
  ],
}

export function App() {
  const init = useChatStore((s) => s.init)
  const pollActiveRuns = useChatStore((s) => s.pollActiveRuns)
  const activeConversationId = useChatStore((s) => s.activeConversationId)
  const sessions = useChatStore((s) => s.sessions)
  const scenarios = useChatStore((s) => s.scenarios)
  const sendMessage = useChatStore((s) => s.sendMessage)

  useEffect(() => {
    void init()
    const timer = window.setInterval(() => {
      void pollActiveRuns()
    }, 5000)
    return () => window.clearInterval(timer)
  }, [init, pollActiveRuns])

  const session = activeConversationId ? sessions[activeConversationId] : undefined
  const isWelcome =
    !activeConversationId || ((session?.messages?.length ?? 0) === 0 && !session?.isStreaming)

  const scenarioOptions = scenarios.length > 0 ? scenarios : FALLBACK_SCENARIOS
  const currentMode = session?.mode || scenarioOptions[0]?.id || 'general_agent'
  const currentScenario =
    scenarioOptions.find(
      (s) => s.id === currentMode || (s.aliases || []).includes(currentMode)
    ) || scenarioOptions[0]
  const scenarioId = currentScenario?.id || 'general_agent'
  const prompts = SCENARIO_PROMPTS[scenarioId] || SCENARIO_PROMPTS.general_agent

  return (
    <div className="h-screen w-full flex overflow-hidden bg-[var(--bg-shell)] text-[var(--text-primary)]">
      {/* Plane 1: Obsidian Black Rail */}
      <AppRail />

      {/* Plane 2: Cool Ash Sidebar */}
      <Sidebar />

      {/* Plane 3: Pure White Elevated Workspace Sheet */}
      <div className="flex-1 min-w-0 h-full flex sm:p-2 sm:pl-0">
        <main className="flex-1 min-w-0 h-full flex flex-col overflow-hidden bg-white sm:rounded-[14px] sm:border sm:border-[var(--border-subtle)] sm:shadow-[0_1px_2px_rgba(17,18,20,0.03)]">
          <TopBar />
          {isWelcome ? (
            <div className="flex-1 min-h-0 overflow-y-auto flex flex-col items-center justify-center px-5 sm:px-6 pb-14">
              <div className="max-w-[700px] w-full flex flex-col items-center">
                <div className="text-center mb-8">
                  <h1 className="text-[28px] font-semibold tracking-[-0.03em] text-[#111214] leading-tight">
                    {currentScenario?.label || '通用助手'}
                  </h1>
                  <p className="mt-2.5 text-[15px] text-[var(--text-muted)] leading-relaxed max-w-lg mx-auto">
                    {currentScenario?.subtitle || '通用问答、文档检索与代码辅助'}
                  </p>
                </div>

                <Composer variant="welcome" />

                <div className="mt-4 w-full grid grid-cols-1 sm:grid-cols-3 gap-2.5">
                  {prompts.map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      onClick={() => void sendMessage(prompt)}
                      className="group text-left rounded-[12px] border border-[var(--border-subtle)] bg-[#fafafa] hover:bg-white hover:border-[#a1a1aa] px-4 py-3.5 transition-[background-color,border-color,transform] duration-150 hover:-translate-y-0.5 flex flex-col justify-between gap-3 cursor-pointer"
                    >
                      <span className="text-[13px] leading-[1.55] text-[var(--text-secondary)] group-hover:text-[#111214] transition-colors duration-150">
                        {prompt}
                      </span>
                      <span className="self-end text-[#9ca3af] group-hover:text-[#111214] transition-colors duration-150">
                        <ArrowUpRight className="w-3.5 h-3.5" />
                      </span>
                    </button>
                  ))}
                </div>

                <p className="mt-5 text-[13px] text-[var(--text-muted)] select-none">
                  Enter 发送 · Shift + Enter 换行 · 支持拖拽上传 PDF / Word / 表格
                </p>
              </div>
            </div>
          ) : (
            <>
              <MessageStream />
              <Composer variant="dock" />
            </>
          )}
        </main>
        <RightDrawer />
      </div>
    </div>
  )
}

export default App
