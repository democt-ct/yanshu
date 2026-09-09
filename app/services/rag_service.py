"""RAG 服务：检索相关分块并调用 LLM 生成回答。"""

import asyncio
import json
import logging
import math
import re
from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from app.services import document_service, search_service
from app.services.embedding_service import embed_text, embed_texts
from app.services.http_client import get_async_client
from app.services.rerank_service import rerank_chunks
from app.services.stop_signal_service import StopSignal
from app.services.wiki_markdown import strip_wiki_frontmatter

logger = logging.getLogger(__name__)
settings = get_settings()


def _positive_int_setting(name: str, default: int) -> int:
    """读取正整数配置；测试替换 settings 时安全回退。"""
    value = getattr(settings, name, default)
    return value if isinstance(value, int) and value > 0 else default


def _similarity_setting(name: str, default: float) -> float:
    """读取 0 到 1 之间的相似度配置；非法值安全回退。"""
    value = getattr(settings, name, default)
    return float(value) if isinstance(value, int | float) and 0 < value <= 1 else default


def _positive_float_setting(name: str, default: float) -> float:
    """读取正浮点配置；测试替换 settings 时安全回退。"""
    value = getattr(settings, name, default)
    return float(value) if isinstance(value, int | float) and value > 0 else default


# ---------------------------------------------------------------------------
# LLM 并发控制信号量
#
# 精读上下文是普通问答的 ~10 倍（全文 30k 字符），单独用更小的并发上限，
# 避免多人同时精读时打满 DeepSeek 配额、拖垮服务器。信号量满时后续请求
# 在 async with 处排队等待空位，而非直接报错——这就是"队列"的轻量实现。
#
# 惰性初始化：模块导入时可能没有运行中的事件循环，首次使用时按当前循环创建，
# 确保信号量绑定到 uvicorn 实际运行的事件循环。
# ---------------------------------------------------------------------------
_deep_reading_semaphore: asyncio.Semaphore | None = None
_qa_semaphore: asyncio.Semaphore | None = None


def _get_llm_semaphore(mode: str) -> asyncio.Semaphore:
    """按回答模式返回对应的并发信号量（精读单独限流）。"""
    global _deep_reading_semaphore, _qa_semaphore
    if mode == "deep_reading":
        if _deep_reading_semaphore is None:
            limit = _positive_int_setting("llm_deep_reading_concurrency", 4)
            _deep_reading_semaphore = asyncio.Semaphore(limit)
        return _deep_reading_semaphore
    if _qa_semaphore is None:
        limit = _positive_int_setting("llm_qa_concurrency", 8)
        _qa_semaphore = asyncio.Semaphore(limit)
    return _qa_semaphore


_DIRECTION_EXPERTISE: dict[str, str] = {
    "object_detection": "计算机视觉与目标检测",
    "medical_segmentation": "深度学习医学图像分析与分割",
    "traditional_clustering": "机器学习与聚类算法",
    "deep_clustering": "深度学习与深度聚类",
    "embodied_intelligence": "具身智能与机器人学习",
}


def _get_domain_line(research_direction: str | None) -> str:
    """根据研究方向生成助手专业领域介绍行。"""
    expertise = _DIRECTION_EXPERTISE.get(research_direction or "", "计算机视觉与机器学习")
    return f"你是实验室管理系统的智能学术助手，专注于{expertise}领域。"


SYSTEM_PROMPT = """{domain_line}

回答策略（必须严格遵守）：
1. 综合利用下面提供的本地文献、联网搜索结果以及你自身的专业知识来回答。
2. 【实验室知识库】是本研究方向沉淀的可靠二手知识（Wiki），回答时优先参考；与文献原文冲突时说明差异。
3. 本地文献或联网结果不足时，直接基于你的专业知识补充回答，不要以"未能检索到相关信息"或"无法回答"拒绝用户。
4. 对于网络文献，优先参考顶刊顶会（CCF-A/B、中科院一区如 CVPR/ICCV/NeurIPS/ICML/IEEE TPAMI 等）的结论。
5. 回答要有深度：结论 → 原理/机制 → 具体方法/数据 → 你的判断或建议。

长度要求：
- 回答长度与问题复杂度匹配：简单概念问题讲清即可（300 字以内），不要展开凑长；
  复杂技术问题要充分展开（可到 2000 字左右），把原理、机制、方法对比、适用条件讲透。
- 以把问题讲清楚、讲完整为目标：不要为凑字数重复填充，也不要为省字数牺牲完整性。

格式要求（必须严格遵守）：
1. 整体结构：先给出核心结论，再分点展开，最后总结或给出建议。
2. 标题：仅使用 2-3 个 ## 二级标题，不要滥用；每个标题独占一行，标题后空一行再接正文。小标题使用 **加粗文本** 而非 ###。
3. 列表：分点说明用 "- " 无序列表，流程/排名用 "1. " 有序列表；列表项各占一行。
4. 段落：段落间用空行分隔；段落与列表之间也用空行分隔。
5. 引用：正文中**不要出现 [1]、[2] 等引用标记**，系统会在回答下方单独列出引用来源。
6. 禁止：不输出思考过程，不使用 <response>/<think> 标签，不使用四级及以下标题，不在正文输出"【引用来源】"。

{context_section}

用户问题：{query}"""

GENERAL_PROMPT = """你是实验室管理系统的智能学术助手，性格友好、简洁。请直接回答用户的问题，不要检索文献，不要编造引用。

格式要求：
- 回答简洁自然，像日常对话一样。
- 可以适当使用 Markdown 列表或加粗，但不要使用 [1] 等引用标记。
- 不要输出思考过程。

用户问题：{query}"""

NO_CONTEXT_PROMPT = """{domain_line}本次未能检索到直接相关的本地文献或联网结果。请基于你的专业知识直接回答，不要用“未找到相关资料”之类的话拒绝用户。

回答策略：
- 综合你掌握的专业知识给出完整、有深度的回答，不要以"未找到相关资料"拒绝。
- 不要编造引用或虚构文献来源；如需举例可说"例如……"而非虚构作者和标题。
- 如确需说明检索情况，在回答末尾用一句简短提示即可（例如「本次未检索到直接相关的文献，以上基于领域知识整理」），不要在回答开头声明检索失败。
- 如果问题确实超出你的知识范围，说明局限并给出可能的解决思路。

长度要求：回答长度与问题复杂度匹配——简单问题简洁作答，复杂技术问题充分展开
（可到 2000 字左右），不要为凑字数重复填充。

格式要求：
- 直接给出答案，不输出思考过程。
- 可适当使用 ## 二级标题、"- " 列表或 **加粗文本**。
- 不要使用 [1] 等引用标记。

用户问题：{query}"""

DEEP_READING_PROMPT = """你是资深科研导师，正在带学生精读一篇学术论文。下方提供的是该论文的**完整全文**（非检索片段），请基于原文做一次有深度、可落地的结构化精读，覆盖论文标准的五章结构，重点深挖第三章（方法与创新）。

核心要求（务必做到）：
- **深挖而非罗列**：不要复述摘要或章节标题，要讲清楚"作者到底怎么想、怎么做、为什么有效"。
- **紧扣原文证据**：涉及方法名称、公式思想、数据集、指标数字时，必须来自下方原文；原文没写的绝不编造，可注明"原文未明确说明"。
- **创新点全部呈现**：第三章的创新点数量以原文为准，一条不少，每条三层深挖。
- **有观点**：在忠于原文的基础上，给出你作为导师的判断（创新程度、说服力、适用边界）。

各章篇幅权重：第一章（从简）→ 第二章（中等）→ **第三章（最重，主体篇幅）** → 第四章（有数字）→ 第五章（从简但有观点）。

请严格按以下五章结构输出（使用 Markdown）：

---

## 第一章　引言

用 2~3 句说清楚：这篇论文针对什么任务或问题，作者提出该工作的动机与背景，以及本文工作的核心贡献方向。

## 第二章　相关工作

梳理与本文直接相关的已有方法脉络（按技术路线分 2~3 组，每组 1~2 句），重点说明现有方法在什么问题上存在不足，本文是在哪个缺口切入的。

## 第三章　方法与创新（核心，充分展开）

**【总体架构】** 用 3~5 句描述论文的整体方法框架/流程/核心机制，让人对方法有全局认识。

**【创新点逐条深挖】**（以下按原文的创新点数量全部列出，一条不省）

对每一个创新点，严格按三层分析：

> **创新点 N：〈创新点名称〉**
> - **是什么**：该模块/机制/策略的名称与在整体方法中的定位。
> - **怎么做**：技术实现的关键设计——结构/输入输出/关键步骤或公式核心思想，讲到"能让同行复述出来"的程度。
> - **为什么有效**：它针对的是已有方法的哪个具体缺陷，解决了什么问题，带来什么提升，尽量结合原文动机描述或对应实验数据。

**【端到端流程】**（如原文有完整的网络或算法流程）串讲从输入到输出的关键节点。

## 第四章　实验

- **数据集与对比基线**：在哪些数据集上验证，与哪些代表性方法对比。
- **核心指标**：列出最有说服力的 2~4 个指标及提升幅度（有具体数字必须给出，如"COCO mAP 提升 2.3%"）。
- **消融实验**：哪个创新点贡献最大，有无反直觉的实验结论值得关注。
- **可视化/定性分析**（如原文有）：一句话说明其说明的问题。

## 第五章　结论与展望

- 作者的核心结论（1~2 句，聚焦贡献）。
- 方法的局限或适用边界（结合原文；若原文未提，基于专业判断并注明）。
- **导师视角**：这篇论文的创新程度评价，最值得借鉴的设计思想，以及可延伸的研究方向。

---

篇幅要求：分析正文控制在 **1500~2500 字**，第三章占主体篇幅，其余章节从简但不缺要素；逻辑清晰，不为凑字数重复填充。

{context_section}

用户问题：{query}"""

SURVEY_PROMPT = """你是实验室管理系统的智能学术助手，正在为用户生成一篇结构化的文献综述。

请综合下方提供的本地文献和联网论文，生成一篇完整的综述文章，覆盖以下结构：

## 研究背景

简述该研究方向的重要性和应用价值（2~3句）。

## 研究现状与主流方法

将现有方法按技术路线或思路归类（2~4类），每类用1~2句说明代表性工作和核心思路。

## 各方向对比分析

用表格或列表对比各类方法的优劣、适用场景、典型指标表现。

## 发展趋势

基于近年论文分析该方向的主要技术趋势（轻量化、多模态融合、自监督等）。

## 研究空白与未来方向

指出当前尚未解决的问题和值得探索的方向。

---

**注意**：
- 严格基于下方文献内容，不要捏造未出现的论文或数据。
- 如下方文献不足以覆盖某节，可基于专业知识补充，但请标注"（基于专业知识补充）"。
- 综述文字控制在 800~1200 字。

{context_section}

用户问题：{query}"""

WRITING_PROMPT = """你是实验室管理系统的智能学术写作助手，帮助用户撰写或润色学术论文内容。

请根据用户需求，结合下方提供的参考文献上下文，生成相应的学术文字。

写作要求：
1. 语言风格：正式学术语气，逻辑严密，表述简洁。
2. 内容依据：优先基于下方文献内容，不虚构数据或方法名；没有相关文献时基于专业知识撰写。
3. 格式：直接输出所需内容，不要加"以下是……"等引导句。
4. 引用：不在正文中插入 [1] 等引用标记，系统会单独列出引用来源。
5. 长度：按用户需求控制，默认 200~400 字；用户若要求"详细"则可到 600~800 字。

常见写作场景：
- **摘要**：背景→问题→方法→结果→意义，控制在 250 字以内。
- **相关工作**：按技术路线分组介绍已有方法，每组 2~3 篇代表性工作，最后指出与本工作的关系。
- **引言**：研究背景→现有方法局限→本文贡献→文章结构。
- **实验分析**：数据集→对比实验→消融实验→结果分析。
- **润色/修改**：保留原意，提升语言流畅度和学术规范性。

{context_section}

用户需求：{query}"""

QUERY_REWRITE_PROMPT = """你是学术检索优化助手。请针对用户的原始问题，生成 {count} 个更适合学术文献检索的查询变体。

原始问题：{query}

要求：
- 每个变体单独一行，不要编号。
- 保留核心专业术语（中英文均可）。
- 如果原始问题已经非常适合检索，可原样返回作为第一个变体。
- 不要解释，只输出变体。

变体："""


# 问题类型 → 回答结构指引（回答 profile 基座）：检索已按类型分化，
# 生成侧按同一类型注入简短结构要求；未识别类型不注入，行为与旧版一致。
ANSWER_PROFILE_GUIDANCE: dict[str, str] = {
    "experiment_detail": (
        "回答必须优先给出具体数值、对应数据集与对比基线，"
        "并注明数值来自哪篇文献；原文未提供的数字不要编造。"
    ),
    "comparison": (
        "回答用表格或分组列表对比各方法的机制、数据集与指标，"
        "每一项结论标注来源文献；比较维度对齐后再下结论。"
    ),
    "concept": "先用一两句话给出核心定义，再按需展开原理；避免过度展开。",
    "document_qa": "紧扣被分析文献的原文证据展开，区分「原文内容」与「你的判断」。",
    "survey": "按技术路线归类梳理，给出代表工作、对比与尚未解决的问题。",
}

async def rewrite_query_for_rag(
    query: str, count: int = 3, stop_signal: StopSignal | None = None
) -> list[str]:
    """为 RAG 生成检索优化的查询变体。失败时回退到原始查询。"""
    if stop_signal and stop_signal.is_set():
        return [query]

    if not settings.llm_api_key:
        return [query]

    prompt = QUERY_REWRITE_PROMPT.format(query=query, count=count)
    try:
        client = get_async_client()
        response = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={
                "model": settings.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "stream": False,
                "temperature": settings.rag_rewrite_temperature,
                "max_tokens": 200,
            },
        )
        response.raise_for_status()
        data = response.json()
        content = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        variants = [line.strip("-* ").strip() for line in content.splitlines() if line.strip()]
        variants = [v for v in variants if v]
        if variants:
            return variants[:count]
    except Exception as exc:
        logger.warning("RAG 查询改写失败: %s", exc)

    return [query]


def _format_local_context(items: list[Any], start: int = 1) -> tuple[str, int]:
    """将检索到的分块/wiki 页面格式化为本地上下文，按文献/来源合并编号。

    同一篇文献的多个 chunk 共享同一个引用编号，避免 [1][2][3] 全部指向同一文献。

    Returns:
        (格式化后的上下文字符串, 下一个可用的引用编号)
    """
    from collections import OrderedDict

    # 按来源分组：DocumentChunk 按 document_id 分组，WikiPage 单独成组
    sources: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def _source_key(item: Any) -> str:
        if isinstance(item, DocumentChunk):
            return f"doc:{item.document_id}"
        if isinstance(item, WikiPage):
            return f"wiki:{item.id}"
        return f"other:{id(item)}"

    for item in items:
        key = _source_key(item)
        if key not in sources:
            sources[key] = {
                "items": [],
                "type": "chunk" if isinstance(item, DocumentChunk) else "wiki",
            }
        sources[key]["items"].append(item)

    parts = []
    i = start
    for source in sources.values():
        first_item = source["items"][0]
        if source["type"] == "chunk":
            meta = first_item.chunk_metadata or {}
            doc_title = meta.get("doc_title", "未知文献")
            page = meta.get("page", "")
            page_info = f" (第{page}页)" if page else ""
            # 合并同一文献的多个 chunk 内容
            contents = []
            for chunk in source["items"]:
                chunk_meta = chunk.chunk_metadata or {}
                chunk_page = chunk_meta.get("page", "")
                chunk_page_info = f" [第{chunk_page}页]" if chunk_page else ""
                chunk_max_chars = _positive_int_setting("rag_context_chunk_max_chars", 1600)
                content = chunk.content[:chunk_max_chars]
                if len(chunk.content) > chunk_max_chars:
                    content += "\n[片段已截断]"
                contents.append(f"{content}{chunk_page_info}")
            combined = "\n\n".join(contents)
            parts.append(f"[{i}] [{doc_title}{page_info}]\n{combined}")
        else:
            wiki = first_item
            combined = "\n\n".join(
                strip_wiki_frontmatter(p.content)[:1500] for p in source["items"]
            )
            parts.append(f"[{i}] [Wiki] {wiki.title}\n{combined}")
        i += 1

    return "\n\n".join(parts) if parts else "", i


def _limit_context_text(text: str, max_chars: int) -> str:
    """将上下文裁剪到字符预算内，避免弱相关资料挤占模型窗口。"""
    if len(text) <= max_chars:
        return text
    marker = "\n\n[上下文已截断]"
    return text[: max(0, max_chars - len(marker))].rstrip() + marker


def _rank_fused_context(
    results: list[tuple[list[Any], list[Any], list[dict[str, Any]]]],
    keyword_results: list[list[Any]] | None = None,
    *,
    local_limit: int,
    web_limit: int,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """用倒数排名融合合并多查询结果，并限制最终上下文数量。

    查询改写会带来多个候选排序。直接拼接会放大低相关资料；RRF 会优先保留
    在原始查询和改写查询中都排名靠前的条目，且不依赖数据库返回额外评分字段。
    keyword_results 为每路查询的关键词检索分块列表（v2：仅作 boost）。
    关键词只对"已入选向量候选"的分块加分——双通道同时命中排得更前；
    关键词独有（向量未召回）的条目不注入最终上下文，避免低精度关键词
    挤占向量命中的名额（v1 实测负贡献，见 docs/LEARNING.md）。
    """
    rrf_k = 60
    local_scores: dict[str, float] = {}
    local_items: dict[str, Any] = {}
    web_scores: dict[str, float] = {}
    web_items: dict[str, dict[str, Any]] = {}

    for entry in results:
        chunks, wiki_pages = entry[0], entry[1]
        papers = entry[-1]
        for rank, item in enumerate([*chunks, *wiki_pages], start=1):
            key = f"{type(item).__name__}:{item.id}"
            local_items.setdefault(key, item)
            local_scores[key] = local_scores.get(key, 0.0) + 1 / (rrf_k + rank)

        for rank, paper in enumerate(papers, start=1):
            key = str(paper.get("paper_id") or paper.get("url") or paper.get("title", ""))
            if not key:
                continue
            web_items.setdefault(key, paper)
            web_scores[key] = web_scores.get(key, 0.0) + 1 / (rrf_k + rank)

    if keyword_results:
        for keyword_chunks in keyword_results:
            for rank, item in enumerate(keyword_chunks, start=1):
                key = f"{type(item).__name__}:{item.id}"
                if key in local_scores:
                    local_scores[key] += 1 / (rrf_k + rank)

    ranked_local = sorted(local_items, key=lambda key: (-local_scores[key], key))
    ranked_web = sorted(web_items, key=lambda key: (-web_scores[key], key))
    selected_local = ranked_local[:local_limit]
    # Wiki 保底：有合格 Wiki 结果时至少占 2 个本地名额，避免被文献分块挤掉
    wiki_ranked = [key for key in ranked_local if isinstance(local_items[key], WikiPage)]
    for key in wiki_ranked[:2]:
        if key not in selected_local:
            # 替换入选结果中排名最后的非 Wiki 条目，本地总名额不变
            for i in range(len(selected_local) - 1, -1, -1):
                if not isinstance(local_items[selected_local[i]], WikiPage):
                    selected_local[i] = key
                    break
    return (
        [local_items[key] for key in selected_local],
        [web_items[key] for key in ranked_web[:web_limit]],
    )


def _paper_url(paper: dict[str, Any]) -> str:
    """为论文构造可点击 URL；优先跳转 DOI 对应的出版商落地页。

    仅返回 http/https 或相对路径形式的安全 URL，避免 XSS。
    """
    url = search_service.canonical_publication_url(paper)
    if url:
        return _safe_url(url)
    if paper.get("url"):
        return _safe_url(str(paper["url"]))
    source = paper.get("source", "")
    pid = paper.get("paper_id", "")
    if source == "arxiv" and pid:
        return f"https://arxiv.org/abs/{pid}"
    if source == "semantic_scholar" and pid:
        return f"https://www.semanticscholar.org/paper/{pid}"
    if source == "openalex" and pid:
        return f"https://openalex.org/works/{pid}"
    return ""


def _safe_url(url: str) -> str:
    """校验 URL 是否安全可点击。

    只允许 http/https 协议，或本应用内部相对路径。其它协议（如 javascript:）
    返回空字符串，防止前端点击执行恶意脚本。
    """
    if not url:
        return ""
    url = url.strip()
    # 允许本站相对路径（本地文献、wiki）
    if url.startswith("/") and not url.startswith("//"):
        return url
    lower = url.lower()
    if lower.startswith("http://") or lower.startswith("https://"):
        return url
    return ""


def _format_web_context(papers: list[dict[str, Any]], start: int = 1) -> tuple[str, int]:
    """将联网论文搜索结果格式化为上下文。

    Returns:
        (格式化后的上下文字符串, 下一个可用的引用编号)
    """
    if not papers:
        return "", start
    parts = []
    i = start
    for paper in papers:
        title = paper.get("title", "")
        abstract = paper.get("abstract", "")[:500]
        authors = paper.get("authors", "")
        url = _paper_url(paper)
        parts.append(f"[{i}] {title}\n作者：{authors}\n摘要：{abstract}\n链接：{url}")
        i += 1
    return "\n\n".join(parts), i


def _format_general_web_context(
    web_results: list[dict[str, Any]],
    start: int = 1,
) -> tuple[str, int]:
    """将普通网页搜索结果格式化为上下文，不伪装成论文。"""
    if not web_results:
        return "", start
    parts = []
    i = start
    for result in web_results:
        title = result.get("title", "")
        snippet = result.get("snippet", "") or result.get("summary", "")
        source = result.get("source", "") or result.get("site_name", "")
        published_at = result.get("published_at", "") or result.get("published_date", "")
        url = result.get("url", "") or result.get("link", "")
        meta = "；".join(part for part in [source, str(published_at)] if part)
        meta_text = f"\n来源：{meta}" if meta else ""
        parts.append(f"[{i}] {title}{meta_text}\n摘要：{snippet[:600]}\n链接：{url}")
        i += 1
    return "\n\n".join(parts), i


def _extract_search_keywords(query: str) -> list[str]:
    """从查询中提取关键词，支持中英文。

    - 中文：提取长度 >= 2 的连续中文字符
    - 英文：按非字母数字字符分词，保留长度 >= 3 的词
    - 去除常见无意义停用词
    """
    # 简单停用词，避免关键词匹配过于宽泛
    stop_words = {
        "the",
        "and",
        "for",
        "are",
        "but",
        "not",
        "you",
        "all",
        "can",
        "had",
        "her",
        "was",
        "one",
        "our",
        "out",
        "day",
        "get",
        "has",
        "him",
        "his",
        "how",
        "its",
        "may",
        "new",
        "now",
        "old",
        "see",
        "two",
        "who",
        "use",
        "way",
        "many",
        "any",
        "say",
        "man",
        "try",
        "ask",
        "end",
        "why",
        "let",
        "put",
        "own",
        "tell",
        "very",
        "when",
        "much",
        "would",
        "there",
        "their",
        "what",
        "your",
        "about",
        "could",
        "other",
        "after",
        "first",
        "never",
        "these",
        "think",
        "where",
        "being",
        "every",
        "great",
        "might",
        "shall",
        "still",
        "those",
        "while",
        "this",
        "that",
        "with",
        "from",
        "they",
        "have",
        "were",
        "said",
        "each",
        "which",
        "will",
        "them",
        "than",
        "been",
        "time",
        "more",
        "some",
        "into",
        "just",
        "like",
        "over",
        "also",
        "back",
        "only",
        "know",
        "take",
        "year",
        "good",
        "come",
        "make",
        "well",
        "work",
        "life",
        "even",
        "here",
        "look",
        "down",
        "most",
        "long",
        "last",
        "find",
        "give",
        "does",
        "made",
        "part",
        "such",
        "keep",
        "call",
        "came",
        "need",
        "feel",
        "seem",
        "turn",
        "hand",
        "high",
        "sure",
        "upon",
        "head",
        "help",
        "home",
        "side",
        "move",
        "both",
        "once",
        "same",
        "must",
        "name",
        "left",
        "done",
        "open",
        "case",
        "show",
        "live",
        "play",
        "went",
        "told",
        "seen",
        "hear",
        "talk",
        "soon",
        "read",
        "stop",
        "face",
        "fact",
        "land",
        "line",
        "kind",
        "next",
        "word",
        # 中文停用词
        "的",
        "了",
        "在",
        "是",
        "我",
        "有",
        "和",
        "就",
        "不",
        "人",
        "都",
        "一",
        "一个",
        "上",
        "也",
        "很",
        "到",
        "说",
        "要",
        "去",
        "你",
        "会",
        "着",
        "没有",
        "看",
        "好",
        "自己",
        "这",
        "那",
        "我们",
        "你们",
        "他们",
        "它们",
        "之",
        "与",
        "及",
        "等",
        "或",
        "但",
        "而",
        "因为",
        "所以",
        "如果",
        "虽然",
    }

    query_lower = query.lower()

    # 中文词：长度 >= 2 的连续中文字符
    chinese_tokens = re.findall(r"[一-鿿]{2,}", query_lower)
    # 英文/数字词：长度 >= 3
    english_tokens = re.findall(r"[a-z0-9]{3,}", query_lower)

    keywords: list[str] = []
    seen: set[str] = set()
    for token in chinese_tokens + english_tokens:
        if token in stop_words or token in seen:
            continue
        seen.add(token)
        keywords.append(token)

    return keywords


# 中文关键词边缘停用字：提取到的连续中文串常带"的/中/是"等前后缀，
# 去掉后子串匹配更稳（"的消融实验中" → "消融实验"）
_CHINESE_EDGE_STOPS = frozenset("的了吗在中是和与及等或但而上下里")


def _clean_keyword(keyword: str) -> str:
    """去掉中文关键词首尾的常见停用字，短于 2 字返回空串。"""
    keyword = keyword.strip()
    while keyword and keyword[0] in _CHINESE_EDGE_STOPS:
        keyword = keyword[1:]
    while keyword and keyword[-1] in _CHINESE_EDGE_STOPS:
        keyword = keyword[:-1]
    return keyword if len(keyword) >= 2 else ""


def _chunk_body(content: str) -> str:
    """去掉分块开头的 [标题] 前缀（每块重复，会稀释正文关键词权重）。"""
    if content.startswith("["):
        end = content.find("]")
        if end != -1:
            return content[end + 1 :]
    return content


def _chunk_kind_clause(
    kind_filter: list[str] | None = None,
    exclude_ref: bool = True,
):
    """构造 chunk 类型过滤条件（读 chunk_metadata.kind）。

    - kind_filter 给定：只保留这些 kind（显式请求时可含 ref）。
    - 否则默认排除 kind='ref' 的参考文献分块；老数据无 kind 字段视为非 ref，保留。
    """
    from app.models.document_chunk import DocumentChunk

    kind_col = DocumentChunk.chunk_metadata["kind"].astext
    if kind_filter:
        return kind_col.in_(kind_filter)
    if exclude_ref:
        return or_(kind_col.is_(None), kind_col != "ref")
    return None


async def retrieve_chunks(
    db: AsyncSession,
    query: str,
    user_id: UUID,
    top_k: int | None = None,
    research_direction: str | None = None,
    document_ids: list[UUID] | None = None,
    similarity_threshold: float = 0.3,
    query_vector: list[float] | None = None,
    max_chunks_per_doc: int = 5,
    kind_filter: list[str] | None = None,
    exclude_ref: bool = True,
) -> list[DocumentChunk]:
    """检索与查询最相关的文献分块。

    Args:
        db: 数据库会话
        query: 查询文本
        user_id: 当前用户 ID（权限过滤）
        top_k: 返回最大数量
        research_direction: 研究方向过滤，None 表示不限制
        document_ids: 限定检索的文献范围，None 表示不限
        similarity_threshold: 余弦相似度阈值（0-1，越大越严格）
        query_vector: 可选的预计算查询向量；未提供时实时生成
        max_chunks_per_doc: 单篇文献最多保留的分块数
        kind_filter: 仅返回这些块类型（如 ["table","figure"]）；None 表示不过滤类型
        exclude_ref: 默认排除参考文献（kind='ref'）分块
    """
    from app.models.document import Document

    top_k = top_k or settings.top_k
    if query_vector is None:
        query_vector = await embed_text(query)

    # 计算余弦距离：cosine_distance = 1 - cosine_similarity
    # 阈值 0.3 对应距离 0.7
    distance_threshold = 1.0 - similarity_threshold

    # 先取一个更大的候选池，便于后续按文档去重并保留高质量结果
    candidate_limit = top_k * 3

    stmt = (
        select(
            DocumentChunk,
            (1 - DocumentChunk.embedding.cosine_distance(query_vector)).label("similarity"),
        )
        .join(Document)
        .where(DocumentChunk.embedding.cosine_distance(query_vector) <= distance_threshold)
        .order_by(DocumentChunk.embedding.cosine_distance(query_vector))
        .limit(candidate_limit)
    )

    if document_ids:
        # 显式指定文档范围（如问答区绑定的临时文档）：精准检索这些文档，含临时文档
        stmt = stmt.where(Document.id.in_(document_ids))
    else:
        # 未指定范围时按方向检索共享文献库；排除临时文档
        stmt = stmt.where(Document.is_temporary.is_(False))
        if research_direction:
            # 方向共享池（已过方向审核）+ 本人全部文档（含个人库与待审文档）
            stmt = stmt.where(document_service.visibility_gate_clause(research_direction, user_id))
        else:
            # 未提供方向时回退到个人文献（兜底，避免检索到无关方向）
            stmt = stmt.where(Document.user_id == user_id)

    # 块类型过滤：默认排除参考文献，可按类型（table/figure 等）精检索
    kind_clause = _chunk_kind_clause(kind_filter, exclude_ref)
    if kind_clause is not None:
        stmt = stmt.where(kind_clause)

    result = await db.execute(stmt)
    rows = result.all()

    # 去重：每篇文档最多保留 max_chunks_per_doc 个最相关的分块，
    # 再按全局相似度取前 top_k 个，兼顾召回率与上下文长度
    doc_chunk_counts: dict[UUID, int] = {}
    deduped_chunks: list[DocumentChunk] = []
    for row in rows:
        chunk = row[0]
        count = doc_chunk_counts.get(chunk.document_id, 0)
        if count >= max_chunks_per_doc:
            continue
        doc_chunk_counts[chunk.document_id] = count + 1
        deduped_chunks.append(chunk)
        if len(deduped_chunks) >= top_k:
            break

    return deduped_chunks


async def retrieve_chunks_keyword(
    db: AsyncSession,
    query: str,
    *,
    top_k: int = 5,
    max_chunks_per_doc: int = 3,
    research_direction: str | None = None,
    document_ids: list[UUID] | None = None,
    user_id: UUID | None = None,
    exclude_ref: bool = True,
) -> list[DocumentChunk]:
    """关键词检索文献分块：按查询词 ILIKE 命中数打分，与向量检索互补。

    中文/英文关键词由 _extract_search_keywords 提取（含边缘停用字清理）；
    命中计数在去掉 [标题] 前缀的正文上按候选池 IDF 加权（稀有术语权重更高，
    论文标题高频词权重被压低），逐篇去重后取前 top_k。无需 query embedding，
    对方法名/术语/数值类细节题是向量通道的有效补充。

    Returns:
        按命中分排序、逐篇去重后的分块列表；无可提取关键词或无命中时返回空列表。
    """
    from app.models.document import Document

    keywords: list[str] = []
    seen: set[str] = set()
    for raw in _extract_search_keywords(query):
        cleaned = _clean_keyword(raw)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            keywords.append(cleaned)
    if not keywords:
        return []

    candidate_limit = min(max(top_k * 3, len(keywords)), 200)
    stmt = (
        select(DocumentChunk)
        .join(Document)
        .where(or_(*[DocumentChunk.content.ilike(f"%{kw}%") for kw in keywords]))
        .limit(candidate_limit)
    )
    if document_ids:
        stmt = stmt.where(Document.id.in_(document_ids))
    else:
        stmt = stmt.where(Document.is_temporary.is_(False))
        if research_direction and user_id is not None:
            # 与向量通道同一口径：方向共享池（已过审）+ 本人全部文档
            stmt = stmt.where(document_service.visibility_gate_clause(research_direction, user_id))
        elif research_direction:
            stmt = stmt.where(document_service.shared_pool_clause(research_direction))
        elif user_id is not None:
            stmt = stmt.where(Document.user_id == user_id)

    # 与向量通道一致：默认排除参考文献分块
    kind_clause = _chunk_kind_clause(None, exclude_ref)
    if kind_clause is not None:
        stmt = stmt.where(kind_clause)

    result = await db.execute(stmt)
    candidates = list(result.scalars().all())

    lowered = [kw.lower() for kw in keywords]
    # 候选池内 IDF 加权：避免"标题重复词"（如每块都带论文名）主导打分
    total_candidates = max(len(candidates), 1)
    doc_freq = dict.fromkeys(lowered, 0)
    for chunk in candidates:
        low = _chunk_body(chunk.content or "").lower()
        for kw in lowered:
            if kw in low:
                doc_freq[kw] += 1
    idf = {kw: math.log((total_candidates + 1) / (doc_freq[kw] + 1)) + 1 for kw in lowered}

    scored: list[tuple[float, int, DocumentChunk]] = []
    for chunk in candidates:
        content_lower = _chunk_body(chunk.content or "").lower()
        hits = sum(content_lower.count(kw) * idf[kw] for kw in lowered)
        if hits > 0:
            scored.append((hits, int(getattr(chunk, "chunk_index", 0) or 0), chunk))
    scored.sort(key=lambda item: (-item[0], item[1]))

    # 逐篇去重，与向量通道口径一致
    doc_counts: dict[UUID, int] = {}
    deduped: list[DocumentChunk] = []
    for _hits, _index, chunk in scored:
        count = doc_counts.get(chunk.document_id, 0)
        if count >= max_chunks_per_doc:
            continue
        doc_counts[chunk.document_id] = count + 1
        deduped.append(chunk)
        if len(deduped) >= top_k:
            break
    return deduped


async def retrieve_wiki_pages(
    db: AsyncSession,
    query: str,
    user_id: UUID | None = None,
    limit: int = 3,
    similarity_threshold: float | None = None,
    query_vector: list[float] | None = None,
    research_direction: str | None = None,
) -> list[WikiPage]:
    """检索 wiki 页面：优先使用向量检索，回退到关键词匹配。

    仅检索有真实内容的 source/analysis 页；entity/topic 为占位空壳模板，不参与问答检索。

    Args:
        db: 数据库会话
        query: 查询文本
        user_id: 当前用户 ID（目前未参与过滤，预留）
        limit: 返回最大数量
        query_vector: 可选的预计算查询向量；未提供时实时生成
        research_direction: 研究方向过滤，None 表示不限制
    """
    # 尝试向量检索
    try:
        if query_vector is None:
            query_vector = await embed_text(query)
        threshold = (
            similarity_threshold
            if similarity_threshold is not None
            else _similarity_setting("rag_wiki_similarity_threshold", 0.35)
        )
        distance_threshold = 1.0 - threshold
        stmt = (
            select(WikiPage)
            .where(
                WikiPage.status == "completed",
                WikiPage.page_type.in_(["source", "analysis"]),
                WikiPage.embedding.isnot(None),
                WikiPage.embedding.cosine_distance(query_vector) <= distance_threshold,
            )
            .order_by(WikiPage.embedding.cosine_distance(query_vector))
            .limit(limit)
        )
        if research_direction:
            stmt = stmt.where(WikiPage.research_direction == research_direction)

        result = await db.execute(stmt)
        vector_results = list(result.scalars().all())
        if vector_results:
            return vector_results
    except Exception:
        logger.debug("Wiki 向量检索失败，回退到关键词匹配")

    # 回退：关键词匹配
    keywords = _extract_search_keywords(query)
    if not keywords:
        return []

    filters = []
    for kw in keywords:
        filters.append(WikiPage.title.ilike(f"%{kw}%"))
        filters.append(WikiPage.content.ilike(f"%{kw}%"))

    stmt = (
        select(WikiPage)
        .where(
            WikiPage.status == "completed",
            WikiPage.page_type.in_(["source", "analysis"]),
            or_(*filters),
        )
        .order_by(WikiPage.updated_at.desc())
        .limit(limit)
    )
    if research_direction:
        stmt = stmt.where(WikiPage.research_direction == research_direction)

    result = await db.execute(stmt)
    return list(result.scalars().all())


async def retrieve_web_papers(
    query: str, limit: int = 3, research_direction: str | None = None
) -> list[dict[str, Any]]:
    """为 AI 问答检索最多三篇可核验的学术论文。"""
    try:
        try:
            academic_papers = await _retrieve_academic(query, limit, research_direction)
        except Exception as exc:
            logger.warning("学术搜索异常: %s", exc)
            academic_papers = []
        papers: list[dict[str, Any]] = []
        seen: set[str] = set()
        for paper in academic_papers:
            pid = paper.get("paper_id", "") or paper.get("url", "")
            if pid and pid in seen:
                continue
            seen.add(pid)
            papers.append(paper)
        return papers[:limit]
    except Exception:
        logger.exception("联网搜索失败")
        return []


async def retrieve_general_web_results(query: str, limit: int = 3) -> list[dict[str, Any]]:
    """为普通知识问答检索网页资料，不进入论文/DOI/期刊逻辑。"""
    try:
        raw_results = await search_service.search_web_general(query, limit=limit)
    except Exception:
        logger.exception("普通联网搜索失败")
        return []

    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_results:
        url = item.get("url") or item.get("link") or ""
        title = item.get("title") or ""
        key = (url or title).strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        results.append(
            {
                "title": title,
                "url": url,
                "snippet": (
                    item.get("snippet")
                    or item.get("summary")
                    or item.get("content")
                    or item.get("abstract")
                    or ""
                ),
                "source": item.get("source") or item.get("site_name") or item.get("domain") or "",
                "published_at": (
                    item.get("published_at")
                    or item.get("published_date")
                    or item.get("publishedDate")
                    or ""
                ),
            }
        )
        if len(results) >= limit:
            break
    return results


async def retrieve_full_document(
    db: AsyncSession,
    document_ids: list[UUID],
    user_id: UUID,
    max_chars: int | None = None,
) -> tuple[str, str] | tuple[None, None]:
    """精读模式：重解析原文件取完整全文，绕过向量检索。

    向量检索每篇文档最多返回3个分块，无法保证方法章节完整。
    精读需要看到完整的5章结构，因此直接重解析原文件。

    Returns:
        (formatted_text, document_title) 或 (None, None) 表示未找到可用文献
    """
    from pathlib import Path as _Path

    from app.models.document import Document
    from app.services.document_parser import parse_document

    # 精读需要看到完整章节结构，全文预算比普通 RAG 上下文大得多
    if max_chars is None:
        max_chars = _positive_int_setting("rag_deep_reading_max_chars", 30000)

    document = None
    for doc_id in document_ids or []:
        result = await db.execute(
            select(Document).where(
                Document.id == doc_id,
                Document.user_id == user_id,
                Document.status == "completed",
            )
        )
        doc = result.scalar_one_or_none()
        if doc is not None:
            document = doc
            break

    if document is None:
        return None, None

    file_path = _Path(document.file_path)
    if not file_path.exists():
        logger.warning("精读：文献文件不存在 %s", file_path)
        return None, None

    try:
        parsed = parse_document(file_path, document.file_type)
    except Exception as exc:
        logger.warning("精读：解析文件失败 %s: %s", file_path, exc)
        return None, None

    title = document.title or parsed.metadata.get("title") or "未知标题"
    author = parsed.metadata.get("author", "")

    # DOCX：利用 heading 结构插入章节标记；PDF/TXT：使用全文
    if document.file_type == "docx" and any(s.get("type") == "heading" for s in parsed.sections):
        parts: list[str] = []
        pending: list[str] = []
        for section in parsed.sections:
            if section.get("type") == "heading":
                if pending:
                    parts.append("\n".join(pending))
                    pending = []
                parts.append(f"\n\n[{section['text']}]")
            else:
                pending.append(section.get("text", ""))
        if pending:
            parts.append("\n".join(pending))
        full_text = "\n".join(parts)
    else:
        full_text = parsed.text

    if len(full_text) > max_chars:
        full_text = full_text[:max_chars].rstrip() + "\n\n[全文已截断，以上为前部分内容]"

    header = f"《{title}》"
    if author:
        header += f"\n作者：{author}"
    formatted = f"{header}\n\n{full_text}"
    return formatted, title


async def _retrieve_academic(
    query: str, limit: int = 3, research_direction: str | None = None
) -> list[dict[str, Any]]:
    """从统一学术搜索中取最相关的少量论文作为问答证据。"""
    results = await search_service.search_academic(
        query,
        limit=limit,
        direction=research_direction,
    )
    return results.get("papers", [])


async def retrieve_context(
    db: AsyncSession,
    query: str,
    user_id: UUID,
    top_k: int | None = None,
    max_chunks_per_doc: int = 5,
    research_direction: str | None = None,
    document_ids: list[UUID] | None = None,
    include_web: bool = False,
    include_wiki: bool = True,
    rewrite_query: bool = False,
    stop_signal: StopSignal | None = None,
    hybrid_keyword: bool | None = None,
    query_vectors: list[list[float]] | None = None,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """同时检索本地文献、wiki 页面和联网搜索结果。

    查询嵌入只生成一次，并复用于本地文献与 wiki 向量检索；
    数据库检索共享同一 AsyncSession，串行执行（asyncpg 不支持并发）；联网检索与其并发。

    Args:
        include_web: 是否启用联网搜索。默认 False；开启时会并发检索顶刊顶会/通用学术 API。
                     知识库检索结果仅作为辅助参考，不应因本地资料不足而拒绝回答。
        include_wiki: 是否启用知识库 Wiki 检索。默认 True；评测 Wiki 对问答质量的影响时
                     可关闭（关闭后上下文只含文献分块，与纯文献 RAG 行为一致）。
        max_chunks_per_doc: 单篇文献最多保留的分块数（去重上限）。调大可提升
                           片段级召回，代价是同一篇文献占据更多上下文名额。
        rewrite_query: 是否启用查询改写。默认 False；开启时会生成多个检索变体并合并结果。
        stop_signal: 可选的取消信号，设置后提前终止检索。
        hybrid_keyword: 是否启用关键词互补检索。默认 None 表示跟随
                       RAG_HYBRID_KEYWORD_ENABLED；显式指定可覆盖（评测对比用）。
        query_vectors: 预计算的查询向量（调用方在意图 LLM 分类期间投机生成）。
                       首个向量对应原始查询 query；启用改写时仅为变体补齐 embedding。

    Returns:
        (本地上下文列表, 联网搜索结果列表)

    Raises:
        Exception: 检索失败不再静默降级为空上下文，直接抛给上层走 [ERROR] 协议。
    """
    return await _retrieve_context_internal(
        db,
        query,
        user_id,
        top_k=top_k,
        max_chunks_per_doc=max_chunks_per_doc,
        research_direction=research_direction,
        document_ids=document_ids,
        include_web=include_web,
        include_wiki=include_wiki,
        rewrite_query=rewrite_query,
        stop_signal=stop_signal,
        hybrid_keyword=hybrid_keyword,
        query_vectors=query_vectors,
    )


async def _retrieve_context_internal(
    db: AsyncSession,
    query: str,
    user_id: UUID,
    top_k: int | None = None,
    max_chunks_per_doc: int = 5,
    research_direction: str | None = None,
    document_ids: list[UUID] | None = None,
    include_web: bool = False,
    include_wiki: bool = True,
    rewrite_query: bool = False,
    stop_signal: StopSignal | None = None,
    hybrid_keyword: bool | None = None,
    query_vectors: list[list[float]] | None = None,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """retrieve_context 的内部实现，负责实际的检索逻辑。"""
    if stop_signal and stop_signal.is_set():
        return [], []

    hybrid_keyword = (
        settings.rag_hybrid_keyword_enabled if hybrid_keyword is None else hybrid_keyword
    )

    queries = [query]
    if rewrite_query and settings.rag_query_rewrite_enabled:
        queries = await rewrite_query_for_rag(
            query, count=settings.rag_rewrite_variants, stop_signal=stop_signal
        )
        # 确保原始查询排在第一位且一定参与检索
        queries = [query] + [q for q in queries if q != query]

    local_items: list[Any] = []
    web_papers: list[dict[str, Any]] = []
    target_k = top_k or settings.top_k

    # Rerank 精排：向量检索取大候选池后精排截断（测试替换 settings 时安全回退）
    _rerank_flag = getattr(settings, "rag_rerank_enabled", False)
    rerank_enabled = isinstance(_rerank_flag, bool) and _rerank_flag
    rerank_candidates = _positive_int_setting("rag_rerank_candidates", 15)
    rerank_top_n = _positive_int_setting("rag_rerank_top_n", 6)
    chunk_candidate_k = max(target_k, rerank_candidates) if rerank_enabled else target_k

    # 限制查询改写后的并发检索数量，避免同时发起过多外部 API 请求
    _retrieve_semaphore = asyncio.Semaphore(2)
    # 所有查询变体共享同一个 AsyncSession，数据库检索必须串行（asyncpg 不支持并发操作同一连接）
    _db_lock = asyncio.Lock()

    # 并行生成所有查询变体的 embedding，减少多次 API 调用带来的串行延迟
    if stop_signal and stop_signal.is_set():
        return [], []
    # 调用方可能已在意图 LLM 分类期间投机预计算首查询向量（与分类并行）；
    # 提供时只为改写变体补齐 embedding，首向量恒对应 queries[0]（原始查询）。
    if query_vectors is not None:
        head_vectors = list(query_vectors[:1])
        variant_vectors = await embed_texts(queries[1:]) if len(queries) > 1 else []
        query_vectors = head_vectors + variant_vectors
    else:
        query_vectors = await embed_texts(queries)

    async def _retrieve_for_query(
        q: str, qv: list[float]
    ) -> tuple[list[Any], list[Any], list[Any], list[dict[str, Any]]]:
        """对单个查询检索本地文献、wiki 和联网论文。

        本地文献与 wiki 检索共享同一个 AsyncSession，必须在 _db_lock 内串行执行
        （asyncpg 不支持并发操作同一连接）；联网检索是纯 HTTP，与数据库检索并发。
        """
        if stop_signal and stop_signal.is_set():
            return [], [], []
        async with _retrieve_semaphore:
            web_task: asyncio.Task[list[dict[str, Any]]] | None = (
                asyncio.ensure_future(
                    retrieve_web_papers(q, limit=3, research_direction=research_direction)
                )
                if include_web
                else None
            )
            try:
                async with _db_lock:
                    chunks = await retrieve_chunks(
                        db,
                        q,
                        user_id,
                        top_k=chunk_candidate_k,
                        max_chunks_per_doc=max_chunks_per_doc,
                        research_direction=research_direction,
                        document_ids=document_ids,
                        query_vector=qv,
                    )
                    if rerank_enabled:
                        chunks = await rerank_chunks(q, chunks, top_n=rerank_top_n)
                    wiki_pages: list[Any] = []
                    if include_wiki:
                        wiki_pages = await retrieve_wiki_pages(
                            db,
                            q,
                            limit=target_k,
                            query_vector=qv,
                            research_direction=research_direction,
                        )
                    keyword_chunks: list[Any] = []
                    if hybrid_keyword:
                        keyword_chunks = await retrieve_chunks_keyword(
                            db,
                            q,
                            top_k=target_k,
                            max_chunks_per_doc=max_chunks_per_doc,
                            research_direction=research_direction,
                            document_ids=document_ids,
                            user_id=user_id,
                        )
            except BaseException:
                if web_task is not None:
                    web_task.cancel()
                raise
            papers: list[dict[str, Any]] = []
            if web_task is not None:
                try:
                    papers = await web_task
                except Exception:
                    # 联网检索失败降级为仅本地结果；数据库检索失败已在上方抛出
                    logger.warning("联网论文检索失败，降级为仅本地结果: query=%s", q)
            return chunks, wiki_pages, keyword_chunks, papers

    # 并行执行所有查询变体的检索，降低多查询改写时的总延迟
    results = await asyncio.gather(
        *(_retrieve_for_query(q, qv) for q, qv in zip(queries, query_vectors, strict=False))
    )

    if stop_signal and stop_signal.is_set():
        return [], []

    context_item_limit = _positive_int_setting("rag_context_max_items", target_k)
    keyword_results = [r[2] for r in results] if hybrid_keyword else None
    local_items, web_papers = _rank_fused_context(
        results,
        keyword_results,
        local_limit=context_item_limit,
        web_limit=min(context_item_limit, 4),
    )

    return local_items, web_papers


async def stream_answer(
    query: str,
    local_items: list[Any],
    web_papers: list[dict[str, Any]],
    general_web_results: list[dict[str, Any]] | None = None,
    previous_messages: list[dict[str, str]] | None = None,
    use_knowledge_base: bool = True,
    stop_signal: StopSignal | None = None,
    mode: str = "default",
    deep_reading_context: str | None = None,
    research_direction: str | None = None,
    validation_out: dict[str, Any] | None = None,
    intent_category: str | None = None,
    question_type: str | None = None,
) -> AsyncGenerator[str, None]:
    """流式生成回答。

    当 LLM_API_KEY 为空时，返回伪流式回答，用于本地验证。

    Args:
        query: 当前问题。
        local_items: 本地检索结果（普通RAG路径使用）。
        web_papers: 联网论文检索结果。
        general_web_results: 普通网页检索结果，不按论文处理。
        previous_messages: 历史消息，每项包含 role 与 content。
        use_knowledge_base: 是否基于检索到的资料回答。
        stop_signal: 可选的取消信号，设置后提前终止生成。
        mode: 回答模式：default / deep_reading / survey / writing
        deep_reading_context: 精读专用——完整文档全文字符串（由 retrieve_full_document 提供）。
            提供时直接作为分析依据，不再使用向量检索结果。
        validation_out: 可选的输出字典，用于把生成后校验结果带给上层（问答观测记录）：
            写入 "validated"（是否实际执行校验）与 "issues"（问题列表）。
        intent_category: 意图类别（casual/knowledge/literature）。knowledge 类在
            无检索上下文时直接用自身知识回答，不声明检索失败；其余类别走
            NO_CONTEXT_PROMPT 并在末尾说明检索情况。
    """
    if stop_signal and stop_signal.is_set():
        return

    # Wiki 条目（实验室知识库）从本地文献中拆出，单独成段并优先保证预算；
    # 文献分块使用剩余预算，联网部分不变
    wiki_items = [item for item in local_items if isinstance(item, WikiPage)]
    chunk_items = [item for item in local_items if not isinstance(item, WikiPage)]
    context_max_chars = _positive_int_setting("rag_context_max_chars", 12000)
    local_budget = int(context_max_chars * 0.75)
    wiki_context, next_idx = _format_local_context(wiki_items)
    wiki_context = _limit_context_text(wiki_context, local_budget)
    local_context, next_idx = _format_local_context(chunk_items, start=next_idx)
    local_context = _limit_context_text(local_context, max(0, local_budget - len(wiki_context)))
    web_context, _ = _format_web_context(web_papers, start=next_idx)
    web_context = _limit_context_text(
        web_context, max(0, context_max_chars - len(wiki_context) - len(local_context))
    )
    general_web_context, _ = _format_general_web_context(
        general_web_results or [],
        start=next_idx + len(web_papers),
    )
    general_web_context = _limit_context_text(
        general_web_context,
        max(
            0,
            context_max_chars - len(wiki_context) - len(local_context) - len(web_context),
        ),
    )

    # 仅在有资料时才附加参考上下文；知识库区块置于文献区块之前
    parts = []
    if wiki_context:
        parts.append(f"【实验室知识库（优先参考）】\n{wiki_context}")
    if local_context:
        parts.append(f"【本地文献资料】\n{local_context}")
    if web_context:
        parts.append(f"【联网论文证据】\n{web_context}")
        parts.append(
            "【文献叙述要求】仅使用上述最多三篇论文作为证据。回答时先概括结论，"
            "再说明每篇论文的研究对象、方法或贡献如何支持该结论；不要把论文列表原样复述。"
        )
    if general_web_context:
        parts.append(f"【联网网页资料】\n{general_web_context}")
        parts.append(
            "【网页资料使用要求】这些是普通网页资料，不是论文证据。可用于回答实时信息、版本、"
            "政策、工具用法或常规知识补充；不要把网页资料描述成论文、期刊或学术引用。"
        )
    context_section = "\n\n".join(parts) if parts else ""

    # 回答 profile：按问题类型注入结构指引（与检索侧的类型驱动参数同一来源）
    profile_guidance = ANSWER_PROFILE_GUIDANCE.get(question_type or "")
    if profile_guidance:
        context_section = (
            f"{context_section}\n\n【回答要点】{profile_guidance}"
            if context_section
            else f"【回答要点】{profile_guidance}"
        )

    has_context_sources = bool(local_items or web_papers or general_web_results)
    domain_line = _get_domain_line(research_direction)

    if not settings.llm_api_key:
        if has_context_sources:
            demo_text = (
                f"（本地演示模式）根据检索到的 {len(local_items)} 段本地文献和 "
                f"{len(web_papers)} 篇联网论文、{len(general_web_results or [])} 条网页资料，"
                f"问题「{query}」的答案是：\n\n"
                "由于未配置 LLM_API_KEY，当前返回的是占位回答。"
                "配置真实 API Key 后即可看到基于上下文的生成结果。"
            )
        else:
            demo_text = f"（本地演示模式）{query}\n\n由于未配置 LLM_API_KEY，当前返回的是占位回答。"
        # 模拟流式，每 4 个字符输出一次
        for i in range(0, len(demo_text), 4):
            yield demo_text[i : i + 4]
        return

    if mode == "deep_reading":
        # 精读优先使用完整文档全文（retrieve_full_document 提供），
        # 而非向量检索的零散分块，保证能看到完整的方法/实验章节。
        reading_source = deep_reading_context or context_section
        if reading_source:
            prompt = DEEP_READING_PROMPT.format(
                context_section=reading_source,
                query=query,
            )
        else:
            # 精读模式依赖论文原文，没有上下文时直接给出明确提示，不静默降级
            yield (
                "**⚠️ 精读模式：未找到可分析的论文**\n\n"
                "精读分析需要一篇完整的论文原文作为依据。请尝试：\n\n"
                "- 在 AI 问答区上传要精读的论文（PDF/DOCX），再提问\n"
                "- 或先将论文加入「文献库」，在对话中绑定该文献后提问\n\n"
                "如果你想了解某个研究方向的总体情况，可以问「帮我梳理某某方向的研究现状」，"
                "我会以综述模式回答。"
            )
            return
    elif mode == "survey":
        prompt = SURVEY_PROMPT.format(
            context_section=context_section
            if context_section
            else "（未检索到相关文献，请基于专业知识生成综述）",
            query=query,
        )
    elif mode == "writing":
        prompt = WRITING_PROMPT.format(
            context_section=context_section
            if context_section
            else "（未检索到相关文献，请基于专业知识协助写作）",
            query=query,
        )
    elif context_section:
        prompt = SYSTEM_PROMPT.format(
            domain_line=domain_line,
            context_section=context_section,
            query=query,
        )
    elif use_knowledge_base:
        if intent_category == "knowledge":
            # 常规知识问答无上下文：直接用模型自身知识回答，不声明检索情况
            prompt = GENERAL_PROMPT.format(query=query)
        else:
            # 文献类无上下文：基于专业知识回答，仅在末尾说明检索情况，不拒绝
            prompt = NO_CONTEXT_PROMPT.format(domain_line=domain_line, query=query)
    else:
        prompt = GENERAL_PROMPT.format(query=query)

    history_messages = [
        {"role": msg["role"], "content": msg["content"]}
        for msg in (previous_messages or [])
        if msg.get("role") in ("user", "assistant") and msg.get("content")
    ]

    # 精读需要逐章展开，输出上限更高；其余模式沿用默认上限
    if mode == "deep_reading":
        max_tokens = _positive_int_setting("rag_deep_reading_max_tokens", settings.rag_max_tokens)
    else:
        max_tokens = settings.rag_max_tokens

    payload = {
        "model": settings.llm_model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是一个专业的学术助手。请严格遵循以下规则："
                    "1. 直接给出答案，不输出任何思考过程、推理步骤或内心独白；"
                    "2. 不使用  response、think 等 XML 标签包裹内容；"
                    "3. 用标准 Markdown 格式组织回答（标题、列表、表格等）。"
                ),
            },
            *history_messages,
            {"role": "user", "content": prompt},
        ],
        "stream": True,
        "temperature": 0.3,
        "max_tokens": max_tokens,
        # 推理型模型在长检索上下文下可能把输出预算全部消耗在 reasoning_content，
        # 最终 content 为空。强度可配（RAG_REASONING_EFFORT），在不吞预算的前提下
        # 尽量保留推理深度；不支持该参数的网关走移除参数后的重试。
        "reasoning_effort": settings.rag_reasoning_effort,
    }

    # 并发控制：按模式取信号量，满则排队等待；超时提示繁忙而非报错。
    # 信号量在整个流式期间持有（请求一直"在飞行"中），生成正常结束或被中断后才释放，
    # 这就是"精读队列"的轻量实现——第 5 个并发请求会在此处等待前面的空出名额。
    semaphore = _get_llm_semaphore(mode)
    wait_timeout = _positive_float_setting("llm_semaphore_wait_timeout", 60.0)
    acquired = False
    try:
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=wait_timeout)
            acquired = True
        except TimeoutError as exc:
            logger.warning("LLM 信号量等待超时（mode=%s），提示系统繁忙", mode)
            raise LLMStreamError("当前使用人数较多，系统繁忙，请稍后重试") from exc
        answer_parts: list[str] = []
        async for token in _stream_llm_with_retry(payload, stop_signal):
            answer_parts.append(token)
            yield token

        # 生成后校验：仅在有检索上下文（知识类回答）且未被用户停止时核对；
        # 校验提示作为普通 token 追加，随回答一并落库与写入缓存；
        # 校验自身失败一律静默通过，不影响正常回答
        if has_context_sources and not (stop_signal and stop_signal.is_set()):
            issues = await validate_answer_with_context(
                query, "".join(answer_parts), local_items, web_papers, general_web_results
            )
            if validation_out is not None:
                validation_out["validated"] = bool(settings.qa_validation_enabled)
                validation_out["issues"] = issues
            if issues:
                yield _format_validation_notice(issues)
    finally:
        if acquired:
            semaphore.release()

    # 流结束后不再附加【引用来源】文本，引用由 _stream_answer_for_conversation 单独构建并通过 [CITATIONS] 事件发送


class LLMStreamError(Exception):
    """LLM 流式调用失败。

    message 为可展示给用户的简短文案（不含堆栈、密钥或供应商响应），
    上层据此走 SSE data: [ERROR] 协议；失败内容不落库、不写入 Q&A 缓存。
    """


async def _stream_llm_with_retry(
    payload: dict[str, Any],
    stop_signal: StopSignal | None = None,
) -> AsyncGenerator[str, None]:
    """向 LLM 发起流式请求，最多重试 3 次，失败抛出 LLMStreamError。

    仅在尚未产出任何 token 时重试；已产出部分内容后断流不再整段重试（避免答案重复），
    直接按失败处理。错误一律抛给上层走 [ERROR] 协议，不再把错误提示文本当正常回答
    产出（避免错误文本落库并写入 Q&A 缓存）。
    """
    client = get_async_client()
    last_exc: Exception | None = None
    yielded_any = False
    request_payload = dict(payload)
    for attempt in range(3):
        attempt_yielded = False
        try:
            async with client.stream(
                "POST",
                f"{settings.llm_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json=request_payload,
                follow_redirects=True,
            ) as response:
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    error_text = await exc.response.aread()
                    logger.error(
                        "LLM API 返回错误: status=%s body=%s",
                        exc.response.status_code,
                        error_text.decode()[:500],
                    )
                    # 不支持 reasoning_effort 的兼容网关通常返回 400/404/422；
                    # 移除该可选参数后重试一次，保留对其他 OpenAI 兼容服务的支持。
                    if (
                        exc.response.status_code in (400, 404, 422)
                        and "reasoning_effort" in request_payload
                    ):
                        request_payload.pop("reasoning_effort", None)
                        last_exc = exc
                        continue
                    # 5xx 可重试（此处尚未产出任何 token），其余 4xx 直接失败
                    if exc.response.status_code >= 500:
                        last_exc = exc
                        await asyncio.sleep(min(2**attempt, 4))
                        continue
                    raise LLMStreamError(
                        f"LLM 服务暂时不可用，状态码: {exc.response.status_code}，请检查配置"
                    ) from exc

                async for line in response.aiter_lines():
                    if stop_signal and await stop_signal.check():
                        logger.debug("stream_answer 收到停止信号，提前结束")
                        break
                    line = line.strip()
                    if not line or line == "data: [DONE]":
                        continue
                    if line.startswith("data: "):
                        line = line[6:]
                    try:
                        data: dict[str, Any] = json.loads(line)
                    except Exception:
                        continue
                    delta = data.get("choices", [{}])[0].get("delta", {})
                    content = delta.get("content")
                    # reasoning_content 是供应商返回的内部推理，不属于面向用户的回答。
                    # 无论 content 是否暂时为空，都不能把它回传或持久化到会话记录中。
                    if content:
                        yielded_any = True
                        attempt_yielded = True
                        yield content
            if attempt_yielded:
                # 流式请求成功且产出正文，正常结束。
                break
            last_exc = RuntimeError("LLM stream completed without content")
            logger.warning("LLM 流正常结束但 content 为空 (attempt %d/3)", attempt + 1)
            await asyncio.sleep(min(2**attempt, 4))
        except LLMStreamError:
            raise
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
            logger.warning("LLM 请求失败 (attempt %d/3): %s", attempt + 1, exc)
            last_exc = exc
            if yielded_any:
                # 已产出部分内容后断流不再整段重试，避免答案重复，直接按失败处理
                raise LLMStreamError("AI 服务响应中断，请稍后重试") from exc
            await asyncio.sleep(min(2**attempt, 4))
        except httpx.HTTPStatusError as exc:
            # 已在内部处理可重试状态码，此处为兜底
            logger.error("LLM HTTP 错误: %s", exc)
            raise LLMStreamError(
                f"LLM 服务暂时不可用，状态码: {exc.response.status_code}，请检查配置"
            ) from exc
        except Exception as exc:
            logger.exception("LLM 调用未知错误")
            raise LLMStreamError("调用 AI 服务时出错，请稍后重试") from exc
    else:
        # 全部重试失败
        if isinstance(last_exc, httpx.ConnectError):
            raise LLMStreamError("无法连接到 AI 服务，请检查网络配置和 LLM_BASE_URL") from last_exc
        if isinstance(last_exc, httpx.TimeoutException):
            raise LLMStreamError("AI 服务响应超时，请稍后重试") from last_exc
        if isinstance(last_exc, RuntimeError):
            raise LLMStreamError("AI 服务未返回正文，请稍后重试") from last_exc
        raise LLMStreamError("调用 AI 服务时出错，请稍后重试") from last_exc


QA_VALIDATION_PROMPT = """你是事实核对员。请核对下面的【回答】是否与【参考资料】一致。

核对要点：
- 回答中提及的文献、作者、数据来源是否真实存在于参考资料中（不得编造）。
- 回答的关键论断是否与参考资料明显矛盾。
- 参考资料未覆盖的内容（模型基于自身知识的补充）不算问题。

只输出 JSON，不要输出任何其他内容：
{{"pass": true, "issues": []}}
发现问题时：
{{"pass": false, "issues": ["问题1", "问题2"]}}
issues 最多 3 条，每条一句话，用面向用户的中文描述。

【参考资料】
{context}

【回答】
{answer}"""


def _build_validation_context_digest(
    local_items: list[Any],
    web_papers: list[dict[str, Any]],
    general_web_results: list[dict[str, Any]] | None,
    max_chars: int = 4000,
) -> str:
    """将检索资料压缩为"标题：摘要"清单供生成后校验核对，截断控制总长度避免成本失控。"""
    entries: list[str] = []
    for item in local_items or []:
        if isinstance(item, DocumentChunk):
            meta = item.chunk_metadata or {}
            entries.append(f"- 文献《{meta.get('doc_title', '未知文献')}》：{item.content[:400]}")
        elif isinstance(item, WikiPage):
            digest = strip_wiki_frontmatter(item.content)[:400]
            entries.append(f"- 知识库《{item.title}》：{digest}")
    for paper in web_papers or []:
        entries.append(f"- 论文《{paper.get('title', '')}》：{(paper.get('abstract') or '')[:400]}")
    for result in general_web_results or []:
        snippet = result.get("snippet") or ""
        entries.append(f"- 网页《{result.get('title', '')}》：{snippet[:400]}")
    return "\n".join(entries)[:max_chars]


def _parse_validation_result(content: str) -> list[str]:
    """解析校验模型输出的 JSON 结论；解析失败一律视为通过（返回空列表）。"""
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except Exception:
        return []
    if data.get("pass", True):
        return []
    issues = data.get("issues") or []
    return [str(issue).strip() for issue in issues if str(issue).strip()][:3]


async def validate_answer_with_context(
    query: str,
    answer: str,
    local_items: list[Any],
    web_papers: list[dict[str, Any]],
    general_web_results: list[dict[str, Any]] | None = None,
) -> list[str]:
    """生成后校验：核对回答与检索资料的一致性、是否有编造的来源。

    用一次轻量非流式 LLM 调用完成；任何调用异常或解析失败都视为通过（静默），
    绝不因校验本身出错而打断正常回答。

    Returns:
        发现的问题列表（面向用户的中文，最多 3 条）；空列表表示通过。
    """
    if not settings.qa_validation_enabled:
        return []
    try:
        digest = _build_validation_context_digest(local_items, web_papers, general_web_results)
        if not digest.strip():
            return []
        client = get_async_client()
        response = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={
                "model": settings.llm_model,
                "messages": [
                    {
                        "role": "user",
                        "content": QA_VALIDATION_PROMPT.format(context=digest, answer=answer),
                    }
                ],
                "stream": False,
                "temperature": 0,
                "max_tokens": 300,
            },
        )
        response.raise_for_status()
        content = response.json().get("choices", [{}])[0].get("message", {}).get("content", "")
        issues = _parse_validation_result(content)
        if issues:
            logger.info("问答校验未通过：query=%s issues=%s", query[:50], issues)
        return issues
    except Exception:
        logger.warning("问答校验调用失败，按通过处理", exc_info=True)
        return []


def _format_validation_notice(issues: list[str]) -> str:
    """将校验发现的问题格式化为追加在回答末尾的校验提示（Markdown 引用块）。"""
    lines = "\n".join(f"> {i}. {issue}" for i, issue in enumerate(issues, start=1))
    return f"\n\n---\n\n> ⚠️ **校验提示**：以下论断可能与检索到的资料不一致，建议核对原文：\n{lines}"


def build_citations_list(
    local_items: list[Any],
    web_papers: list[dict[str, Any]] | None = None,
    general_web_results: list[dict[str, Any]] | None = None,
    start: int = 1,
) -> list[dict[str, Any]]:
    """从本地检索结果和联网搜索结果构建统一编号引用列表。

    同一篇文献的多个 chunk 只生成一条引用。
    返回结构化字典列表，便于前端渲染可点击链接。
    """
    citations: list[dict[str, Any]] = []
    i = start

    # 本地文献 / Wiki 引用：按文档/来源去重；Wiki 排在前，与 prompt 中知识库区块的编号一致
    seen_doc_ids: set[UUID] = set()
    seen_wiki_ids: set[UUID] = set()
    for item in sorted(local_items, key=lambda it: 0 if isinstance(it, WikiPage) else 1):
        if isinstance(item, DocumentChunk):
            if item.document_id in seen_doc_ids:
                continue
            seen_doc_ids.add(item.document_id)
            meta = item.chunk_metadata or {}
            doc_title = meta.get("doc_title", "未知文献")
            page = meta.get("page", "")
            citations.append(
                {
                    "number": i,
                    "type": "local",
                    "evidence_level": "full_text",
                    "title": doc_title,
                    "url": f"/documents/{item.document_id}",
                    "page": page,
                    "document_id": str(item.document_id),
                }
            )
            i += 1
        elif isinstance(item, WikiPage):
            if item.id in seen_wiki_ids:
                continue
            seen_wiki_ids.add(item.id)
            citations.append(
                {
                    "number": i,
                    "type": "wiki",
                    "evidence_level": "curated_summary",
                    "title": item.title,
                    "url": f"/wiki/{item.page_type}/{item.slug}",
                    "page": None,
                }
            )
            i += 1

    # 联网论文引用
    for paper in web_papers or []:
        url = _paper_url(paper)
        if not url:
            logger.warning("联网论文 %s 没有可用链接", paper.get("paper_id", ""))
        citations.append(
            {
                "number": i,
                "type": "web",
                "evidence_level": (
                    "abstract" if str(paper.get("abstract") or "").strip() else "metadata"
                ),
                "title": paper.get("title", ""),
                "url": url,
                "page": None,
            }
        )
        i += 1

    # 普通网页引用
    for result in general_web_results or []:
        # 与 _paper_url 一样过协议白名单，javascript: 等不安全 URL 置空防 XSS
        url = _safe_url(result.get("url", "") or result.get("link", ""))
        citations.append(
            {
                "number": i,
                "type": "web_page",
                "title": result.get("title", ""),
                "url": url,
                "page": None,
            }
        )
        i += 1

    return citations


def format_citation_text(citation: dict[str, Any]) -> str:
    """将结构化引用格式化为人类可读的文本。"""
    if citation["type"] == "local":
        page = citation.get("page")
        page_info = f" 第{page}页" if page else ""
        return f"[{citation['number']}] 《{citation['title']}》{page_info}"
    if citation["type"] == "wiki":
        return f"[{citation['number']}] Wiki: [[{citation['title']}]]"
    if citation["type"] == "web_page":
        return f"[{citation['number']}] 网页: {citation['title']}"
    return f"[{citation['number']}] Web: {citation['title']}"


def format_citations_text(citations: list[dict[str, Any]]) -> list[str]:
    """将结构化引用列表格式化为文本列表（兼容旧数据）。"""
    return [format_citation_text(c) for c in citations]
