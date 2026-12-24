"""ScenarioPack adapter bridging declarative app/scenarios/ packs to Runtime v2."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.services.runtime.builtin_hooks import (
    AgentLensHook,
    ApprovalHook,
    CitationGuardHook,
    ContextCompactionHook,
    ContextOffloadHook,
    PromptInjectionGuardHook,
    SecurityPolicyHook,
    TenantQuotaHook,
    TurnBudgetConfig,
    TurnBudgetHook,
)
from app.services.runtime.hooks import RuntimeHook
from app.services.runtime.scenario_loader import (
    MAX_BUDGET_S_HARD_CAP,
    MAX_TOKEN_BUDGET_HARD_CAP,
    ScenarioRegistry,
    get_scenario_registry,
)
from app.services.runtime.types import ScenarioPack
from app.services.skill_registry import SkillRegistry


def build_scenario_pack(
    mode: str | None,
    *,
    skill_registry: SkillRegistry | None = None,
    registry: ScenarioRegistry | None = None,
) -> ScenarioPack:
    """从声明式 ScenarioRegistry 按 id 或 alias 解析并构建 ScenarioPack。"""
    reg = registry or get_scenario_registry()
    loaded = reg.resolve(mode)
    return reg.to_scenario_pack(loaded, skill_registry=skill_registry)


def list_scenario_packs(
    *,
    visible_only: bool = True,
    skill_registry: SkillRegistry | None = None,
    registry: ScenarioRegistry | None = None,
) -> list[ScenarioPack]:
    """列出全部（或可见的）声明式 ScenarioPack。"""
    reg = registry or get_scenario_registry()
    skills_reg = skill_registry or SkillRegistry()
    return [
        reg.to_scenario_pack(loaded, skill_registry=skills_reg)
        for loaded in reg.list_loaded(visible_only=visible_only)
    ]


def build_default_hooks(
    pack: ScenarioPack,
    *,
    approval_tools: Iterable[str] | None = None,
    offload_dir: Path | str | None = None,
    observer: Any = None,
    quota_store: Any = None,
) -> list[RuntimeHook]:
    """按底座底线 + manifest Hook 声明组装无状态 Hook 链。

    平台强制底线（任何场景不可关闭）：
    - ``TenantQuotaHook``（每日请求/Token 配额限流，默认 0 关闭）
    - ``SecurityPolicyHook``（工具白名单拦截）
    - ``TurnBudgetHook``（时长/Token 预算不得突破全局硬顶）
    - ``PromptInjectionGuardHook``（不可信文档隔离与出站密钥脱敏）
    - ``AgentLensHook``（可观测性埋点）
    """
    settings = get_settings()
    allowed = frozenset(pack.tools) if pack.tools else None

    raw_budget_s = float(pack.budget_s) if pack.budget_s else MAX_BUDGET_S_HARD_CAP
    clamped_budget_s = min(raw_budget_s, MAX_BUDGET_S_HARD_CAP)
    raw_token_cap = int(pack.token_budget or 0)
    clamped_token_cap = (
        min(raw_token_cap, MAX_TOKEN_BUDGET_HARD_CAP) if raw_token_cap > 0 else 0
    )
    budget_cfg = TurnBudgetConfig(
        deadline_s=clamped_budget_s,
        token_cap=clamped_token_cap,
    )

    hooks_cfg: dict[str, Any] = dict(pack.hooks_config or {})
    compaction_cfg = (
        hooks_cfg.get("context_compaction")
        if isinstance(hooks_cfg.get("context_compaction"), dict)
        else {}
    )
    approval_cfg = hooks_cfg.get("approval") if isinstance(hooks_cfg.get("approval"), dict) else {}
    offload_cfg = (
        hooks_cfg.get("context_offload")
        if isinstance(hooks_cfg.get("context_offload"), dict)
        else {}
    )
    citation_cfg = (
        hooks_cfg.get("citation_guard")
        if isinstance(hooks_cfg.get("citation_guard"), dict)
        else {}
    )

    hooks: list[RuntimeHook] = [
        TenantQuotaHook(
            max_requests=int(settings.user_daily_max_requests),
            max_tokens=int(settings.user_daily_max_tokens),
            store=quota_store,
        ),
        SecurityPolicyHook(allowed_tools=allowed),
    ]

    if compaction_cfg.get("enabled", True):
        hooks.append(
            ContextCompactionHook(
                enabled=True,
                trigger_tokens=int(compaction_cfg.get("trigger_tokens", 48_000)),
                keep_recent_messages=int(compaction_cfg.get("keep_recent_messages", 10)),
            )
        )

    hooks.append(TurnBudgetHook(config=budget_cfg))

    approval_enabled = approval_cfg.get("enabled", True) if approval_tools is None else True
    if approval_enabled:
        if approval_tools is not None:
            approval_set = frozenset(approval_tools)
        elif "tools" in approval_cfg:
            approval_set = frozenset(str(t) for t in approval_cfg.get("tools") or [])
        else:
            approval_set = frozenset({"run_code", "run_shell", "ask_user"})
        hooks.append(ApprovalHook(approval_tools=approval_set))

    hooks.append(PromptInjectionGuardHook())

    if offload_cfg.get("enabled", True):
        max_chars = int(offload_cfg.get("max_chars", 12_000))
        hooks.append(ContextOffloadHook(max_chars=max_chars, offload_dir=offload_dir))

    citation_enabled = citation_cfg.get("enabled", True)
    if citation_enabled:
        strict = bool(
            citation_cfg.get("strict", "citation_guard" in pack.post_guards)
        )
        hooks.append(CitationGuardHook(strict=strict))

    hooks.append(AgentLensHook(observer=observer))
    return hooks
