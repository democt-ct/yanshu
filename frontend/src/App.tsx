import { useEffect } from 'react'
import { ArrowUpRight, BookOpen, Cpu, FlaskConical, ShieldCheck, Sparkles } from 'lucide-react'
import { AppRail } from './components/AppRail'
import { Composer } from './components/Composer'
import { MessageStream } from './components/MessageStream'
import { RightDrawer } from './components/RightDrawer'
import { Sidebar } from './components/Sidebar'
import { TopBar } from './components/TopBar'
import type { ScenarioInfo } from './api/types'
import { useChatStore } from './store/chatStore'

const FALLBACK_SCENARIOS: ScenarioInfo[] = [
  { id: 'general_agent', label: '通用助手', subtitle: '通用问答、联网与文档检索及代码辅助', manifest_hash: '', supports_web: true },
  { id: 'research', label: '科研工作', subtitle: '论文检索、文献精读、科研绘图与综述分析', manifest_hash: '', supports_web: true },
  { id: 'enterprise', label: '企业核查', subtitle: '招投标与合同合规核查、原表沙箱验算与强引用溯源', manifest_hash: '', supports_web: false },
  { id: 'learning_tutor', label: '架构教学', subtitle: '第一性原理拆解、生活直觉类比与费曼反问式精讲', manifest_hash: '', supports_web: true },
]

const SCENARIO_ICON = {
  general_agent: Sparkles,
  research: FlaskConical,
  enterprise: ShieldCheck,
  learning_tutor: BookOpen,
} as const

const SCENARIO_PROMPTS: Record<string, { tag: string; text: string }[]> = {
  general_agent: [
    { tag: '文档盘点', text: '一句话梳理当前知识库里有哪些文档' },
    { tag: '架构对比', text: '帮我对比两种常见 Agent 记忆架构的优缺点' },
    { tag: '工程实践', text: '检索并总结近期 AI Agent 工程化实践要点' },
  ],
  research: [
    { tag: '文献对比', text: '横向对比知识库中检测方向论文的核心方法与指标' },
    { tag: '精读提炼', text: '精读知识库中一篇论文并提炼创新点与局限' },
    { tag: '思路梳理', text: '梳理本库文献的共同痛点与改进思路' },
  ],
  enterprise: [
    { tag: '合同审查', text: '核查设备采购合同中的超红线条款并标注原文页码' },
    { tag: '沙箱验算', text: '用沙箱验算报价清单中的算术汇总错误' },
    { tag: '风险清单', text: '梳理采购合同中的付款比例与违约责任风险' },
  ],
  learning_tutor: [
    { tag: '核心直觉', text: '从零用生活例子讲清楚什么是 Agent 的 Hook 与断点' },
    { tag: '性能原理', text: '讲透长对话为什么需要 KV-Cache 前缀保护' },
    { tag: '费曼精讲', text: '用费曼方式带我理解混合检索与重排原理' },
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
  const prompts =
    SCENARIO_PROMPTS[scenarioId] || SCENARIO_PROMPTS.general_agent
  const ScenarioIcon =
    SCENARIO_ICON[scenarioId as keyof typeof SCENARIO_ICON] || Sparkles
  const isLocalOnly = currentScenario?.supports_web === false

  return (
    <div className="h-screen w-full flex overflow-hidden bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      <AppRail />
      <Sidebar />
      <main className="flex-1 min-w-0 h-full flex flex-col overflow-hidden">
        <TopBar />
        {isWelcome ? (
          <div className="flex-1 min-h-0 overflow-y-auto flex flex-col items-center justify-center px-6 pb-14">
            <div className="max-w-[720px] w-full flex flex-col items-center studio-fade-up">
              <div className="text-center mb-7">
                <div className="w-10 h-10 mx-auto mb-3.5 rounded-xl bg-[#1c1917] text-white inline-flex items-center justify-center shadow-[0_2px_10px_rgba(28,25,23,0.14)]">
                  <Cpu className="w-5 h-5" />
                </div>
                <h1 className="text-[26px] font-semibold tracking-[-0.025em] text-[#1c1917] leading-tight">
                  {currentScenario?.label || '通用助手'}
                </h1>
                <p className="mt-2 text-[14px] text-[#78716c] leading-relaxed max-w-md mx-auto">
                  {currentScenario?.subtitle || '通用问答、联网与文档检索及代码辅助'}
                </p>
                {isLocalOnly && (
                  <div className="mt-3 inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-[#f5f5f4] border border-[#e7e5e4] text-[11.5px] text-[#57534e]">
                    <ShieldCheck className="w-3.5 h-3.5" />
                    <span>仅基于本地知识库与上传文档核查 · 已关闭联网检索</span>
                  </div>
                )}
              </div>

              <Composer variant="welcome" />

              <div className="mt-4 w-full grid grid-cols-1 sm:grid-cols-3 gap-2.5">
                {prompts.map((item) => (
                  <button
                    key={item.text}
                    type="button"
                    onClick={() => void sendMessage(item.text)}
                    className="group text-left rounded-xl border border-[#e7e5e4] bg-white px-3.5 py-3 hover:border-[#d6d3d1] hover:-translate-y-0.5 hover:shadow-[0_6px_18px_-4px_rgba(28,25,23,0.07)] transition-all flex flex-col justify-between gap-2.5 cursor-pointer"
                  >
                    <div>
                      <div className="inline-flex items-center gap-1 text-[11px] font-medium text-[#78716c] mb-1.5">
                        <ScenarioIcon className="w-3 h-3" />
                        <span>{item.tag}</span>
                      </div>
                      <div className="text-[12.5px] leading-[1.58] text-[#44403c] group-hover:text-[#1c1917] transition-colors">
                        {item.text}
                      </div>
                    </div>
                    <span className="self-end text-[#a8a29e] group-hover:text-[#1c1917] transition-colors">
                      <ArrowUpRight className="w-3.5 h-3.5" />
                    </span>
                  </button>
                ))}
              </div>

              <p className="mt-5 text-[11.5px] text-[#a8a29e] tracking-[0.01em] select-none">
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
  )
}

export default App
