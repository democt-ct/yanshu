"""Wiki 生成服务：将文献消化为结构化 wiki 页面。"""

import asyncio
import contextlib
import json
import logging
import re
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.document import Document
from app.models.wiki_link import WikiLink
from app.models.wiki_page import WikiPage
from app.services.embedding_service import embed_texts
from app.services.wiki_markdown import (
    extract_wiki_links,
    now_iso,
    slugify,
    strip_wiki_frontmatter,
)

logger = logging.getLogger(__name__)
settings = get_settings()


ANALYSIS_PROMPT = """你是一位知识库整理专家，专注于{direction_label}领域。请阅读以下文献内容，提取与该研究方向相关的核心知识并返回严格的 JSON。

文献内容：
{text}

请返回以下结构的 JSON（不要包含 markdown 代码块）：
{{
  "source_summary": "一句话概括这篇文献的核心观点",
  "entities": [
    {{
      "name": "实体名称",
      "type": "concept",
      "relevance": "high",
      "confidence": "EXTRACTED",
      "evidence": "原文中的简短证据"
    }}
  ],
  "topics": [
    {{
      "name": "主题名称",
      "importance": "high"
    }}
  ],
  "connections": [
    {{
      "from": "实体A",
      "to": "实体B",
      "type": "关系",
      "confidence": "INFERRED",
      "evidence": "推理依据"
    }}
  ],
  "contradictions": [],
  "key_points": ["要点1", "要点2", "要点3"],
  "quotes": ["值得保留的原文摘录1", "原文摘录2"]
}}

要求：
- entities 数量控制在 {max_entities} 个以内，优先选择文献直接提到的关键概念
- topics 数量控制在 {max_topics} 个以内，代表文献涉及的研究主题
- confidence 只能是 EXTRACTED、INFERRED、AMBIGUOUS、UNVERIFIED 之一
- quotes 必须是原文中逐字摘录的句子，不要改写、翻译或概括；找不到值得摘录的句子就留空
- 用中文输出
"""


def _pseudo_analysis(text: str, max_entities: int, max_topics: int) -> dict[str, Any]:
    """未配置 LLM_API_KEY 时的规则化分析。"""
    # 简单关键词提取：按频率取词
    words = re.findall(r"[\u4e00-\u9fa5]{2,8}", text)
    from collections import Counter

    freq = Counter(words)
    stopwords = {
        "我们",
        "他们",
        "可以",
        "这个",
        "一个",
        "什么",
        "进行",
        "通过",
        "需要",
        "成为",
        "本文",
    }
    candidates = [w for w, _ in freq.most_common(50) if w not in stopwords]

    entities = []
    for i, name in enumerate(candidates[:max_entities], start=1):
        entities.append(
            {
                "name": name,
                "type": "concept",
                "relevance": "high" if i <= 3 else "medium",
                "confidence": "EXTRACTED",
                "evidence": "伪模式：从文本频率中提取",
            }
        )

    topics = []
    if entities:
        topics.append({"name": f"{entities[0]['name']}研究", "importance": "high"})
    if len(entities) > 1:
        topics.append({"name": f"{entities[1]['name']}与应用", "importance": "medium"})
    topics = topics[:max_topics]

    key_points = [
        "（伪模式）这是从文献中提取的核心要点占位符。",
        "配置真实 LLM_API_KEY 后将看到基于原文的要点分析。",
    ]
    if entities:
        key_points.append(f"文献涉及的关键概念包括：{', '.join(e['name'] for e in entities[:3])}。")

    return {
        "source_summary": "（伪模式）文献核心观点摘要占位符。",
        "entities": entities,
        "topics": topics,
        "connections": [],
        "contradictions": [],
        "key_points": key_points,
        "quotes": ["（伪模式）原文摘录占位符。"],
    }


_PLACEHOLDER_MARKERS = ("伪模式", "占位符")
_QUOTE_MIN_CHARS = 8


def _normalize_for_trace(text: str) -> str:
    """归一化文本用于可溯源校验：去空白、统一大小写。"""
    return re.sub(r"\s+", "", text).casefold()


def validate_analysis(analysis: dict[str, Any], text: str) -> dict[str, Any]:
    """规则门控：丢弃无法溯源到原文的 quotes/entities 与占位符内容。

    LLM 分析结果直接写入 wiki 前必须经过此校验：
    - quotes 去空白后必须是原文子串（LLM 常改写或杜撰“原文摘录”）；
    - entities 名称必须出现在原文中；
    - key_points 丢弃空串与伪模式占位内容。
    校验只丢弃字段，不抛出异常，保证 wiki 生成流水线不中断。
    """
    normalized_source = _normalize_for_trace(text)
    dropped = {"quotes": 0, "entities": 0, "key_points": 0}

    quotes: list[str] = []
    for quote in analysis.get("quotes") or []:
        if not isinstance(quote, str):
            dropped["quotes"] += 1
            continue
        cleaned = _normalize_for_trace(quote.strip().strip('>\"\'“”‘’'))
        if len(cleaned) >= _QUOTE_MIN_CHARS and cleaned in normalized_source:
            quotes.append(quote)
        else:
            dropped["quotes"] += 1
    analysis["quotes"] = quotes

    entities: list[dict[str, Any]] = []
    for entity in analysis.get("entities") or []:
        name = entity.get("name", "") if isinstance(entity, dict) else ""
        if name and _normalize_for_trace(str(name)) in normalized_source:
            entities.append(entity)
        else:
            dropped["entities"] += 1
    analysis["entities"] = entities

    key_points: list[str] = []
    for point in analysis.get("key_points") or []:
        if (
            isinstance(point, str)
            and point.strip()
            and not any(marker in point for marker in _PLACEHOLDER_MARKERS)
        ):
            key_points.append(point)
        else:
            dropped["key_points"] += 1
    analysis["key_points"] = key_points

    if any(dropped.values()):
        logger.info("Wiki 分析门控丢弃不可溯源内容 dropped=%s", dropped)
    return analysis


SCORE_PROMPT = """你是知识库质量审核员。请对下面这份「文献分析结果」做整体质量评分，
从两个维度判断：忠实性（内容是否有原文依据、无编造痕迹）与相关性（是否贴合文献主题）。

文献原文（节选）：
{source_excerpt}

分析结果：
{analysis_digest}

只输出 JSON（不要 markdown 代码块）：
{{"score": 0.0-1.0, "issues": ["具体问题，无问题则空数组"]}}

评分参考：内容具体、有原文依据、贴合主题 → 0.8 以上；存在明显套话/与原文脱节/疑似
编造 → 0.6 以下。


"""


def _analysis_digest(analysis: dict[str, Any]) -> str:
    """构造评分用的分析摘要（不含长 quotes，控制 prompt 体积）。"""
    entities = "、".join(
        str(e.get("name")) for e in analysis.get("entities") or [] if isinstance(e, dict)
    )
    topics = "、".join(
        str(t.get("name")) for t in analysis.get("topics") or [] if isinstance(t, dict)
    )
    points = "\n".join(f"- {p}" for p in (analysis.get("key_points") or [])[:5])
    return (
        f"摘要：{analysis.get('source_summary', '')}\n"
        f"实体：{entities or '（无）'}\n主题：{topics or '（无）'}\n要点：\n{points or '（无）'}"
    )


async def score_analysis(analysis: dict[str, Any], text: str) -> tuple[float, list[str]]:
    """LLM 整体评分分析结果；任何失败 fail-open 返回满分，不阻断流水线。"""
    if not settings.llm_api_key:
        return 1.0, []
    prompt = SCORE_PROMPT.format(
        source_excerpt=text[:3000],
        analysis_digest=_analysis_digest(analysis),
    )
    try:
        content = await _llm_completion(prompt, temperature=0.0, timeout=60.0)
        data = _extract_json(content)
        score = float(data.get("score", 1.0))
        issues = [str(i) for i in (data.get("issues") or []) if str(i).strip()]
        return max(0.0, min(score, 1.0)), issues
    except Exception as exc:
        logger.warning("Wiki 质量评分失败，fail-open 放行: %s", exc)
        return 1.0, []


class _LLMCredentialError(Exception):
    """LLM 凭据无效（401）：调用方回退伪模式。"""


async def _llm_completion(prompt: str, *, temperature: float = 0.3, timeout: float = 120.0) -> str:
    """调用 LLM 并返回文本内容；401 抛 _LLMCredentialError，其余错误原样抛出。"""
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={
                "model": settings.llm_model,
                "messages": [
                    {
                        "role": "system",
                        "content": "你是一个严谨的知识库整理助手，只返回合法 JSON。",
                    },
                    {"role": "user", "content": prompt},
                ],
                "temperature": temperature,
            },
        )
        if response.status_code == 401:
            raise _LLMCredentialError("LLM API 401 Unauthorized")
        response.raise_for_status()
        data = response.json()
    return data["choices"][0]["message"]["content"]


def _extract_json(content: str) -> dict[str, Any]:
    """剥离 <think> 思考段与 markdown 代码块后解析 JSON。"""
    from app.services.rag_service import strip_think_tags

    content = strip_think_tags(content).strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    return json.loads(content)


MAP_PROMPT = """你是知识库整理助手，专注于{direction_label}领域。以下是一篇文献的第 {index}/{total} 部分内容。只基于这部分内容提取信息，返回严格 JSON（不要包含 markdown 代码块）：
{{
  "facts": ["本部分的关键论断、方法、实验结果（保留具体数字与数据集名），每条一句"],
  "entities": ["本部分直接提到的关键概念/方法/数据集，必须是原文用词"],
  "quotes": ["本部分值得保留的原文逐字摘录，不要改写、翻译或概括，最多 3 条"]
}}

没有可提取内容时对应数组留空。

文献内容：
{batch_text}
"""

REDUCE_PROMPT = """你是一位知识库整理专家，专注于{direction_label}领域。以下是从同一篇文献各部分提取的事实卡片。请综合全部卡片，返回严格的 JSON（不要包含 markdown 代码块）：
{{
  "source_summary": "一句话概括这篇文献的核心观点",
  "entities": [
    {{
      "name": "实体名称",
      "type": "concept",
      "relevance": "high",
      "confidence": "EXTRACTED",
      "evidence": "来自事实卡片的简短证据"
    }}
  ],
  "topics": [
    {{
      "name": "主题名称",
      "importance": "high"
    }}
  ],
  "connections": [
    {{
      "from": "实体A",
      "to": "实体B",
      "type": "关系",
      "confidence": "INFERRED",
      "evidence": "推理依据"
    }}
  ],
  "contradictions": [],
  "key_points": ["要点1", "要点2", "要点3"],
  "quotes": ["原文摘录1", "原文摘录2"]
}}

要求：
- entities 数量控制在 {max_entities} 个以内，name 只能来自卡片中的 entities，合并同义实体
- topics 数量控制在 {max_topics} 个以内，代表文献涉及的研究主题
- quotes 只能从卡片 quotes 中原样选取，不得改写
- key_points 必须有卡片 facts 依据，不得杜撰
- confidence 只能是 EXTRACTED、INFERRED、AMBIGUOUS、UNVERIFIED 之一
- 用中文输出

事实卡片：
{cards}
"""


def _split_for_map(text: str, batch_chars: int, max_batches: int) -> list[str]:
    """把全文按段落边界切成 ≤batch_chars 的批次，最多 max_batches 批（超出截断并记日志）。"""
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    batches: list[str] = []
    current: list[str] = []
    current_len = 0

    def flush() -> None:
        nonlocal current, current_len
        if current:
            batches.append("\n\n".join(current))
            current, current_len = [], 0

    for para in paragraphs:
        while len(para) > batch_chars:
            # 超长段落硬切，避免单个批次超出上下文
            flush()
            batches.append(para[:batch_chars])
            para = para[batch_chars:]
        if current_len + len(para) > batch_chars:
            flush()
        current.append(para)
        current_len += len(para)
    flush()

    if len(batches) > max_batches:
        logger.warning("文献超出 map 批次上限 max_batches=%d，超出部分截断", max_batches)
        batches = batches[:max_batches]
    return batches


def _format_fact_cards(cards: list[dict[str, Any]]) -> str:
    """把各批次的事实卡片格式化成 reduce prompt 输入。"""
    blocks: list[str] = []
    for i, card in enumerate(cards, start=1):
        facts = "\n".join(f"- {f}" for f in card.get("facts", [])) or "- （无）"
        entities = "、".join(card.get("entities", [])) or "（无）"
        quotes = "\n".join(f"- {q}" for q in card.get("quotes", [])) or "- （无）"
        blocks.append(f"卡片{i}：\n事实：\n{facts}\n实体：{entities}\n摘录：\n{quotes}")
    return "\n\n".join(blocks)


async def _analyze_document_mapreduce(text: str, direction_label: str) -> dict[str, Any]:
    """map-reduce 分层分析：全文分批提取事实卡片，再综合为结构化分析。

    解决单次调用 text[:8000] 只覆盖文献开头的问题。单个批次失败只丢弃该批；
    全部失败或 reduce 失败则抛出，由调用方回退单次分析。
    """
    batches = _split_for_map(text, settings.wiki_map_batch_chars, settings.wiki_map_max_batches)
    if len(batches) <= 1:
        raise ValueError("文本无需 map-reduce")

    semaphore = asyncio.Semaphore(settings.wiki_map_concurrency)

    async def _map_one(index: int, batch_text: str) -> dict[str, Any]:
        prompt = MAP_PROMPT.format(
            direction_label=direction_label,
            index=index,
            total=len(batches),
            batch_text=batch_text,
        )
        async with semaphore:
            content = await _llm_completion(prompt)
        return _extract_json(content)

    outcomes = await asyncio.gather(
        *(_map_one(i, batch) for i, batch in enumerate(batches, start=1)),
        return_exceptions=True,
    )
    cards: list[dict[str, Any]] = []
    for i, outcome in enumerate(outcomes, start=1):
        if isinstance(outcome, _LLMCredentialError):
            raise outcome
        if isinstance(outcome, Exception):
            logger.warning("Wiki map 批次 %d/%d 失败，跳过: %s", i, len(batches), outcome)
            continue
        if isinstance(outcome, dict):
            cards.append(outcome)
    if not cards:
        raise RuntimeError("map 阶段全部批次失败")

    reduce_prompt = REDUCE_PROMPT.format(
        direction_label=direction_label,
        max_entities=settings.wiki_max_entities_per_doc,
        max_topics=settings.wiki_max_topics_per_doc,
        cards=_format_fact_cards(cards),
    )
    return _extract_json(await _llm_completion(reduce_prompt))


async def analyze_document(text: str, research_direction: str | None = None) -> dict[str, Any]:
    """对文献文本做结构化分析。

    长文献（> WIKI_MAPREDUCE_MIN_CHARS）走 map-reduce 全文覆盖分析，
    失败时回退单次调用；短文献直接单次调用（只取前 8000 字符）。

    Args:
        text: 文献全文
        research_direction: 研究方向 key（如 "deep_clustering"），用于向 LLM 提供领域上下文
    """
    from app.constants import DIRECTION_LABELS

    direction_label = DIRECTION_LABELS.get(research_direction or "", "人工智能与机器学习")

    if not settings.llm_api_key:
        logger.debug("LLM_API_KEY 为空，使用伪模式分析")
        return _pseudo_analysis(
            text,
            settings.wiki_max_entities_per_doc,
            settings.wiki_max_topics_per_doc,
        )

    if len(text) > settings.wiki_mapreduce_min_chars:
        try:
            return await _analyze_document_mapreduce(text, direction_label)
        except _LLMCredentialError:
            # 凭据无效时重试没有意义，直接伪模式
            logger.warning("LLM API 返回 401 Unauthorized，回退到伪模式分析")
            return _pseudo_analysis(
                text,
                settings.wiki_max_entities_per_doc,
                settings.wiki_max_topics_per_doc,
            )
        except Exception:
            logger.exception("Wiki map-reduce 分析失败，回退单次调用分析")

    prompt = ANALYSIS_PROMPT.format(
        text=text[:8000],
        direction_label=direction_label,
        max_entities=settings.wiki_max_entities_per_doc,
        max_topics=settings.wiki_max_topics_per_doc,
    )
    try:
        content = await _llm_completion(prompt)
    except _LLMCredentialError:
        logger.warning("LLM API 返回 401 Unauthorized，回退到伪模式分析")
        return _pseudo_analysis(
            text,
            settings.wiki_max_entities_per_doc,
            settings.wiki_max_topics_per_doc,
        )
    return _extract_json(content)


def _build_source_page(document: Document, analysis: dict[str, Any]) -> str:
    """生成素材摘要页 Markdown。"""
    date = now_iso()
    key_points = "\n".join(
        f"{i}. **要点{i}**：{p}" for i, p in enumerate(analysis.get("key_points", []), start=1)
    )
    entities_md = "\n".join(f"- [[{e['name']}]]" for e in analysis.get("entities", []))
    quotes = "\n\n".join(f"> {q}" for q in analysis.get("quotes", []))

    return f"""---
tags: [素材摘要]
created: {date}
updated: {date}
sources: []
source_type: {document.file_type.upper()}
source_path: {document.file_path}
---

# {document.title}

> {analysis.get("source_summary", "")}

## 基本信息

- **来源类型**：{document.file_type.upper()}
- **原文位置**：{document.file_path}
- **消化日期**：{date}

## 核心观点

{key_points}

## 关键概念

{entities_md}

## 原文精彩摘录

{quotes}

## 相关页面
"""


_PLACEHOLDER_MARKERS = ("伪模式", "占位符")
_QUOTE_MIN_CHARS = 8

# 旧版实体/主题页模板的唯一占位文案：出现即视为空壳页（新版页面不再产出）。
_LEGACY_SHELL_MARKERS = (
    "（这个实体的基本介绍）",
    "（从素材中提取的关于这个实体的详细信息）",
    "（从多个素材中综合出来的关于这个主题的核心认知）",
    "（素材中提到但没有答案的问题",
)


def is_placeholder_wiki_content(content: str | None) -> bool:
    """判断页面内容是否为旧版模板生成的空壳（占位）页。

    用于列表标记与更新路径决策：空壳页在下次消化命中同名实体/主题时
    应整体重建为实质内容，而不是在占位文本后继续追加。
    """
    if not content:
        return False
    return any(marker in content for marker in _LEGACY_SHELL_MARKERS)


def _analysis_evidence(analysis: dict[str, Any], name: str) -> str:
    """取指定实体在分析结果中的 evidence；伪模式/占位证据视为无。"""
    for entity in analysis.get("entities") or []:
        if isinstance(entity, dict) and entity.get("name") == name:
            evidence = str(entity.get("evidence") or "").strip()
            if evidence and not any(m in evidence for m in _PLACEHOLDER_MARKERS):
                return evidence
    return ""


def _clean_points(points: Any, limit: int = 5) -> list[str]:
    """取分析结果中的有效要点（非空、非伪模式占位）。"""
    cleaned = [
        str(point).strip()
        for point in points or []
        if str(point).strip() and not any(m in str(point) for m in _PLACEHOLDER_MARKERS)
    ]
    return cleaned[:limit]


def _build_entity_page(name: str, existing_content: str | None, analysis: dict[str, Any]) -> str:
    """生成或更新实体页 Markdown。

    新页面基于分析结果（evidence、来源素材、同文档实体）产出实质内容；
    存量空壳页（旧模板占位文本）在命中时整体重建，使 /wiki/rebuild 可治愈。
    """
    date = now_iso()
    if existing_content and not is_placeholder_wiki_content(existing_content):
        return (
            existing_content + f"\n\n---\n\n*更新于 {date}*\n\n- 新素材补充了该实体的相关信息。\n"
        )

    evidence = _analysis_evidence(analysis, name)
    summary = str(analysis.get("source_summary") or "").strip()
    headline = evidence or (summary if not summary.startswith("（伪模式") else "")
    related = [
        str(item.get("name"))
        for item in analysis.get("entities") or []
        if isinstance(item, dict) and item.get("name") and item.get("name") != name
    ][:4]
    source_title = str(analysis.get("_source_title") or "").strip()

    lines = [
        "---",
        "tags: [实体]",
        f"created: {date}",
        f"updated: {date}",
        f"sources: [{source_title}]" if source_title else "sources: []",
        "---",
        "",
        f"# {name}",
        "",
    ]
    if headline:
        lines += [f"> {headline}", ""]
    if evidence or summary:
        lines += ["## 简介", ""]
        if evidence:
            lines.append(f"{evidence}（来自素材《{source_title}》)" if source_title else evidence)
        elif summary:
            lines.append(f"本素材提到：{summary}")
        lines.append("")
    if related:
        lines += ["## 同素材相关实体", ""]
        lines += [f"- [[{item}]]" for item in related]
        lines.append("")
    if source_title:
        lines += ["## 相关页面", "", f"- [[{source_title}]]", ""]
    return "\n".join(lines)


def _build_topic_page(name: str, existing_content: str | None, analysis: dict[str, Any]) -> str:
    """生成或更新主题页 Markdown。

    新页面基于分析结果（source_summary、key_points、entities、contradictions）
    产出实质内容；存量空壳页在命中时整体重建。
    """
    date = now_iso()
    if existing_content and not is_placeholder_wiki_content(existing_content):
        return existing_content + f"\n\n---\n\n*更新于 {date}*\n\n- 新素材涉及该主题。\n"

    summary = str(analysis.get("source_summary") or "").strip()
    if summary.startswith("（伪模式"):
        summary = ""
    key_points = _clean_points(analysis.get("key_points"))
    entities = [
        item
        for item in analysis.get("entities") or []
        if isinstance(item, dict) and item.get("name")
    ][:6]
    contradictions = _clean_points(analysis.get("contradictions"), limit=3)
    source_title = str(analysis.get("_source_title") or "").strip()

    lines = [
        "---",
        "tags: [主题]",
        f"created: {date}",
        f"updated: {date}",
        f"sources: [{source_title}]" if source_title else "sources: []",
        "---",
        "",
        f"# {name}",
        "",
    ]
    if summary:
        lines += [f"> {summary}", ""]
    if key_points:
        lines += ["## 核心观点", ""]
        lines += [f"{i}. {point}" for i, point in enumerate(key_points, start=1)]
        lines.append("")
    if source_title and summary:
        lines += [
            "## 素材汇总",
            "",
            "| 素材 | 核心贡献 | 详见 |",
            "|------|----------|------|",
            f"| {source_title} | {summary} | [[{source_title}]] |",
            "",
        ]
    if entities:
        lines += ["## 关键概念", ""]
        lines += [f"- [[{item['name']}]]" for item in entities]
        lines.append("")
    if contradictions:
        lines += ["## 未解决的问题", ""]
        lines += [f"- {point}" for point in contradictions]
        lines.append("")
    if source_title:
        lines += ["## 相关页面", "", f"- [[{source_title}]]", ""]
    return "\n".join(lines)


async def _get_or_create_wiki_page(
    db: AsyncSession,
    page_type: str,
    slug: str,
    title: str,
    builder: Any,
    research_direction: str | None = None,
    final_status: str = "completed",
    user_id: UUID | None = None,
) -> WikiPage:
    """获取或创建 wiki 页面（按 owner + page_type + slug 唯一）。"""
    stmt = select(WikiPage).where(
        WikiPage.page_type == page_type, WikiPage.slug == slug
    )
    # 个人知识库：同名实体/主题页在不同用户下是不同页面，不能跨用户复用
    if user_id is None:
        stmt = stmt.where(WikiPage.user_id.is_(None))
    else:
        stmt = stmt.where(WikiPage.user_id == user_id)
    result = await db.execute(stmt)
    page = result.scalar_one_or_none()
    if page is None:
        page = WikiPage(
            page_type=page_type,
            slug=slug,
            title=title,
            content="",
            frontmatter={},
            status="pending",
            research_direction=research_direction,
            user_id=user_id,
        )
        db.add(page)
        await db.flush()

    if research_direction:
        page.research_direction = research_direction
    page.content = builder(page.content or None)
    page.status = final_status
    page.error_message = None
    return page


async def generate_wiki_pages(
    db: AsyncSession,
    document: Document,
    analysis: dict[str, Any],
    page_status: str = "completed",
) -> list[WikiPage]:
    """根据分析结果生成/更新 wiki 页面。

    page_status 为本次分析产出页面的终态（质量门控低分时为 needs_review）；
    索引/日志等机械页面不受影响，恒为 completed。
    """
    pages: list[WikiPage] = []

    # 素材摘要页：同一文献复用已有 source 页。slug 原本带日期前缀，
    # 跨天重建会生成重复素材页，必须先按 document_id 查找复用。
    source_result = await db.execute(
        select(WikiPage).where(
            WikiPage.page_type == "source",
            WikiPage.document_id == document.id,
            WikiPage.user_id == document.user_id,
        )
    )
    source_page = source_result.scalars().first()
    if source_page is not None:
        source_page.content = _build_source_page(document, analysis)
        source_page.status = page_status
        source_page.error_message = None
    else:
        source_slug = slugify(f"{now_iso()}-{document.title}")
        source_page = await _get_or_create_wiki_page(
            db,
            "source",
            source_slug,
            document.title,
            lambda existing: _build_source_page(document, analysis),
            final_status=page_status,
            user_id=document.user_id,
        )
    source_page.document_id = document.id
    source_page.user_id = document.user_id
    source_page.research_direction = document.research_direction
    pages.append(source_page)

    # 实体/主题页需要引用来源素材：注入分析副本供 builder 使用，不改调用方字典
    analysis_with_source = {**analysis, "_source_title": document.title}

    # 实体页
    for entity in analysis.get("entities", [])[: settings.wiki_max_entities_per_doc]:
        name = entity["name"]
        slug = slugify(name)
        page = await _get_or_create_wiki_page(
            db,
            "entity",
            slug,
            name,
            lambda existing, e=entity, n=name: _build_entity_page(n, existing, analysis_with_source),
            final_status=page_status,
            user_id=document.user_id,
        )
        page.user_id = document.user_id
        page.research_direction = document.research_direction
        pages.append(page)

    # 主题页
    for topic in analysis.get("topics", [])[: settings.wiki_max_topics_per_doc]:
        name = topic["name"]
        slug = slugify(name)
        page = await _get_or_create_wiki_page(
            db,
            "topic",
            slug,
            name,
            lambda existing, t=topic, n=name: _build_topic_page(n, existing, analysis_with_source),
            final_status=page_status,
            user_id=document.user_id,
        )
        page.user_id = document.user_id
        page.research_direction = document.research_direction
        pages.append(page)

    await db.commit()
    for page in pages:
        await db.refresh(page)

    # 向量化 wiki 页面
    await _embed_wiki_pages(pages)

    return pages


def build_wiki_embedding_text(title: str, content: str) -> str:
    """构造 Wiki 页面向量化文本：title + 剥离 frontmatter 后的正文前 500 字符。

    生成（_embed_wiki_pages / save_analysis_to_wiki）与存量重建脚本共用，
    保证新旧向量编码的文本完全一致。
    """
    return f"{title}\n{strip_wiki_frontmatter(content)[:500]}".strip()


async def _embed_wiki_pages(pages: list[WikiPage]) -> None:
    """为 wiki 页面生成 embedding 向量。

    使用页面的 title + 正文前 500 字符作为 embedding 文本；frontmatter 与
    元数据型"基本信息"节先剥离，避免 source_path、日期等噪声编码进向量。
    """
    if not pages:
        return

    texts = []
    for page in pages:
        texts.append(build_wiki_embedding_text(page.title, page.content))

    try:
        embeddings = await embed_texts(texts)
        for page, embedding in zip(pages, embeddings, strict=True):
            page.embedding = embedding
    except Exception:
        logger.exception("Wiki 页面向量化失败")
        # 向量化失败不影响主流程


async def update_index_page(
    db: AsyncSession,
    research_direction: str | None = None,
    user_id: UUID | None = None,
) -> WikiPage:
    """根据当前用户的 wiki 页面重新生成索引页（个人知识库）。"""
    direction = research_direction
    from app.constants import DIRECTION_LABELS

    direction_label = DIRECTION_LABELS.get(direction, "我的")

    stmt = select(WikiPage).where(
        WikiPage.page_type.in_(["source", "entity", "topic"]),
    )
    if user_id is None:
        stmt = stmt.where(WikiPage.user_id.is_(None))
    else:
        stmt = stmt.where(WikiPage.user_id == user_id)
    if direction:
        stmt = stmt.where(WikiPage.research_direction == direction)
    result = await db.execute(stmt)
    pages = result.scalars().all()

    sources = [p for p in pages if p.page_type == "source"]
    entities = [p for p in pages if p.page_type == "entity"]
    topics = [p for p in pages if p.page_type == "topic"]

    def link_list(items: list[WikiPage]) -> str:
        return "\n".join(f"- [[{p.title}]]" for p in sorted(items, key=lambda x: x.title))

    content = f"""---
tags: [索引]
created: {now_iso()}
updated: {now_iso()}
research_direction: {direction}
---

# {direction_label} 知识库索引

## 素材摘要

{link_list(sources) or "_暂无素材_"}

## 实体

{link_list(entities) or "_暂无实体_"}

## 主题

{link_list(topics) or "_暂无主题_"}

## 统计

- 素材：{len(sources)} 篇
- 实体：{len(entities)} 个
- 主题：{len(topics)} 个
"""

    return await _get_or_create_wiki_page(
        db,
        "index",
        f"{direction or 'all'}-index",
        f"{direction_label} 知识库索引",
        lambda existing: content,
        research_direction=direction,
        user_id=user_id,
    )


async def update_log_page(
    db: AsyncSession,
    document_title: str,
    created_pages: list[WikiPage],
    research_direction: str | None = None,
    user_id: UUID | None = None,
) -> WikiPage:
    """向当前用户的操作日志页追加条目（个人知识库）。"""
    direction = research_direction
    from app.constants import DIRECTION_LABELS

    direction_label = DIRECTION_LABELS.get(direction, "我的")
    slug = f"{direction or 'all'}-log"
    stmt = select(WikiPage).where(WikiPage.page_type == "log", WikiPage.slug == slug)
    if user_id is None:
        stmt = stmt.where(WikiPage.user_id.is_(None))
    else:
        stmt = stmt.where(WikiPage.user_id == user_id)
    result = await db.execute(stmt)
    page = result.scalar_one_or_none()
    date = now_iso()
    entry = f"""## {date} ingest | {document_title}

新增/更新页面：
{chr(10).join(f"- [[{p.title}]]" for p in created_pages)}

"""
    if page is None:
        content = f"""---
tags: [日志]
created: {date}
updated: {date}
research_direction: {direction}
---

# {direction_label} 操作日志

{entry}"""
        page = WikiPage(
            page_type="log",
            slug=slug,
            title=f"{direction_label} 操作日志",
            content=content,
            frontmatter={},
            status="completed",
            research_direction=direction,
            user_id=user_id,
        )
        db.add(page)
    else:
        page.content = page.content.rstrip() + "\n\n" + entry
        page.status = "completed"

    await db.commit()
    await db.refresh(page)
    return page


async def rebuild_wiki_links(
    db: AsyncSession, user_id: UUID | None = None
) -> None:
    """按用户重建 Wiki 双向链接，避免同名页面跨用户互链。"""
    if user_id is None:
        page_stmt = select(WikiPage)
        delete_stmt = WikiLink.__table__.delete()
    else:
        page_stmt = select(WikiPage).where(WikiPage.user_id == user_id)
        user_page_ids = select(WikiPage.id).where(WikiPage.user_id == user_id)
        delete_stmt = WikiLink.__table__.delete().where(
            or_(
                WikiLink.from_page_id.in_(user_page_ids),
                WikiLink.to_page_id.in_(user_page_ids),
            )
        )
    await db.execute(delete_stmt)
    await db.commit()

    result = await db.execute(page_stmt)
    pages = list(result.scalars().all())
    slug_to_id = {p.slug: p.id for p in pages}
    title_to_id = {p.title: p.id for p in pages}

    links_to_insert: list[dict[str, Any]] = []
    for page in pages:
        for link_text in extract_wiki_links(page.content):
            target_slug = slugify(link_text)
            target_id = slug_to_id.get(target_slug) or title_to_id.get(link_text)
            if target_id and target_id != page.id:
                links_to_insert.append(
                    {
                        "from_page_id": page.id,
                        "to_page_id": target_id,
                        "link_text": link_text,
                    }
                )

    if links_to_insert:
        await db.execute(insert(WikiLink), links_to_insert)
    await db.commit()


async def ingest_document(db: AsyncSession, document: Document, text: str) -> list[WikiPage]:
    """消化单篇文献，生成 wiki 页面。"""
    if not settings.wiki_generation_enabled:
        logger.info("Wiki 生成功能已关闭，跳过 document_id=%s", document.id)
        return []

    if len(text.strip()) < settings.wiki_min_text_length:
        logger.info("文本过短，跳过 wiki 生成：document_id=%s", document.id)
        return []

    try:
        analysis = await analyze_document(text, research_direction=document.research_direction)
        analysis = validate_analysis(analysis, text)
        review_score, review_issues = await score_analysis(analysis, text)
        below_threshold = settings.wiki_review_gate_enabled and (
            review_score < settings.wiki_review_score_threshold
        )
        page_status = "needs_review" if below_threshold else "completed"
        if below_threshold:
            logger.warning(
                "Wiki 分析质量评分低于阈值 document_id=%s score=%.2f issues=%s",
                document.id,
                review_score,
                review_issues,
            )
        pages = await generate_wiki_pages(db, document, analysis, page_status=page_status)
        await update_index_page(
            db,
            research_direction=document.research_direction,
            user_id=document.user_id,
        )
        await update_log_page(
            db,
            document.title,
            pages,
            research_direction=document.research_direction,
            user_id=document.user_id,
        )
        await rebuild_wiki_links(db, user_id=document.user_id)
        return pages
    except Exception as exc:
        logger.exception("Wiki 消化失败：document_id=%s", document.id)
        # 记录失败状态到 source page
        error_page = WikiPage(
            document_id=document.id,
            page_type="source",
            slug=slugify(f"{now_iso()}-{document.title}"),
            title=document.title,
            content=f"# {document.title}\n\n处理失败：{exc}",
            frontmatter={},
            status="failed",
            research_direction=document.research_direction,
            user_id=document.user_id,
            error_message=str(exc),
        )
        db.add(error_page)
        await db.commit()
        await db.refresh(error_page)
        return [error_page]


async def save_analysis_to_wiki(
    db: AsyncSession,
    *,
    title: str,
    content: str,
    research_direction: str | None = None,
    document_id: str | None = None,
    user_id: UUID | None = None,
) -> WikiPage:
    """将精读分析结果持久化为 wiki analysis 类型页面（个人知识库归属）。

    页面按 user_id 隔离，只有本人能在 Wiki 列表和 RAG 中看到。
    每次调用生成唯一 slug（含时间戳），同一论文可多次保存不同版本分析。
    """
    from uuid import UUID as _UUID

    timestamp = now_iso()
    slug = slugify(f"analysis-{title}-{timestamp}")
    # 极低概率 slug 碰撞时追加毫秒
    import time as _time
    slug = f"{slug}-{int(_time.time() * 1000) % 100000}"

    doc_uuid: _UUID | None = None
    if document_id:
        with contextlib.suppress(ValueError):
            doc_uuid = _UUID(document_id)

    page = WikiPage(
        page_type="analysis",
        slug=slug,
        title=title,
        content=content,
        frontmatter={},
        status="completed",
        research_direction=research_direction,
        document_id=doc_uuid,
        user_id=user_id,
    )
    db.add(page)
    await db.flush()

    # 生成 embedding（失败不阻断保存）
    try:
        from app.services.embedding_service import embed_texts
        embeddings = await embed_texts([build_wiki_embedding_text(title, content)])
        if embeddings:
            page.embedding = embeddings[0]
    except Exception:
        logger.exception("Wiki analysis 向量化失败，跳过")

    await db.commit()
    await db.refresh(page)
    return page


async def update_analysis_page(
    db: AsyncSession,
    slug: str,
    content: str,
    user_id: UUID | None = None,
) -> WikiPage | None:
    """更新 analysis 类型页面的内容，重新生成 embedding（按 owner 限定）。"""
    stmt = select(WikiPage).where(
        WikiPage.slug == slug, WikiPage.page_type == "analysis"
    )
    if user_id is None:
        stmt = stmt.where(WikiPage.user_id.is_(None))
    else:
        stmt = stmt.where(WikiPage.user_id == user_id)
    result = await db.execute(stmt)
    page = result.scalar_one_or_none()
    if page is None:
        return None

    page.content = content
    await db.flush()

    try:
        from app.services.embedding_service import embed_texts
        embeddings = await embed_texts([f"{page.title}\n{content[:500]}"])
        if embeddings:
            page.embedding = embeddings[0]
    except Exception:
        logger.exception("Wiki analysis 更新向量化失败，跳过")

    await db.commit()
    await db.refresh(page)
    return page
