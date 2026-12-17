"""ScenarioPack adapter bridging ModePreset and SkillRegistry to Runtime v2."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from app.services.mode_presets import MODE_PRESETS, ModePreset, get_mode_preset
from app.services.runtime.builtin_hooks import (
    AgentLensHook,
    ApprovalHook,
    CitationGuardHook,
    ContextOffloadHook,
    SecurityPolicyHook,
    TurnBudgetConfig,
    TurnBudgetHook,
)
from app.services.runtime.hooks import RuntimeHook
from app.services.runtime.types import ScenarioPack
from app.services.skill_registry import (
    DOMAIN_ENTERPRISE,
    DOMAIN_RESEARCH,
    SkillRegistry,
)


def _domain_for_preset(preset: ModePreset) -> str | None:
    if preset.key == "enterprise":
        return DOMAIN_ENTERPRISE
    if preset.key == "agent":
        return DOMAIN_RESEARCH
    return None


def build_scenario_pack(
    mode: str | None,
    *,
    skill_registry: SkillRegistry | None = None,
) -> ScenarioPack:
    """Adapt an existing ModePreset + SkillRegistry domain into a ScenarioPack."""
    preset = get_mode_preset(mode)
    domain = _domain_for_preset(preset)
    skills: tuple[dict[str, object], ...] = ()
    if domain is not None:
        registry = skill_registry or SkillRegistry()
        skills = tuple(registry.catalog(domain=domain))
    return ScenarioPack(
        key=preset.key,
        label=preset.label,
        system_prompt=preset.system_prompt,
        tools=tuple(preset.tools),
        core_tools=tuple(preset.core_tools),
        post_guards=tuple(preset.post_guards),
        skill_domain=domain,
        skills=skills,
        max_rounds=preset.max_rounds,
        budget_s=preset.budget_s,
        token_budget=preset.token_budget,
        reasoning_effort=preset.reasoning_effort,
    )


def list_scenario_packs(
    *,
    visible_only: bool = True,
    skill_registry: SkillRegistry | None = None,
) -> list[ScenarioPack]:
    """Build ScenarioPacks for all configured presets."""
    registry = skill_registry or SkillRegistry()
    return [
        build_scenario_pack(preset.key, skill_registry=registry)
        for preset in MODE_PRESETS.values()
        if not visible_only or preset.visible
    ]


def build_default_hooks(
    pack: ScenarioPack,
    *,
    approval_tools: Iterable[str] | None = None,
    offload_dir: Path | str | None = None,
) -> list[RuntimeHook]:
    """Assemble the default stateless hook chain for a ScenarioPack."""
    allowed = frozenset(pack.tools) if pack.tools else None
    budget_cfg = TurnBudgetConfig(
        deadline_s=float(pack.budget_s) if pack.budget_s else float("inf"),
        token_cap=int(pack.token_budget or 0),
    )
    approval_set = (
        frozenset(approval_tools)
        if approval_tools is not None
        else frozenset({"run_code", "run_shell", "ask_user"})
    )
    return [
        SecurityPolicyHook(allowed_tools=allowed),
        TurnBudgetHook(config=budget_cfg),
        ApprovalHook(approval_tools=approval_set),
        ContextOffloadHook(offload_dir=offload_dir),
        CitationGuardHook(strict="citation_guard" in pack.post_guards),
        AgentLensHook(),
    ]
