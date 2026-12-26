"""声明式场景包（Directory-as-Scenario-Pack）加载器与强校验注册表。

约定目录结构::

    app/scenarios/<scenario_id>/
    ├── manifest.yaml    # 声明式元数据、工具集、Hook 配置、预算、别名
    ├── agent.md         # 常驻 System Prompt（角色定位、工作原则、输出规范）
    └── skills/          # 可选：场景专属技能（带 YAML frontmatter 的 .md，渐进式索引）

服务启动时执行 Fail-Fast 校验：文件缺失、未知 Hook 名称、预算超出全局硬顶或
别名冲突都会在加载期直接抛出 ``ScenarioValidationError``。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.services.runtime.types import ScenarioPack
from app.services.skill_registry import SkillRegistry

# 平台不可突破的安全预算硬顶（任何 manifest 均不得超过）
MAX_ROUNDS_HARD_CAP = 100
MAX_BUDGET_S_HARD_CAP = 600.0
MAX_TOKEN_BUDGET_HARD_CAP = 500_000

DEFAULT_SCENARIOS_DIR = Path(__file__).resolve().parents[2] / "scenarios"
_SCENARIO_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?", re.DOTALL)

# 默认展示优先级（未列出的动态新增场景按 id 字母序跟在后面）
_PREFERRED_DISPLAY_ORDER = (
    "general_agent",
    "research",
    "enterprise",
    "learning_tutor",
)


class ScenarioValidationError(ValueError):
    """场景包结构或 manifest.yaml 校验失败时抛出的 Fail-Fast 异常。"""


class ApprovalHookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    tools: list[str] = Field(default_factory=lambda: ["run_code", "run_shell", "ask_user"])


class ContextOffloadHookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    max_chars: int = Field(default=12_000, ge=1_000, le=200_000)


class ContextCompactionHookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    trigger_tokens: int = Field(default=48_000, ge=2_000, le=400_000)
    keep_recent_messages: int = Field(default=10, ge=2, le=50)


class CitationGuardHookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    strict: bool = False


class ScenarioHooksConfig(BaseModel):
    """场景可声明的业务 Hook 配置（extra='forbid' 阻止未知 Hook 名称）。"""

    model_config = ConfigDict(extra="forbid")

    context_compaction: ContextCompactionHookConfig = Field(
        default_factory=ContextCompactionHookConfig
    )
    approval: ApprovalHookConfig = Field(default_factory=ApprovalHookConfig)
    context_offload: ContextOffloadHookConfig = Field(default_factory=ContextOffloadHookConfig)
    citation_guard: CitationGuardHookConfig = Field(default_factory=CitationGuardHookConfig)


class ScenarioBudgetConfig(BaseModel):
    """场景预算配置，强制不得超过全局硬顶。"""

    model_config = ConfigDict(extra="forbid")

    max_rounds: int = Field(default=12, ge=1, le=MAX_ROUNDS_HARD_CAP)
    budget_s: float = Field(default=240.0, gt=0.0, le=MAX_BUDGET_S_HARD_CAP)
    token_budget: int = Field(default=250_000, ge=1_000, le=MAX_TOKEN_BUDGET_HARD_CAP)


class ScenarioManifest(BaseModel):
    """单个场景包 manifest.yaml 的声明式 Schema。"""

    model_config = ConfigDict(extra="forbid")

    id: str
    label: str = Field(min_length=1, max_length=64)
    subtitle: str = Field(default="", max_length=200)
    visible: bool = True
    aliases: list[str] = Field(default_factory=list)
    skill_domain: str | None = None
    extra_skill_domains: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    core_tools: list[str] = Field(default_factory=list)
    hooks: ScenarioHooksConfig = Field(default_factory=ScenarioHooksConfig)
    budget: ScenarioBudgetConfig = Field(default_factory=ScenarioBudgetConfig)
    reasoning_effort: Literal["low", "medium", "high"] = "medium"

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SCENARIO_ID_RE.match(cleaned):
            raise ValueError(
                f"scenario id '{value}' must match ^[a-z0-9][a-z0-9_-]{{0,63}}$"
            )
        return cleaned

    @field_validator("aliases")
    @classmethod
    def _normalize_aliases(cls, value: list[str]) -> list[str]:
        seen: list[str] = []
        for raw in value:
            item = raw.strip().lower()
            if item and item not in seen:
                seen.append(item)
        return seen


@dataclass(frozen=True, slots=True)
class LoadedScenario:
    """加载并校验通过后的场景包内存表示。"""

    manifest: ScenarioManifest
    system_prompt: str
    manifest_hash: str
    directory: Path
    local_skills: tuple[dict[str, object], ...] = ()


def compute_manifest_hash(manifest_bytes: bytes, agent_bytes: bytes) -> str:
    """基于 manifest.yaml 与 agent.md 原文计算短 SHA-256 指纹（16 位十六进制）。"""
    hasher = hashlib.sha256()
    hasher.update(manifest_bytes)
    hasher.update(b"\n--AGENT-MD--\n")
    hasher.update(agent_bytes)
    return hasher.hexdigest()[:16]


def _scan_local_skills(skills_dir: Path) -> tuple[dict[str, object], ...]:
    """扫描场景目录下的 skills/，仅提取 frontmatter 索引（name + description）。"""
    if not skills_dir.is_dir():
        return ()

    candidates: list[Path] = []
    for entry in sorted(skills_dir.iterdir()):
        if entry.name.startswith(".") or entry.name.startswith("_"):
            continue
        if entry.is_file() and entry.suffix.lower() == ".md":
            candidates.append(entry)
        elif entry.is_dir():
            skill_md = entry / "SKILL.md"
            if skill_md.is_file():
                candidates.append(skill_md)

    catalog: list[dict[str, object]] = []
    for path in candidates:
        text = path.read_text(encoding="utf-8")
        match = _FRONTMATTER_RE.match(text)
        meta: dict[str, Any] = {}
        if match:
            parsed = yaml.safe_load(match.group(1))
            if isinstance(parsed, dict):
                meta = parsed
        name = str(meta.get("name") or path.stem).strip()
        description = str(meta.get("description") or "").strip()
        if not name:
            continue
        catalog.append(
            {
                "name": name,
                "description": description,
                "path": str(path),
                "source": "scenario",
            }
        )
    return tuple(catalog)


def load_scenario_dir(directory: Path) -> LoadedScenario:
    """加载并强校验单个场景包目录。"""
    manifest_path = directory / "manifest.yaml"
    agent_path = directory / "agent.md"

    if not manifest_path.is_file():
        raise ScenarioValidationError(f"场景目录缺少 manifest.yaml: {directory}")
    if not agent_path.is_file():
        raise ScenarioValidationError(f"场景目录缺少 agent.md: {directory}")

    manifest_bytes = manifest_path.read_bytes()
    agent_bytes = agent_path.read_bytes()

    try:
        raw_manifest = yaml.safe_load(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ScenarioValidationError(
            f"解析 manifest.yaml 失败 ({manifest_path}): {exc}"
        ) from exc

    if not isinstance(raw_manifest, dict):
        raise ScenarioValidationError(f"manifest.yaml 顶层必须是映射对象: {manifest_path}")

    try:
        manifest = ScenarioManifest.model_validate(raw_manifest)
    except ValidationError as exc:
        raise ScenarioValidationError(
            f"manifest.yaml 校验失败 ({manifest_path}): {exc}"
        ) from exc

    if manifest.id != directory.name:
        raise ScenarioValidationError(
            f"manifest.id '{manifest.id}' 与目录名 '{directory.name}' 不一致: {directory}"
        )

    try:
        system_prompt = agent_bytes.decode("utf-8").replace("\r\n", "\n").strip()
    except UnicodeDecodeError as exc:
        raise ScenarioValidationError(f"agent.md 必须为 UTF-8 编码 ({agent_path}): {exc}") from exc

    if not system_prompt:
        raise ScenarioValidationError(f"agent.md 内容不能为空: {agent_path}")

    manifest_hash = compute_manifest_hash(manifest_bytes, agent_bytes)
    local_skills = _scan_local_skills(directory / "skills")
    return LoadedScenario(
        manifest=manifest,
        system_prompt=system_prompt,
        manifest_hash=manifest_hash,
        directory=directory,
        local_skills=local_skills,
    )


class ScenarioRegistry:
    """扫描并管理目录下全部声明式场景包（支持 id 与 alias 解析）。"""

    def __init__(self, scenarios_dir: Path | str | None = None) -> None:
        self.scenarios_dir = Path(scenarios_dir) if scenarios_dir is not None else DEFAULT_SCENARIOS_DIR
        self._by_id: dict[str, LoadedScenario] = {}
        self._aliases: dict[str, str] = {}
        self.reload()

    def reload(self) -> None:
        if not self.scenarios_dir.is_dir():
            raise ScenarioValidationError(f"场景包根目录不存在: {self.scenarios_dir}")

        by_id: dict[str, LoadedScenario] = {}
        aliases: dict[str, str] = {}

        subdirs = sorted(
            p
            for p in self.scenarios_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".") and not p.name.startswith("_")
        )
        if not subdirs:
            raise ScenarioValidationError(f"场景包目录为空，未发现任何场景: {self.scenarios_dir}")

        for subdir in subdirs:
            loaded = load_scenario_dir(subdir)
            sid = loaded.manifest.id
            if sid in by_id:
                raise ScenarioValidationError(f"重复的场景 id: {sid}")
            by_id[sid] = loaded
            aliases[sid.lower()] = sid
            for alias in loaded.manifest.aliases:
                existing = aliases.get(alias)
                if existing is not None and existing != sid:
                    raise ScenarioValidationError(
                        f"场景别名冲突: '{alias}' 同时被 '{existing}' 和 '{sid}' 声明"
                    )
                aliases[alias] = sid

        self._by_id = by_id
        self._aliases = aliases

    def get(self, key: str | None) -> LoadedScenario | None:
        if not key:
            return None
        normalized = key.strip().lower()
        target_id = self._aliases.get(normalized)
        if target_id is None:
            return None
        return self._by_id.get(target_id)

    def resolve(self, key: str | None, *, default: str = "general_agent") -> LoadedScenario:
        found = self.get(key)
        if found is not None:
            return found
        fallback = self.get(default)
        if fallback is not None:
            return fallback
        return next(iter(self._by_id.values()))

    def list_loaded(self, *, visible_only: bool = True) -> list[LoadedScenario]:
        order_index = {name: idx for idx, name in enumerate(_PREFERRED_DISPLAY_ORDER)}
        items = [
            loaded
            for loaded in self._by_id.values()
            if not visible_only or loaded.manifest.visible
        ]
        items.sort(
            key=lambda item: (
                order_index.get(item.manifest.id, len(_PREFERRED_DISPLAY_ORDER)),
                item.manifest.id,
            )
        )
        return items

    def to_scenario_pack(
        self,
        loaded: LoadedScenario,
        *,
        skill_registry: SkillRegistry | None = None,
    ) -> ScenarioPack:
        manifest = loaded.manifest
        skills_by_name: dict[str, dict[str, object]] = {}
        domains_to_load: list[str] = []
        if manifest.skill_domain:
            domains_to_load.append(manifest.skill_domain)
        for extra_domain in manifest.extra_skill_domains:
            if extra_domain and extra_domain not in domains_to_load:
                domains_to_load.append(extra_domain)
        if domains_to_load:
            registry = skill_registry or SkillRegistry()
            for domain_name in domains_to_load:
                for entry in registry.catalog(domain=domain_name):
                    name = str(entry.get("name") or "")
                    if name and name not in skills_by_name:
                        skills_by_name[name] = dict(entry)
        for local_entry in loaded.local_skills:
            name = str(local_entry.get("name") or "")
            if name:
                skills_by_name[name] = dict(local_entry)

        post_guards: list[str] = []
        if manifest.hooks.citation_guard.enabled and manifest.hooks.citation_guard.strict:
            post_guards.append("citation_guard")

        return ScenarioPack(
            key=manifest.id,
            label=manifest.label,
            subtitle=manifest.subtitle,
            manifest_hash=loaded.manifest_hash,
            visible=manifest.visible,
            aliases=tuple(manifest.aliases),
            system_prompt=loaded.system_prompt,
            tools=tuple(manifest.tools),
            core_tools=tuple(manifest.core_tools),
            post_guards=tuple(post_guards),
            hooks_config=manifest.hooks.model_dump(),
            skill_domain=manifest.skill_domain,
            skills=tuple(skills_by_name.values()),
            max_rounds=manifest.budget.max_rounds,
            budget_s=manifest.budget.budget_s,
            token_budget=manifest.budget.token_budget,
            reasoning_effort=manifest.reasoning_effort,
        )


_GLOBAL_REGISTRY: ScenarioRegistry | None = None


def get_scenario_registry() -> ScenarioRegistry:
    """获取进程级全局 ScenarioRegistry 单例（首次调用执行 Fail-Fast 扫描校验）。"""
    global _GLOBAL_REGISTRY
    if _GLOBAL_REGISTRY is None:
        _GLOBAL_REGISTRY = ScenarioRegistry()
    return _GLOBAL_REGISTRY


def reset_scenario_registry() -> None:
    """重置全局单例（仅供测试或热重载使用）。"""
    global _GLOBAL_REGISTRY
    _GLOBAL_REGISTRY = None
