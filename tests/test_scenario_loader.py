"""声明式场景包（app/scenarios/）加载器、Fail-Fast 校验与动态扩展测试。"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.dependencies import get_current_user
from app.main import app
from app.services.mode_presets import KIND_AGENT, KIND_PIPELINE, KIND_QA, get_mode_preset
from app.services.runtime.scenario import (
    build_default_hooks,
    build_scenario_pack,
    list_scenario_packs,
)
from app.services.runtime.scenario_loader import (
    MAX_BUDGET_S_HARD_CAP,
    MAX_ROUNDS_HARD_CAP,
    MAX_TOKEN_BUDGET_HARD_CAP,
    ScenarioRegistry,
    ScenarioValidationError,
    get_scenario_registry,
)


def _write_pack(
    root: Path,
    pack_id: str,
    manifest_yaml: str,
    agent_md: str | None = "你是一个测试场景助手。",
    skills: dict[str, str] | None = None,
) -> Path:
    pack_dir = root / pack_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "manifest.yaml").write_text(manifest_yaml, encoding="utf-8")
    if agent_md is not None:
        (pack_dir / "agent.md").write_text(agent_md, encoding="utf-8")
    if skills:
        skills_dir = pack_dir / "skills"
        skills_dir.mkdir(parents=True, exist_ok=True)
        for filename, content in skills.items():
            (skills_dir / filename).write_text(content, encoding="utf-8")
    return pack_dir


def test_builtin_four_scenarios_and_legacy_aliases():
    """验证 4 个内置声明式场景包均可加载且旧别名映射准确。"""
    packs = list_scenario_packs(visible_only=True)
    ids = [p.key for p in packs]
    assert ids == ["general_agent", "research", "enterprise", "learning_tutor"]

    for pack in packs:
        assert pack.label
        assert pack.subtitle
        assert pack.system_prompt
        assert len(pack.manifest_hash) == 16

    # 旧别名映射验证
    assert build_scenario_pack("chat").key == "general_agent"
    assert build_scenario_pack("deep").key == "general_agent"
    assert build_scenario_pack("agent").key == "research"
    assert build_scenario_pack("enterprise").key == "enterprise"
    assert build_scenario_pack("tutor").key == "learning_tutor"

    # 关键策略差异验证
    general = build_scenario_pack("general_agent")
    assert "citation_guard" not in general.post_guards

    research = build_scenario_pack("research")
    assert research.skill_domain == "research"
    assert "citation_guard" in research.post_guards

    enterprise = build_scenario_pack("enterprise")
    assert enterprise.skill_domain == "enterprise"
    assert "citation_guard" in enterprise.post_guards
    assert set(enterprise.hooks_config["approval"]["tools"]) >= {
        "run_code",
        "run_shell",
        "ask_user",
    }

    tutor = build_scenario_pack("learning_tutor")
    assert "run_code" not in tutor.tools
    assert "run_shell" not in tutor.tools
    assert {"search_knowledge", "read_document", "list_documents"} <= set(tutor.tools)
    assert any(s.get("name") == "feynman-architecture-walkthrough" for s in tutor.skills)
    tutor_hooks = [h.name for h in build_default_hooks(tutor)]
    assert tutor_hooks == [
        "tenant_quota",
        "security_policy",
        "context_compaction",
        "turn_budget",
        "prompt_injection_guard",
        "context_offload",
        "agentlens",
    ]


def test_mode_presets_backward_compatibility_and_dynamic_adaptation():
    """旧版 mode 参数保持原有链路类型，新场景 ID 动态适配为 KIND_AGENT。"""
    assert get_mode_preset("chat").kind == KIND_QA
    assert get_mode_preset("deep").kind == KIND_PIPELINE
    assert get_mode_preset("agent").kind == KIND_AGENT

    enterprise_preset = get_mode_preset("enterprise")
    assert enterprise_preset.kind == KIND_AGENT
    enterprise_md = (
        Path(__file__).resolve().parents[1] / "app" / "scenarios" / "enterprise" / "agent.md"
    ).read_text(encoding="utf-8").strip()
    assert enterprise_preset.system_prompt == enterprise_md

    tutor_preset = get_mode_preset("learning_tutor")
    assert tutor_preset.kind == KIND_AGENT
    assert tutor_preset.key == "learning_tutor"
    assert "run_code" not in tutor_preset.tools
    assert get_mode_preset("tutor").key == "learning_tutor"


def test_fail_fast_on_budget_overflow(tmp_path: Path):
    """预算超过平台全局硬顶时，加载期直接抛出 ScenarioValidationError。"""
    _write_pack(
        tmp_path,
        "over_rounds",
        f"""
id: over_rounds
label: 超轮次
budget:
  max_rounds: {MAX_ROUNDS_HARD_CAP + 1}
  budget_s: 120
  token_budget: 100000
""",
    )
    with pytest.raises(ScenarioValidationError):
        ScenarioRegistry(tmp_path)

    bad_time = tmp_path / "case_time"
    _write_pack(
        bad_time,
        "over_time",
        f"""
id: over_time
label: 超时长
budget:
  max_rounds: 5
  budget_s: {MAX_BUDGET_S_HARD_CAP + 10}
  token_budget: 100000
""",
    )
    with pytest.raises(ScenarioValidationError):
        ScenarioRegistry(bad_time)

    bad_tokens = tmp_path / "case_tokens"
    _write_pack(
        bad_tokens,
        "over_tokens",
        f"""
id: over_tokens
label: 超Token
budget:
  max_rounds: 5
  budget_s: 60
  token_budget: {MAX_TOKEN_BUDGET_HARD_CAP + 1}
""",
    )
    with pytest.raises(ScenarioValidationError):
        ScenarioRegistry(bad_tokens)


def test_fail_fast_on_unknown_hook_and_missing_agent_md(tmp_path: Path):
    """未知 Hook 名称或缺失 agent.md 时，加载期直接报错。"""
    unknown_hook_root = tmp_path / "unknown_hook"
    _write_pack(
        unknown_hook_root,
        "bad_hook",
        """
id: bad_hook
label: 非法Hook
hooks:
  nonexistent_hook:
    enabled: true
""",
    )
    with pytest.raises(ScenarioValidationError):
        ScenarioRegistry(unknown_hook_root)

    missing_agent_root = tmp_path / "missing_agent"
    _write_pack(
        missing_agent_root,
        "no_agent_md",
        """
id: no_agent_md
label: 缺Prompt
""",
        agent_md=None,
    )
    with pytest.raises(ScenarioValidationError):
        ScenarioRegistry(missing_agent_root)


def test_dynamic_temp_scenario_discovery_without_code_changes(tmp_path: Path):
    """新增临时场景包目录无需改任何 Python 代码，即可被自动发现并组装独立 Hook 链。"""
    _write_pack(
        tmp_path,
        "code_reviewer",
        """
id: code_reviewer
label: 代码审查官
subtitle: 专注架构与安全缺陷定位
visible: true
aliases:
  - review
tools:
  - read_document
  - search_knowledge
hooks:
  approval:
    enabled: false
    tools: []
  context_offload:
    enabled: true
    max_chars: 8000
  citation_guard:
    enabled: true
    strict: true
budget:
  max_rounds: 6
  budget_s: 90
  token_budget: 120000
reasoning_effort: high
""",
        agent_md="你是资深代码审查官，优先指出安全风险与架构边界问题。",
        skills={
            "pr-checklist.md": (
                "---\n"
                "name: pr-checklist\n"
                "description: 审查 PR 时的五步检查清单\n"
                "---\n\n"
                "# PR Checklist\n1. 检查鉴权。\n"
            )
        },
    )

    registry = ScenarioRegistry(tmp_path)
    pack = build_scenario_pack("review", registry=registry)
    assert pack.key == "code_reviewer"
    assert pack.label == "代码审查官"
    assert pack.subtitle == "专注架构与安全缺陷定位"
    assert len(pack.manifest_hash) == 16
    assert pack.max_rounds == 6
    assert pack.reasoning_effort == "high"
    assert "citation_guard" in pack.post_guards
    assert len(pack.skills) == 1
    assert pack.skills[0]["name"] == "pr-checklist"
    assert pack.skills[0]["description"] == "审查 PR 时的五步检查清单"

    hooks = build_default_hooks(pack)
    hook_names = [h.name for h in hooks]
    # 平台底座底线（security_policy / turn_budget / agentlens）始终挂载，
    # approval 被 manifest 关闭，citation_guard 按 manifest 启用
    assert hook_names == [
        "tenant_quota",
        "security_policy",
        "context_compaction",
        "turn_budget",
        "prompt_injection_guard",
        "context_offload",
        "citation_guard",
        "agentlens",
    ]


@pytest.mark.asyncio
async def test_api_v2_list_scenarios_endpoint():
    """GET /api/v2/scenarios 返回全部可见声明式场景包。"""
    fake_user = SimpleNamespace(id=uuid.uuid4(), username="scenario_tester")
    app.dependency_overrides[get_current_user] = lambda: fake_user
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.get("/api/v2/scenarios")
        assert resp.status_code == 200
        body = resp.json()
        scenarios = body["scenarios"]
        assert [s["id"] for s in scenarios] == [
            "general_agent",
            "research",
            "enterprise",
            "learning_tutor",
        ]
        reg = get_scenario_registry()
        for item in scenarios:
            loaded = reg.get(item["id"])
            assert loaded is not None
            assert item["manifest_hash"] == loaded.manifest_hash
            assert item["label"] == loaded.manifest.label
            assert item["subtitle"] == loaded.manifest.subtitle
    finally:
        app.dependency_overrides.pop(get_current_user, None)
