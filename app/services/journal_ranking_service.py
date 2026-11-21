"""期刊分区服务：中科院分区（一二区）与 JCR 信息查询。

数据由 `app/management/import_journal_rankings.py` 导入 `journal_rankings` 表
（中科院分区表 2025 升级版 + JCR 2025）。本模块负责：
- 刊名规范化与论文 venue 匹配（大小写/标点/& 与 and 等差异）
- 内存索引缓存（21k+ 刊，单次查询全表，1 小时过期）
- 分区 → 质量分映射

匹配不到时返回 None（未知分区），由调用方决定是否过滤——默认保持
"未知不推"的严格语义，但空结果会由上层给出放宽提示。
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.journal_ranking import JournalRanking

logger = logging.getLogger(__name__)

_CACHE_TTL_S = 3600.0
_index_cache: dict[str, dict[str, Any]] | None = None
_index_loaded_at: float = 0.0

# 刊名前缀/后缀噪声（论文 venue 与分区表刊名的常见差异）
_PUNCT_RE = re.compile(r"[\(\)\[\]\{\}\.,;:'\"!?/\\|_\-–—]+")
_SPACE_RE = re.compile(r"\s+")


def normalize_journal_name(name: str | None) -> str:
    """规范化刊名：小写、&→and、去标点、压空白、去开头 the。"""
    text = str(name or "").strip().lower()
    if not text:
        return ""
    text = text.replace("&", " and ")
    text = _PUNCT_RE.sub(" ", text)
    text = _SPACE_RE.sub(" ", text).strip()
    if text.startswith("the "):
        text = text[4:]
    return text


def parse_cas_zone(raw: str | None) -> int | None:
    """解析分区字段：'3 [168/495]' → 3；无效返回 None。"""
    text = str(raw or "").strip()
    if not text:
        return None
    match = re.match(r"^([1-4])\b", text)
    return int(match.group(1)) if match else None


def score_zone_quality(zone: int | None) -> float:
    """分区 → 质量分（供推荐综合评分使用）。"""
    return {1: 0.95, 2: 0.8, 3: 0.55, 4: 0.4}.get(zone or 0, 0.3)


def zone_tier_label(zone: int | None) -> str | None:
    """分区 → 展示标签（写入 journal_tier 字段供模板/推荐文案直接显示）。"""
    return f"中科院{zone}区" if zone else None


async def _load_index(db: AsyncSession) -> dict[str, dict[str, Any]]:
    global _index_cache, _index_loaded_at
    now = time.monotonic()
    if _index_cache is not None and now - _index_loaded_at < _CACHE_TTL_S:
        return _index_cache
    index: dict[str, dict[str, Any]] = {}
    try:
        rows = (
            await db.execute(
                select(
                    JournalRanking.name,
                    JournalRanking.name_norm,
                    JournalRanking.cas_zone,
                    JournalRanking.cas_top,
                    JournalRanking.jcr_quartile,
                    JournalRanking.impact_factor,
                    JournalRanking.category_major,
                )
            )
        ).all()
        for name, name_norm, zone, top, quartile, impact, category in rows:
            key = name_norm or normalize_journal_name(name)
            if not key:
                continue
            index[key] = {
                "name": name,
                "zone": zone,
                "top": bool(top),
                "jcr_quartile": quartile,
                "impact_factor": impact,
                "category_major": category,
            }
    except Exception:
        # 表未建/查询失败：按"无分区数据"处理，不阻断推荐主流程
        logger.warning("加载期刊分区索引失败，按无数据处理", exc_info=True)
        index = {}
    _index_cache = index
    _index_loaded_at = now
    logger.info("期刊分区索引已加载：%d 刊", len(index))
    return index


def invalidate_index_cache() -> None:
    """导入/更新分区表后调用，强制下次查询重新加载。"""
    global _index_cache, _index_loaded_at
    _index_cache = None
    _index_loaded_at = 0.0


async def ranking_data_available(db: AsyncSession) -> bool:
    """分区表是否已导入（空表时上层应跳过一二区过滤，避免推荐被打空）。"""
    return bool(await _load_index(db))


def _lookup_venue(
    index: dict[str, dict[str, Any]], venue: str | None
) -> dict[str, Any] | None:
    """在分区索引里按刊名找记录：完整刊名 → 去括号 → 冒号副标题前的主名。

    刊名规范化会先去掉标点，所以"去括号/去副标题"必须在**规范化之前**做，
    否则括号和冒号早就没了，退路等于不存在。
    """
    raw = str(venue or "").strip()
    if not raw:
        return None
    candidates = [raw]
    if "(" in raw:
        candidates.append(re.sub(r"\([^)]*\)", " ", raw))
    if ":" in raw:
        base = raw.split(":", 1)[0]
        candidates.append(base)
        if "(" in base:
            candidates.append(re.sub(r"\([^)]*\)", " ", base))
    for candidate in candidates:
        key = normalize_journal_name(candidate)
        if key and (hit := index.get(key)):
            return hit
    return None


async def get_venue_ranking(
    db: AsyncSession, venue: str | None
) -> dict[str, Any] | None:
    """按论文 venue 查分区信息；匹配不到返回 None。

    依次尝试：完整刊名 → 去掉副标题（冒号/破折号后）→ 括号内容去掉后的主名。
    """
    index = await _load_index(db)
    if not index:
        return None
    return _lookup_venue(index, venue)


async def annotate_paper_rankings(
    db: AsyncSession, papers: list[dict[str, Any]]
) -> int:
    """按论文 venue 批量补中科院分区、JCR 分区与影响因子（就地修改，返回命中数）。

    检索结果来自多个来源，venue 质量参差；能对上分区表就补，对不上保持空值
    不猜。网页来源（X-MOL）抓到的 IF 会被本地分区表覆盖——本地表是权威值。
    """
    if not papers:
        return 0
    index = await _load_index(db)
    if not index:
        return 0
    hits = 0
    for paper in papers:
        if not isinstance(paper, dict):
            continue
        matched = _lookup_venue(index, paper.get("venue"))
        if not matched:
            continue
        hits += 1
        if matched.get("zone"):
            paper["cas_zone"] = matched["zone"]
        if matched.get("jcr_quartile"):
            paper["jcr_quartile"] = matched["jcr_quartile"]
        paper["journal_top"] = bool(matched.get("top"))
        if matched.get("impact_factor"):
            paper["impact_factor"] = matched["impact_factor"]
    return hits


def is_q1_q2(ranking: dict[str, Any] | None) -> bool:
    """是否中科院大类一区或二区。"""
    return bool(ranking and ranking.get("zone") in (1, 2))
