"""模式预设适配层：用户可见 Agent 场景统一由 app/scenarios/*/manifest.yaml + agent.md 驱动。

本模块仅保留：
1. 内部非场景兼容壳（chat 快速问答 / chat_tools 轻工具 / deep_research 旧管线）；
2. 向后兼容的别名归一化与 ScenarioRegistry → ModePreset 适配器。
不再重复维护硬编码的科研/企业系统提示词与工具清单。
"""

from __future__ import annotations

from dataclasses import dataclass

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
    allowed_skills: tuple[str, ...] = ()
    skill_paths: tuple[tuple[str, str], ...] = ()
    skill_catalog_prompt: str = ""
    placeholder: str = "输入你的问题或任务..."
    max_rounds: int | None = None
    budget_s: float | None = None
    token_budget: int | None = None
    reasoning_effort: str | None = None


# 快速问答的「轻工具」提示词（内部轻模式，不对应 app/scenarios/ 独立场景包）
CHAT_QUICK_TOOLS_SYSTEM_PROMPT = (
    "你是快速助手：只用给定工具完成用户的小动作（导出引用、存笔记、读全文、列文献、"
    "读链接、看图），不要长篇分析、不要发散检索。用户贴了链接就先 fetch_web_page 读正文；"
    "用户发的是图片就先 analyze_image 看图。做完用一两句话说明结果（存到哪、导出了什么格式）；"
    "工具失败就直说失败原因，不要编造。如果用户的问题其实需要多步研究或生成文件，"
    "先用一两句话给出你能给的结论，并提示可以切换到工作模式继续。"
)


# 仅保留非场景包的兼容壳；Agent 场景统一来自 app/scenarios/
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

# 旧别名向场景包映射（兼容 normalize_mode）
_LEGACY_SCENARIO_ALIASES: dict[str, str] = {
    "agent": "agent",
    "enterprise": "enterprise",
    "audit": "enterprise",
    "enterprise_audit": "enterprise",
    "analysis": "enterprise",
}


def _build_skill_catalog_prompt(pack: object) -> str:
    """将场景包解析出的「本场景专属域技能 + 底层通用技能」动态渲染为提示词目录。"""
    tools = set(getattr(pack, "tools", ()) or ())
    skills = list(getattr(pack, "skills", ()) or ())
    if "load_skill" not in tools or not skills:
        return ""

    domain_items: list[str] = []
    general_items: list[str] = []
    for entry in skills:
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        label = str(entry.get("label") or entry.get("description") or "").strip()
        line = f"- `{name}`：{label}" if label else f"- `{name}`"
        if str(entry.get("domain") or "") == "general":
            general_items.append(line)
        else:
            domain_items.append(line)

    sections: list[str] = [
        "## 本场景可用技能（调用 `load_skill` 按需加载，仅允许加载下方清单内的技能）"
    ]
    if domain_items:
        sections.append("### 场景专属技能\n" + "\n".join(domain_items))
    if general_items:
        sections.append("### 底层通用技能\n" + "\n".join(general_items))
    return "\n\n".join(sections)


def _adapt_scenario_to_preset(pack: object) -> ModePreset:
    base_prompt = str(getattr(pack, "system_prompt", "") or "")
    skill_block = _build_skill_catalog_prompt(pack)

    skills = list(getattr(pack, "skills", ()) or ())
    allowed_skills = tuple(
        str(s["name"]).strip() for s in skills if s.get("name")
    )
    skill_paths = tuple(
        (str(s["name"]).strip(), str(s["path"]))
        for s in skills
        if s.get("source") == "scenario" and s.get("name") and s.get("path")
    )

    return ModePreset(
        key=pack.key,  # type: ignore[attr-defined]
        label=pack.label,  # type: ignore[attr-defined]
        menu_desc=pack.subtitle or pack.label,  # type: ignore[attr-defined]
        icon="bi-layers",
        status=f"当前模式：{pack.label}",  # type: ignore[attr-defined]
        kind=KIND_AGENT,
        visible=pack.visible,  # type: ignore[attr-defined]
        legacy_aliases=pack.aliases,  # type: ignore[attr-defined]
        system_prompt=base_prompt,
        tools=pack.tools,  # type: ignore[attr-defined]
        core_tools=pack.core_tools,  # type: ignore[attr-defined]
        post_guards=pack.post_guards,  # type: ignore[attr-defined]
        allowed_skills=allowed_skills,
        skill_paths=skill_paths,
        skill_catalog_prompt=skill_block,
        max_rounds=pack.max_rounds,  # type: ignore[attr-defined]
        budget_s=pack.budget_s,  # type: ignore[attr-defined]
        token_budget=pack.token_budget,  # type: ignore[attr-defined]
        reasoning_effort=pack.reasoning_effort,  # type: ignore[attr-defined]
    )


def normalize_mode(mode: str | None) -> str:
    """把外部传进来的模式名规整为预设/场景 key；未知值回落到 chat。"""
    key = (mode or "chat").strip().lower()
    if key in _LEGACY_SCENARIO_ALIASES:
        return _LEGACY_SCENARIO_ALIASES[key]
    key = _ALIAS_INDEX.get(key, key)
    if key in MODE_PRESETS:
        return key
    from app.services.runtime.scenario_loader import get_scenario_registry

    loaded = get_scenario_registry().get(key)
    if loaded is not None:
        return loaded.manifest.id
    return "chat"


def get_mode_preset(mode: str | None) -> ModePreset:
    raw = (mode or "chat").strip().lower()

    # 1. 优先按精确 id 命中声明式场景包（enterprise / general_agent / research / learning_tutor）
    from app.services.runtime.scenario_loader import get_scenario_registry

    reg = get_scenario_registry()
    exact_loaded = reg.get(raw)
    if exact_loaded is not None and exact_loaded.manifest.id == raw:
        return _adapt_scenario_to_preset(reg.to_scenario_pack(exact_loaded))

    # 2. 兼容非场景内部壳（chat / chat_tools / deep_research 及别名 deep）
    if raw in MODE_PRESETS:
        return MODE_PRESETS[raw]
    if raw in _ALIAS_INDEX:
        return MODE_PRESETS[_ALIAS_INDEX[raw]]

    # 3. 按声明式场景包别名解析（agent → research、tutor → learning_tutor、audit → enterprise 等）
    if exact_loaded is not None:
        return _adapt_scenario_to_preset(reg.to_scenario_pack(exact_loaded))

    return MODE_PRESETS["chat"]


def list_visible_presets() -> list[ModePreset]:
    from app.services.runtime.scenario_loader import get_scenario_registry

    reg = get_scenario_registry()
    scenario_presets = [
        _adapt_scenario_to_preset(reg.to_scenario_pack(loaded))
        for loaded in reg.list_loaded(visible_only=True)
    ]
    return [MODE_PRESETS["chat"], *scenario_presets]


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
