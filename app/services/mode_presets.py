"""模式预设（P2）：快速问答 / 工作模式 / 深度研究收敛为声明式预设。

一个模式 = 标签 + 图标 + 菜单文案 + 系统提示词
+ 工具集 + 预算 + 链路类型（qa/agent/pipeline）。后端按预设装配链路，前端菜单
与斜杠命令从预设生成；新增模式只改这里，不再散落 if 与硬编码常量。

数值字段为 None 表示"用时读 settings 默认值"——保持既有配置语义，
也让测试可以继续 patch settings。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.agent_tools import (
    CHAT_AGENT_SYSTEM_PROMPT,
    CHAT_AGENT_TOOLS,
    ENTERPRISE_AGENT_SYSTEM_PROMPT,
    ENTERPRISE_AGENT_TOOLS,
    ENTERPRISE_CORE_TOOLS,
)

# 链路类型
KIND_QA = "qa"            # RAG 问答流水线（意图→检索→生成）
KIND_AGENT = "agent"      # 智能体循环（自主调工具）
KIND_PIPELINE = "pipeline"  # 独立管线（深度研究：规划→检索→筛选→撰写）


@dataclass(frozen=True)
class ModePreset:
    key: str
    label: str
    menu_desc: str
    icon: str
    status: str
    kind: str
    visible: bool = True
    legacy_aliases: tuple[str, ...] = ()
    system_prompt: str = ""
    tools: tuple[str, ...] = ()
    core_tools: tuple[str, ...] = ()
    post_guards: tuple[str, ...] = ()
    placeholder: str = "输入你的问题或任务..."
    max_rounds: int | None = None
    budget_s: float | None = None
    token_budget: int | None = None
    # 生成/分类的思考档位：None = 跟随全局 rag_reasoning_effort；"low" = 最低
    # 可用档位（快速问答与轻工具，2026-11-19）。实测 MiniMax M3.1 Flash 不接受
    # "none"（400：requires adaptive thinking），low 是各网关的公共最低档；
    # 完全不支持该参数的网关由 rag_service 的去参重试兜底。
    reasoning_effort: str | None = None


# 快速问答的「轻工具」提示词：动作类小需求直接做掉，不做长篇分析。
CHAT_QUICK_TOOLS_SYSTEM_PROMPT = (
    "你是快速助手：只用给定工具完成用户的小动作（导出引用、存笔记、读全文、列文献、"
    "读链接、看图），不要长篇分析、不要发散检索。用户贴了链接就先 fetch_web_page 读正文；"
    "用户发的是图片就先 analyze_image 看图。做完用一两句话说明结果（存到哪、导出了什么格式）；"
    "工具失败就直说失败原因，不要编造。如果用户的问题其实需要多步研究或生成文件，"
    "先用一两句话给出你能给的结论，并提示可以切换到工作模式继续。"
)


MODE_PRESETS: dict[str, ModePreset] = {
    "chat": ModePreset(
        key="chat",
        label="快速问答",
        menu_desc="直接回答，秒级响应",
        icon="bi-lightning-charge",
        status="当前模式：快速问答",
        kind=KIND_QA,
        placeholder="输入你的问题，基于知识库秒级作答...",
        reasoning_effort="low",
    ),
    "agent": ModePreset(
        key="agent",
        label="科研工作模式",
        menu_desc="论文检索、文献精读、科研绘图与产物生成",
        icon="bi-robot",
        status="当前模式：科研工作模式（自主调用科研工具与技能，多轮完成任务）",
        kind=KIND_AGENT,
        placeholder="输入科研任务：文献调研、精读对比、数据绘图或生成报告...",
        system_prompt=CHAT_AGENT_SYSTEM_PROMPT,
        tools=tuple(CHAT_AGENT_TOOLS),
        # 工作模式维持全局档位（默认 medium）；agent 的模型调用不走
        # stream_answer，这个字段只用于 QA 生成路径。
    ),
    "enterprise": ModePreset(
        key="enterprise",
        label="企业核查与分析",
        menu_desc="招投标/合同合规核查、原表沙箱验算与高危审批",
        icon="bi-shield-check",
        status="当前模式：企业核查与分析（强引用溯源 + 原表沙箱验算 + 高危挂起审批）",
        kind=KIND_AGENT,
        legacy_aliases=("audit", "enterprise_audit", "analysis"),
        placeholder="输入规范条款核查、跨版本比对或表格沙箱计算任务...",
        system_prompt=ENTERPRISE_AGENT_SYSTEM_PROMPT,
        tools=ENTERPRISE_AGENT_TOOLS,
        core_tools=ENTERPRISE_CORE_TOOLS,
        post_guards=("citation_guard",),
        # 场景预算上限（2026-12-10）：核查要求系统走完一份文件，但绝不许无限翻找。
        # 摸底实测无上限时单题可烧 24 轮/35 分钟；封顶后到点如实汇报未查到。
        max_rounds=10,
        budget_s=300,
        token_budget=300_000,
    ),
    # 快速问答的轻工具通道（内部模式，不出现在菜单）：动作类小需求
    # （导出引用/存笔记/读全文/列文献）在快速问答里直接做掉，不切模式。
    "chat_tools": ModePreset(
        key="chat_tools",
        label="快速问答（轻工具）",
        menu_desc="",
        icon="bi-lightning-charge",
        status="快速处理中（轻工具）",
        kind=KIND_AGENT,
        visible=False,
        system_prompt=CHAT_QUICK_TOOLS_SYSTEM_PROMPT,
        tools=(
            "export_citation",
            "save_note",
            "read_document",
            "list_documents",
            "fetch_web_page",
            "analyze_image",
        ),
        max_rounds=3,
        budget_s=45,
        token_budget=80_000,
        reasoning_effort="low",
    ),
    # 深度研究：旧前端模式，已并入工作模式；后端保留管线入口（API 兼容）
    "deep_research": ModePreset(
        key="deep_research",
        label="深度研究",
        menu_desc="一次规划、多路检索，生成综述报告",
        icon="bi-stars",
        status="当前模式：深度研究（多路检索，产出综述）",
        kind=KIND_PIPELINE,
        visible=False,
        legacy_aliases=("deep",),
    ),
}

_ALIAS_INDEX: dict[str, str] = {
    alias: key for key, preset in MODE_PRESETS.items() for alias in preset.legacy_aliases
}


def normalize_mode(mode: str | None) -> str:
    """把外部传进来的模式名规整为预设 key；未知值回落到 chat。"""
    key = (mode or "chat").strip().lower()
    key = _ALIAS_INDEX.get(key, key)
    return key if key in MODE_PRESETS else "chat"


def _adapt_scenario_to_preset(pack: object) -> ModePreset:
    return ModePreset(
        key=pack.key,  # type: ignore[attr-defined]
        label=pack.label,  # type: ignore[attr-defined]
        menu_desc=pack.subtitle or pack.label,  # type: ignore[attr-defined]
        icon="bi-layers",
        status=f"当前模式：{pack.label}",  # type: ignore[attr-defined]
        kind=KIND_AGENT,
        visible=pack.visible,  # type: ignore[attr-defined]
        legacy_aliases=pack.aliases,  # type: ignore[attr-defined]
        system_prompt=pack.system_prompt,  # type: ignore[attr-defined]
        tools=pack.tools,  # type: ignore[attr-defined]
        core_tools=pack.core_tools,  # type: ignore[attr-defined]
        post_guards=pack.post_guards,  # type: ignore[attr-defined]
        max_rounds=pack.max_rounds,  # type: ignore[attr-defined]
        budget_s=pack.budget_s,  # type: ignore[attr-defined]
        token_budget=pack.token_budget,  # type: ignore[attr-defined]
        reasoning_effort=pack.reasoning_effort,  # type: ignore[attr-defined]
    )


def get_mode_preset(mode: str | None) -> ModePreset:
    raw = (mode or "chat").strip().lower()

    # 1. 优先按精确 id 命中声明式场景包（如 enterprise / general_agent / research / learning_tutor），
    #    避免被旧硬编码 MODE_PRESETS 截胡。
    from app.services.runtime.scenario_loader import get_scenario_registry

    reg = get_scenario_registry()
    exact_loaded = reg.get(raw)
    if exact_loaded is not None and exact_loaded.manifest.id == raw:
        return _adapt_scenario_to_preset(reg.to_scenario_pack(exact_loaded))

    # 2. 回落到旧硬编码预设与兼容别名（chat / deep / agent / chat_tools / deep_research 等）
    if raw in MODE_PRESETS:
        return MODE_PRESETS[raw]
    if raw in _ALIAS_INDEX:
        return MODE_PRESETS[_ALIAS_INDEX[raw]]

    # 3. 兜底按声明式场景包别名解析（如 tutor → learning_tutor）
    if exact_loaded is not None:
        return _adapt_scenario_to_preset(reg.to_scenario_pack(exact_loaded))

    return MODE_PRESETS["chat"]


def list_visible_presets() -> list[ModePreset]:
    return [preset for preset in MODE_PRESETS.values() if preset.visible]


def presets_context() -> list[dict[str, str]]:
    """模板/前端注入用（JSON 友好）。"""
    return [
        {
            "key": p.key,
            "label": p.label,
            "desc": p.menu_desc,
            "icon": p.icon,
            "status": p.status,
            "kind": p.kind,
            "placeholder": p.placeholder,
        }
        for p in list_visible_presets()
    ]
