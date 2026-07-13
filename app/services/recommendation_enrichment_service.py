"""推荐规则离线 LLM 富化服务。

该模块负责在后台（Celery 任务或手动脚本）调用 LLM，生成研究方向核心术语、
查询模板和 venue 别名映射，并写入数据库。在线推荐路径不调用此模块，
从而保证零额外 LLM 延迟。
"""

import json
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.recommendation import DirectionProfile, VenueAlias
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)
settings = get_settings()


_DIRECTION_PROFILE_PROMPT = """你是学术文献检索领域的专家 curator。

研究方向：{direction}

请为该研究生成高质量的核心术语和搜索查询模板，用于学术推荐系统过滤不相关论文。

要求：
1. core_terms：高精度术语列表（中英文均可）。包含该方向的代表性任务、方法、模型、数据集等。
   术语应足够具体，使得标题/摘要包含该术语的论文大概率属于该方向。
2. query_templates：3-5 个适合 OpenAlex / Semantic Scholar 的英文查询模板。
   模板可以包含占位符如 {{keyword}}，便于运行时注入用户关键词。
3. 避免单独使用 "machine learning"、"deep learning" 等过于宽泛的词作为核心术语。
4. 只输出合法 JSON，不要解释。

输出格式：
{{
  "core_terms": ["term1", "term2", ...],
  "query_templates": ["template1", "template2 {{keyword}}", ...]
}}
"""


_VENUE_ALIAS_PROMPT = """你是学术出版 venue 名称规范化专家。

以下是一个标准 venue 名称列表：
{venues}

对每个标准名称，请生成 2-5 个在学术数据库（OpenAlex、Semantic Scholar、DBLP）中可能出现的常见变体/缩写。

要求：
1. 变体必须是同一 venue 的等价名称（不要混入子会议或 workshop）。
2. 包含全称、常见缩写、带年份的形式等。
3. 只输出合法 JSON，不要解释。

输出格式：
{{
  "canonical_name": ["alias1", "alias2", ...],
  ...
}}
"""


async def _call_llm_for_json(prompt: str, *, max_tokens: int = 1000) -> dict[str, Any] | None:
    """调用 LLM 并解析 JSON 输出；失败时返回 None。"""
    if not settings.llm_api_key:
        return None

    try:
        client = get_async_client()
        response = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": 0.3,
                "max_tokens": max_tokens,
            },
            timeout=settings.recommendation_enrichment_timeout_seconds,
        )
        response.raise_for_status()
        data = response.json()
        content = (
            data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        )
        return _safe_parse_json(content)
    except Exception as exc:
        logger.warning("离线富化 LLM 调用失败: %s", exc)
        return None


def _safe_parse_json(text: str) -> dict[str, Any] | None:
    """安全解析 LLM 返回的 JSON，自动去除 Markdown 代码块。"""
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        import re

        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
        text = text.strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception as exc:
        logger.debug("离线富化 JSON 解析失败: %s", exc)
    return None


async def generate_direction_profile(
    direction: str,
    direction_label: str | None = None,
) -> dict[str, Any] | None:
    """为指定研究方向生成核心术语和查询模板。"""
    if not settings.recommendation_offline_enrichment_enabled:
        return None

    prompt = _DIRECTION_PROFILE_PROMPT.format(
        direction=direction_label or direction,
    )
    result = await _call_llm_for_json(prompt, max_tokens=800)
    if not result:
        return None

    core_terms = result.get("core_terms")
    query_templates = result.get("query_templates")
    if not isinstance(core_terms, list) or not isinstance(query_templates, list):
        logger.warning("LLM 返回的方向 profile 格式不正确: %s", result)
        return None

    return {
        "core_terms": [str(t) for t in core_terms],
        "query_templates": [str(t) for t in query_templates],
    }


async def generate_venue_aliases(
    venues: list[str],
) -> dict[str, list[str]] | None:
    """为给定 venue 列表生成别名映射。"""
    if not settings.recommendation_offline_enrichment_enabled:
        return None
    if not venues:
        return {}

    prompt = _VENUE_ALIAS_PROMPT.format(venues="\n".join(f"- {v}" for v in venues))
    result = await _call_llm_for_json(prompt, max_tokens=1200)
    if not result:
        return None

    aliases: dict[str, list[str]] = {}
    for canonical, alias_list in result.items():
        if isinstance(alias_list, list):
            aliases[canonical] = [str(a) for a in alias_list]
    return aliases


async def enrich_direction_profile(
    db: AsyncSession,
    direction: str,
    direction_label: str | None = None,
) -> DirectionProfile | None:
    """生成并保存指定方向的研究方向 profile。"""
    generated = await generate_direction_profile(direction, direction_label)
    if not generated:
        return None

    result = await db.execute(
        select(DirectionProfile).where(DirectionProfile.research_direction == direction)
    )
    profile = result.scalar_one_or_none()
    now = datetime.now(UTC)
    if profile is None:
        profile = DirectionProfile(
            research_direction=direction,
            core_terms=generated["core_terms"],
            query_templates=generated["query_templates"],
            version=1,
            generated_at=now,
        )
        db.add(profile)
    else:
        profile.core_terms = generated["core_terms"]
        profile.query_templates = generated["query_templates"]
        profile.version = (profile.version or 0) + 1
        profile.generated_at = now

    await db.commit()
    await db.refresh(profile)
    logger.info("已更新方向 profile: %s (version=%s)", direction, profile.version)
    return profile


async def enrich_venue_aliases(
    db: AsyncSession,
    venues: list[str],
) -> int:
    """生成并保存 venue 别名映射。返回新增/更新数量。"""
    aliases = await generate_venue_aliases(venues)
    if aliases is None:
        return 0

    count = 0
    now = datetime.now(UTC)
    for canonical, alias_list in aliases.items():
        for alias in alias_list:
            if not alias or alias.lower() == canonical.lower():
                continue
            result = await db.execute(
                select(VenueAlias).where(VenueAlias.alias == alias)
            )
            existing = result.scalar_one_or_none()
            if existing is None:
                db.add(
                    VenueAlias(
                        alias=alias,
                        canonical=canonical,
                        source="llm",
                        version=1,
                        generated_at=now,
                    )
                )
                count += 1
            elif existing.canonical != canonical:
                existing.canonical = canonical
                existing.version = (existing.version or 0) + 1
                existing.generated_at = now
                count += 1

    await db.commit()
    logger.info("已更新 %d 条 venue 别名", count)
    return count


async def load_direction_profile(
    db: AsyncSession,
    direction: str,
) -> dict[str, Any] | None:
    """从数据库加载方向 profile；不存在返回 None。"""
    result = await db.execute(
        select(DirectionProfile).where(DirectionProfile.research_direction == direction)
    )
    profile = result.scalar_one_or_none()
    if profile is None:
        return None
    return {
        "research_direction": profile.research_direction,
        "core_terms": profile.core_terms or [],
        "query_templates": profile.query_templates or [],
        "version": profile.version,
        "generated_at": profile.generated_at,
    }


async def load_venue_aliases(db: AsyncSession) -> dict[str, str]:
    """从数据库加载所有 venue 别名映射。"""
    result = await db.execute(select(VenueAlias))
    return {row.alias: row.canonical for row in result.scalars().all()}
