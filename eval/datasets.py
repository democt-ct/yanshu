"""评测数据集管理：发现、加载与统计。

- 仓库内 `eval/datasets/*.jsonl`：通用种子评测集（无真实文献内容，可提交）。
- `eval/datasets/local/*.jsonl`：基于真实语料的黄金评测集（含文档/分块 id，
  属于个人数据，已在 .gitignore 中排除）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DATASETS_DIR = Path(__file__).resolve().parent / "datasets"
LOCAL_DATASETS_DIR = DATASETS_DIR / "local"

REQUIRED_FIELDS = ("id", "query")


def _dataset_files() -> list[Path]:
    """返回所有数据集文件：先仓库种子集，再本地黄金集。"""
    files = sorted(DATASETS_DIR.glob("*.jsonl"))
    files += sorted(LOCAL_DATASETS_DIR.glob("*.jsonl"))
    return files


def _key_of(path: Path) -> str:
    return path.stem


def _has_golden(entry: dict[str, Any]) -> bool:
    return bool(
        entry.get("expected_doc_ids")
        or entry.get("expected_chunk_ids")
        or entry.get("expected_wiki_page_ids")
    )


def _load_entries(path: Path) -> list[dict[str, Any]]:
    """加载单个 JSONL 文件并校验必填字段。"""
    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        entry = json.loads(line)
        for field in REQUIRED_FIELDS:
            if not entry.get(field):
                raise ValueError(
                    f"数据集 {path.name} 条目缺少字段 {field}: {line[:120]}"
                )
        entries.append(entry)
    return entries


def list_datasets() -> list[dict[str, Any]]:
    """列出所有可用数据集及其统计信息（供评测界面展示）。"""
    result: list[dict[str, Any]] = []
    for path in _dataset_files():
        entries = _load_entries(path)
        result.append(
            {
                "key": _key_of(path),
                "path": str(path),
                "total": len(entries),
                "with_golden": sum(1 for e in entries if _has_golden(e)),
                "directions": sorted(
                    {
                        e.get("research_direction", "")
                        for e in entries
                        if e.get("research_direction")
                    }
                ),
                "local": path.parent == LOCAL_DATASETS_DIR,
            }
        )
    return result


def resolve_dataset(key: str) -> Path:
    """按 key 解析数据集文件，不存在时抛 KeyError。"""
    for path in _dataset_files():
        if _key_of(path) == key:
            return path
    raise KeyError(f"评测数据集不存在: {key}")


def load_dataset(key: str) -> list[dict[str, Any]]:
    """加载数据集条目列表。"""
    path = resolve_dataset(key)
    entries = _load_entries(path)
    if not entries:
        raise ValueError(f"评测数据集为空: {key}")
    return entries
