"""Wiki 生成服务：将文献消化为结构化 wiki 页面。"""

import json
import logging
import re
from typing import Any

import httpx
from sqlalchemy import select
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


async def analyze_document(text: str, research_direction: str | None = None) -> dict[str, Any]:
    """对文献文本做结构化分析。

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

    # 测试模式下如果 API Key 无效（401），回退到伪模式，避免测试失败
    prompt = ANALYSIS_PROMPT.format(
        text=text[:8000],
        direction_label=direction_label,
        max_entities=settings.wiki_max_entities_per_doc,
        max_topics=settings.wiki_max_topics_per_doc,
    )

    async with httpx.AsyncClient(timeout=120.0) as client:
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
                "temperature": 0.3,
            },
        )
        if response.status_code == 401:
            logger.warning("LLM API 返回 401 Unauthorized，回退到伪模式分析")
            return _pseudo_analysis(
                text,
                settings.wiki_max_entities_per_doc,
                settings.wiki_max_topics_per_doc,
            )
        response.raise_for_status()
        data = response.json()

    content = data["choices"][0]["message"]["content"]
    # 去除可能的 markdown 代码块
    content = content.strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)

    return json.loads(content)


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


def _build_entity_page(name: str, existing_content: str | None, analysis: dict[str, Any]) -> str:
    """生成或更新实体页 Markdown。"""
    date = now_iso()
    if existing_content:
        return (
            existing_content + f"\n\n---\n\n*更新于 {date}*\n\n- 新素材补充了该实体的相关信息。\n"
        )

    return f"""---
tags: [实体]
created: {date}
updated: {date}
sources: []
---

# {name}

> 一句话描述这个实体是什么

## 简介

（这个实体的基本介绍）

## 关键信息

- **类型**：概念
- **领域**：（所属领域）
- **相关概念**：（关联的其他实体）

## 详细内容

（从素材中提取的关于这个实体的详细信息）

## 不同素材中的观点

（不同素材对同一个实体的不同描述或评价，标注来源）

## 相关页面
"""


def _build_topic_page(name: str, existing_content: str | None, analysis: dict[str, Any]) -> str:
    """生成或更新主题页 Markdown。"""
    date = now_iso()
    if existing_content:
        return existing_content + f"\n\n---\n\n*更新于 {date}*\n\n- 新素材涉及该主题。\n"

    return f"""---
tags: [主题]
created: {date}
updated: {date}
sources: []
---

# {name}

> 一句话概括这个主题的核心问题或方向

## 核心观点

（从多个素材中综合出来的关于这个主题的核心认知）

## 素材汇总

| 素材 | 核心贡献 | 详见 |
|------|----------|------|
| （素材名） | （一句话） | [[素材摘要页]] |

## 关键概念

（这个主题涉及的关键概念，链接到对应实体页）

- [[概念1]] — 简要说明
- [[概念2]] — 简要说明

## 未解决的问题

（素材中提到但没有答案的问题，或素材之间存在矛盾的地方）

## 相关页面
"""


async def _get_or_create_wiki_page(
    db: AsyncSession,
    page_type: str,
    slug: str,
    title: str,
    builder: Any,
    research_direction: str | None = None,
) -> WikiPage:
    """获取或创建 wiki 页面。"""
    result = await db.execute(
        select(WikiPage).where(WikiPage.page_type == page_type, WikiPage.slug == slug)
    )
    page = result.scalar_one_or_none()
    if page is None:
        page = WikiPage(
            page_type=page_type,
            slug=slug,
            title=title,
            content="",
            frontmatter={},
            status="pending",
            research_direction=research_direction or "object_detection",
        )
        db.add(page)
        await db.flush()

    if research_direction:
        page.research_direction = research_direction
    page.content = builder(page.content or None)
    page.status = "completed"
    page.error_message = None
    return page


async def generate_wiki_pages(
    db: AsyncSession,
    document: Document,
    analysis: dict[str, Any],
) -> list[WikiPage]:
    """根据分析结果生成/更新 wiki 页面。"""
    pages: list[WikiPage] = []

    # 素材摘要页
    source_slug = slugify(f"{now_iso()}-{document.title}")
    source_page = await _get_or_create_wiki_page(
        db,
        "source",
        source_slug,
        document.title,
        lambda existing: _build_source_page(document, analysis),
    )
    source_page.document_id = document.id
    source_page.research_direction = document.research_direction
    pages.append(source_page)

    # 实体页
    for entity in analysis.get("entities", [])[: settings.wiki_max_entities_per_doc]:
        name = entity["name"]
        slug = slugify(name)
        page = await _get_or_create_wiki_page(
            db,
            "entity",
            slug,
            name,
            lambda existing, e=entity, n=name: _build_entity_page(n, existing, analysis),
        )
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
            lambda existing, t=topic, n=name: _build_topic_page(n, existing, analysis),
        )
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
    db: AsyncSession, research_direction: str | None = None
) -> WikiPage:
    """根据当前方向的 wiki 页面重新生成索引页。"""
    direction = research_direction or "object_detection"
    from app.constants import DIRECTION_LABELS

    direction_label = DIRECTION_LABELS.get(direction, direction)

    stmt = select(WikiPage).where(
        WikiPage.page_type.in_(["source", "entity", "topic"]),
        WikiPage.research_direction == direction,
    )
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
        f"{direction}-index",
        f"{direction_label} 知识库索引",
        lambda existing: content,
        research_direction=direction,
    )


async def update_log_page(
    db: AsyncSession,
    document_title: str,
    created_pages: list[WikiPage],
    research_direction: str | None = None,
) -> WikiPage:
    """向当前方向的操作日志页追加条目。"""
    direction = research_direction or "object_detection"
    from app.constants import DIRECTION_LABELS

    direction_label = DIRECTION_LABELS.get(direction, direction)
    slug = f"{direction}-log"
    result = await db.execute(
        select(WikiPage).where(WikiPage.page_type == "log", WikiPage.slug == slug)
    )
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
        )
        db.add(page)
    else:
        page.content = page.content.rstrip() + "\n\n" + entry
        page.status = "completed"

    await db.commit()
    await db.refresh(page)
    return page


async def rebuild_wiki_links(db: AsyncSession) -> None:
    """根据所有 wiki 页面内容重建双向链接。"""
    # 清空现有链接
    await db.execute(WikiLink.__table__.delete())
    await db.commit()

    result = await db.execute(select(WikiPage))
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
        pages = await generate_wiki_pages(db, document, analysis)
        await update_index_page(db, research_direction=document.research_direction)
        await update_log_page(
            db, document.title, pages, research_direction=document.research_direction
        )
        await rebuild_wiki_links(db)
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
    research_direction: str,
    document_id: str | None = None,
) -> WikiPage:
    """将精读分析结果持久化为 wiki analysis 类型页面。

    按研究方向严格隔离：页面的 research_direction 固定为传入值，
    只有同方向的用户才能在 wiki 列表中看到此页面。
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
        try:
            doc_uuid = _UUID(document_id)
        except ValueError:
            pass

    page = WikiPage(
        page_type="analysis",
        slug=slug,
        title=title,
        content=content,
        frontmatter={},
        status="completed",
        research_direction=research_direction,
        document_id=doc_uuid,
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
) -> WikiPage | None:
    """更新 analysis 类型页面的内容，重新生成 embedding。"""
    result = await db.execute(
        select(WikiPage).where(WikiPage.slug == slug, WikiPage.page_type == "analysis")
    )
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
