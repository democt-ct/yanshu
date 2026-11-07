"""模式预设（P2）：快速问答 / 工作模式 / 深度研究收敛为声明式预设。

借鉴 DSH 的 agent-preset 思路：一个模式 = 标签 + 图标 + 菜单文案 + 系统提示词
+ 工具集 + 预算 + 链路类型（qa/agent/pipeline）。后端按预设装配链路，前端菜单
与斜杠命令从预设生成；新增模式只改这里，不再散落 if 与硬编码常量。

数值字段为 None 表示"用时读 settings 默认值"——保持既有配置语义，
也让测试可以继续 patch settings。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.agent_tools import CHAT_AGENT_SYSTEM_PROMPT, CHAT_AGENT_TOOLS

# 链路类型
KIND_QA = "qa"            # RAG 问答流水线（意图→检索→生成）
KIND_AGENT = "agent"      # 智能体循环（DSH/本地 loop，自主调工具）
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
    max_rounds: int | None = None
    budget_s: float | None = None
    token_budget: int | None = None


MODE_PRESETS: dict[str, ModePreset] = {
    "chat": ModePreset(
        key="chat",
        label="快速问答",
        menu_desc="直接回答，秒级响应",
        icon="bi-lightning-charge",
        status="当前模式：快速问答",
        kind=KIND_QA,
    ),
    "agent": ModePreset(
        key="agent",
        label="工作模式",
        menu_desc="自主检索、精读、生成文件，多轮完成任务",
        icon="bi-robot",
        status="当前模式：工作模式（自主调用工具，逐步完成任务）",
        kind=KIND_AGENT,
        system_prompt=CHAT_AGENT_SYSTEM_PROMPT,
        tools=tuple(CHAT_AGENT_TOOLS),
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


def get_mode_preset(mode: str | None) -> ModePreset:
    return MODE_PRESETS[normalize_mode(mode)]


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
        }
        for p in list_visible_presets()
    ]
