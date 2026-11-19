"""技能注册表（PLAN：agent 模式技能接口）。

技能 = agent_skills/<name>/ 目录（SKILL.md 路由器 + manifest/分片文件）。
智能体通过两个工具渐进加载：先 load_skill 拿路由器与文件清单，
需要细节再 read_skill_file 读分片——与 ZCode/Claude 的 Skill 机制同构，
且天然控制上下文成本（路由器 ≤16k 字符、分片单次 ≤8k）。

技能来自通用科研技能库（nature-*），加载时注入本系统工具适配说明
（MCP/网络工具 → 本系统对应工具），避免模型照抄不可用的指令。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

SKILLS_DIR = Path(__file__).resolve().parent.parent / "agent_skills"
SKILL_MD_MAX_CHARS = 16000
FRAGMENT_MAX_CHARS = 8000

# 本系统适配说明：通用技能库里的工具名与本系统工具的映射（加载结果前置）
ADAPTATION_PREAMBLE = (
    "【本系统适配说明】本技能来自通用科研技能库。文中提到的外部工具在本系统的对应：\n"
    "- 联网检索/MCP 搜索 → search_web_papers\n"
    "- 本地文献库检索 → search_knowledge\n"
    "- 读文献全文 → read_document\n"
    "- 执行 Python（绘图/pptx/统计/文件处理）→ run_code（沙箱断网；"
    "已预装 numpy/pandas/matplotlib/python-pptx）\n"
    "- 读取产物 → read_artifact；引用格式 → export_citation；"
    "入库 → save_to_library；问用户 → ask_user\n"
    "- 技能目录内其他文件（manifest/分片）用 read_skill_file 读取\n"
    "技能中与本系统工具冲突或引用不存在工具的指令，以本系统为准；"
    "示例图片等资产未随技能安装，不影响方法本身。"
)

# 中文触发说明（斜杠菜单/工具描述共用一份事实源）
SKILL_LABELS = {
    "nature-paper2ppt": "论文做PPT/组会汇报",
    "nature-academic-search": "检索策略/引文核对",
    "nature-citation": "引用格式生成",
    "nature-reader": "论文精读",
    "nature-reviewer": "审稿视角分析",
    "nature-writing": "论文写作",
    "nature-polishing": "润色/降重",
    "nature-literature-pipeline": "综述流水线",
    "nature-figure": "科研绘图",
    "nature-statistics": "统计方法",
    "nature-paper-card": "论文要点卡片",
    "nature-ref-verifier": "参考文献验证",
}

# 短别名（斜杠命令高频场景）：/ppt → nature-paper2ppt 等
SKILL_ALIASES = {
    "ppt": "nature-paper2ppt",
    "综述": "nature-literature-pipeline",
    "引用": "nature-citation",
    "精读": "nature-reader",
    "润色": "nature-polishing",
    "审稿": "nature-reviewer",
    "检索": "nature-academic-search",
    "绘图": "nature-figure",
    "图表": "nature-figure",
    "统计": "nature-statistics",
    "卡片": "nature-paper-card",
    "验证": "nature-ref-verifier",
}
ALIAS_TO_SKILL = {**SKILL_ALIASES}


_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_NAME_RE = re.compile(r"^name:\s*[\"']?([^\"'\n]+?)[\"']?\s*$", re.MULTILINE)
_DESC_RE = re.compile(r"^description:\s*[\"']?(.*?)[\"']?\s*$", re.MULTILINE | re.DOTALL)


class SkillRegistry:
    """扫描 agent_skills/ 目录，提供目录清单与渐进加载。"""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root else SKILLS_DIR

    def resolve_alias(self, name: str) -> str | None:
        """别名/全名 → 已安装技能名；未知返回 None（调用方当普通文本）。"""
        candidate = SKILL_ALIASES.get(name) or name
        return candidate if self._skill_dir(candidate) else None

    def _skill_dir(self, name: str) -> Path | None:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            return None
        path = self.root / name
        if (path / "SKILL.md").is_file():
            return path
        return None

    def catalog(self) -> list[dict[str, Any]]:
        """全部技能清单：name + description（供工具描述与提示词使用）。"""
        items: list[dict[str, Any]] = []
        if not self.root.is_dir():
            return items
        for skill_md in sorted(self.root.glob("*/SKILL.md")):
            try:
                text = skill_md.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            m = _FRONTMATTER_RE.match(text)
            body = m.group(1) if m else text[:2000]
            name_m = _NAME_RE.search(body)
            desc_m = _DESC_RE.search(body)
            items.append(
                {
                    "name": name_m.group(1).strip() if name_m else skill_md.parent.name,
                    "dir": skill_md.parent.name,
                    "label": SKILL_LABELS.get(
                        name_m.group(1).strip() if name_m else skill_md.parent.name,
                        "科研技能",
                    ),
                    "description": (desc_m.group(1).strip() if desc_m else "")[:160],
                }
            )
        return items

    def load(self, name: str) -> dict[str, Any]:
        """加载技能路由器：SKILL.md 内容 + 可用分片文件清单。"""
        skill_dir = self._skill_dir(name)
        if skill_dir is None:
            return {
                "found": False,
                "available": [c["dir"] for c in self.catalog()],
                "error": f"技能不存在：{name}",
            }
        md_path = skill_dir / "SKILL.md"
        content = md_path.read_text(encoding="utf-8", errors="ignore")
        truncated = len(content) > SKILL_MD_MAX_CHARS
        if truncated:
            content = content[:SKILL_MD_MAX_CHARS] + "\n...[路由器截断，用 read_skill_file 继续]"
        files = [
            str(p.relative_to(skill_dir))
            for p in sorted(skill_dir.rglob("*"))
            if p.is_file() and p.name != "SKILL.md" and p.suffix in {".md", ".yaml", ".yml", ".py", ".json"}
        ]
        return {
            "found": True,
            "skill": name,
            "adaptation": ADAPTATION_PREAMBLE,
            "content": content,
            "truncated": truncated,
            "files": files,
        }

    def load_with_core(
        self, name: str, max_total_chars: int = 24_000
    ) -> dict[str, Any]:
        """加载路由器 + manifest.always_load 核心层（一次到位，减少多轮读）。

        适用于所有技能：manifest.yaml 的 always_load 声明核心方法论文件
        （含 ../nature-shared 这类共享层，缺失时跳过并列入 missing）。
        单个文件 ≤ FRAGMENT_MAX_CHARS，总量 ≤ max_total_chars，超出部分
        列入 missing 由模型用 read_skill_file 按需补读。
        """
        loaded = self.load(name)
        if not loaded.get("found"):
            return loaded

        skill_dir = self._skill_dir(name)
        assert skill_dir is not None
        root = self.root.resolve()
        core: list[dict[str, Any]] = []
        missing: list[str] = []
        total = 0

        always: list[str] = []
        manifest_path = skill_dir / "manifest.yaml"
        if manifest_path.is_file():
            try:
                data = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
                always = [
                    str(item).strip()
                    for item in (data.get("always_load") or [])
                    if str(item).strip()
                ]
            except Exception:
                logger.warning("技能 manifest 解析失败: %s", name, exc_info=True)

        for rel in always:
            target = (skill_dir / rel).resolve()
            if not str(target).startswith(str(root)) or not target.is_file():
                missing.append(rel)
                continue
            text = target.read_text(encoding="utf-8", errors="ignore")
            truncated = len(text) > FRAGMENT_MAX_CHARS
            if truncated:
                text = text[:FRAGMENT_MAX_CHARS] + "\n...[截断]"
            if total + len(text) > max_total_chars:
                missing.append(f"{rel}（超出总长上限，未随本次加载）")
                continue
            total += len(text)
            core.append({"path": rel, "content": text, "truncated": truncated})

        loaded["core"] = core
        loaded["core_chars"] = total
        loaded["missing"] = missing
        return loaded

    def read_file(self, name: str, rel_path: str) -> dict[str, Any]:
        """读技能目录内的分片文件（路径穿越防护 + 尺寸上限）。"""
        skill_dir = self._skill_dir(name)
        if skill_dir is None:
            return {"found": False, "error": f"技能不存在：{name}"}
        rel = rel_path.strip().lstrip("/")
        if not rel or ".." in rel or "\\" in rel:
            return {"found": False, "error": "路径不合法"}
        target = (skill_dir / rel).resolve()
        if not str(target).startswith(str(skill_dir.resolve())) or not target.is_file():
            return {"found": False, "error": f"分片不存在：{rel_path}"}
        content = target.read_text(encoding="utf-8", errors="ignore")
        truncated = len(content) > FRAGMENT_MAX_CHARS
        if truncated:
            content = content[:FRAGMENT_MAX_CHARS] + "\n...[截断]"
        return {
            "found": True,
            "skill": name,
            "path": rel,
            "content": content,
            "truncated": truncated,
        }


_skill_registry = SkillRegistry()


def get_skill_registry() -> SkillRegistry:
    return _skill_registry
