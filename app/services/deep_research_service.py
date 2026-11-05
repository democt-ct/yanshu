"""深度研究模式：一次规划 → 并行检索 → 压缩证据 → 流式撰写。

与 agent 循环的区别：不做"每轮重读全部上下文再决定下一步"的串行决策，
而是用一次 LLM 规划出全部检索查询，并行执行后一次性撰写。目标是把
"读上下文 + 决策"的轮次从 4+ 次压到 1 次，检索从串行压到并行。

失败处理：
- 规划 LLM 失败/解析失败 → 回退原句检索（联网侧会做翻译兜底）；
- 单路检索异常 → 返回空结果并记录来源状态，不影响其他通道；
- 无任何证据 → 由调用方落库明确失败文案；
- 撰写失败/超时 → 由调用方降级为证据清单。
"""

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.constants import STRICT_TOP_VENUES
from app.models.document_chunk import DocumentChunk
from app.models.wiki_page import WikiPage
from app.services.agent_loop import AgentLLMError, chat_complete
from app.services.external_auth_service import SOURCE_XMOL, load_storage_state
from app.services.rag_service import _stream_llm_with_retry, retrieve_context
from app.services.search_service import search_academic, search_web_general
from app.services.stop_signal_service import StopSignal

logger = logging.getLogger(__name__)

MAX_PLANNED_QUERIES = 3
MAX_LOCAL_DOCS = 8
MAX_LOCAL_CHUNKS_PER_DOC = 2
MAX_WIKI_PAGES = 3
MAX_PAPERS_WITH_ABSTRACT = 16
MAX_PAPERS_METADATA_ONLY = 6
MAX_WEB_PAGES = 8
MAX_EVIDENCE_CHARS = 24000
RETRIEVAL_TIMEOUT_S = 40.0
PLAN_TIMEOUT_S = 20.0
PLAN_MAX_TOKENS = 600
REPORT_MAX_TOKENS = 8192
SCREEN_TIMEOUT_S = 30.0
SCREEN_MAX_TOKENS = 1600
SCREEN_MAX_CANDIDATES = 30
DEEP_TIME_RANGES = {"2y": 2, "5y": 5, "all": None}

PLAN_SYSTEM_PROMPT = (
    "你是学术研究检索规划助手。先判断用户的调研诉求，再规划检索。\n"
    "第一步判断是否需要学术文献：问句想找论文/文献/综述/数据集/benchmark，"
    "或要求梳理某主题的研究现状 → paper_intent=true；"
    "问句是选型/科普/怎么做的泛调研（如\"调研下边缘部署框架哪个好\"），没有文献诉求 → paper_intent=false。\n"
    "第二步生成 3 个互补的英文检索查询（覆盖方法、应用、对比），偏向最近 2-3 年，"
    "可包含 2025、2026、recent、latest 等限定词。\n"
    "第三步从问句读取筛选参数：问句出现显式数字（如\"找10篇\"）时 limit 用该数字，"
    "否则 limit=5；\"近三年\"等时间表述 N≤2 年 → time_range=\"2y\"、3-5 年 → \"5y\"、"
    "要更早或全部 → \"all\"，未提时间 → \"2y\"；问句要数据集/基准 → screen_mode=\"dataset\"，"
    "否则 \"survey\"；问句说\"不限期刊/广泛看看\" → top_venues_only=false，否则 true。\n"
    '只输出 JSON，格式：{"queries": ["query 1", "query 2", "query 3"], '
    '"paper_intent": true, "limit": 5, "time_range": "2y", '
    '"screen_mode": "survey", "top_venues_only": true}。'
    "字段缺失或类型错误一律按默认值处理（paper_intent=true, limit=5, "
    'time_range="2y", screen_mode="survey", top_venues_only=true）。'
)

REPORT_SYSTEM_PROMPT = (
    "你是实验室知识管理系统的研究助手。基于给定的证据资料撰写一份研究综述。\n"
    "要求：\n"
    "1. 直接撰写综述正文，不输出任何思考过程、推理步骤或内心独白，不使用 think 标签；\n"
    "2. 只使用证据中的信息，禁止编造论文、数据或结论；\n"
    "3. 用 [编号] 标注引用，编号与证据段落一致；\n"
    "4. 按主题组织（现状、方法、对比、趋势），Markdown 格式；\n"
    "5. 证据不足时如实说明，不要强行下结论。"
)


# ---------------------------------------------------------------------------
# 规划
# ---------------------------------------------------------------------------


def parse_plan_queries(content: str) -> list[str]:
    """从模型输出中解析查询列表；容忍 ```json 包裹与前后说明文字。"""
    data = _extract_plan_json(content)
    queries = data.get("queries") if isinstance(data, dict) else None
    if not isinstance(queries, list):
        return []
    cleaned = [str(q).strip() for q in queries if str(q).strip()]
    return cleaned[:MAX_PLANNED_QUERIES]


def _extract_plan_json(content: str) -> dict[str, Any] | None:
    match = re.search(r"\{.*\}", content or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


# 问句未提供参数时的兜底（PLAN 模块 B：解析失败宁可信其要文献，且不阻断）
DEEP_RESEARCH_DEFAULTS: dict[str, Any] = {
    "paper_intent": True,
    "limit": 5,
    "time_range": "2y",
    "screen_mode": "survey",
    "top_venues_only": True,
}


def _coerce_bool(value: Any) -> bool | None:
    """布尔字段宽容解析：True/False 原样；明确字符串照语义；其余 None 回默认。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
    return None


def parse_plan_params(data: dict[str, Any] | None) -> dict[str, Any]:
    """校验规划输出里的筛选参数；缺失/类型错误/越界一律回默认值。"""
    params = dict(DEEP_RESEARCH_DEFAULTS)
    if not isinstance(data, dict):
        return params
    paper_intent = _coerce_bool(data.get("paper_intent"))
    if paper_intent is not None:
        params["paper_intent"] = paper_intent
    limit = data.get("limit")
    if limit is not None:
        with contextlib.suppress(TypeError, ValueError):
            params["limit"] = max(3, min(20, int(limit)))
    time_range = data.get("time_range")
    if isinstance(time_range, str) and time_range.strip() in DEEP_TIME_RANGES:
        params["time_range"] = time_range.strip()
    screen_mode = data.get("screen_mode")
    if isinstance(screen_mode, str) and screen_mode.strip() in {"survey", "dataset"}:
        params["screen_mode"] = screen_mode.strip()
    top_venues = _coerce_bool(data.get("top_venues_only"))
    if top_venues is not None:
        params["top_venues_only"] = top_venues
    return params


async def plan_research(topic: str) -> dict[str, Any]:
    """生成检索查询与筛选参数；LLM 不可用或输出不可解析时回退原句 + 默认参数。"""
    started = time.perf_counter()
    queries: list[str] = []
    params = dict(DEEP_RESEARCH_DEFAULTS)
    # params_source：参数从哪来（parsed 问句解析 / default 未启用解析 / fallback 失败兜底）
    params_source = "default"
    fallback = True
    try:
        message = await chat_complete(
            [
                {"role": "system", "content": PLAN_SYSTEM_PROMPT},
                {"role": "user", "content": f"研究主题：{topic}"},
            ],
            max_tokens=PLAN_MAX_TOKENS,
            temperature=0.2,
            timeout_s=PLAN_TIMEOUT_S,
        )
        content = str(message.get("content") or "")
        queries = parse_plan_queries(content)
        if queries:
            fallback = False
            params = parse_plan_params(_extract_plan_json(content))
            params_source = "parsed"
    except (AgentLLMError, Exception) as exc:  # noqa: BLE001 —— 规划失败必须可回退
        logger.warning("deep research planning failed, fallback to raw topic: %s", exc)
    if not queries:
        queries = [topic]
        params = dict(DEEP_RESEARCH_DEFAULTS)
        params_source = "fallback"
    return {
        "queries": queries,
        "fallback": fallback,
        "params": params,
        "params_source": params_source,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


# ---------------------------------------------------------------------------
# 并行检索
# ---------------------------------------------------------------------------


async def retrieve_evidence(
    db: AsyncSession,
    *,
    topic: str,
    user_id: UUID,
    queries: list[str],
    research_direction: str | None,
    time_range: str = "3y",
    include_papers: bool = True,
) -> dict[str, Any]:
    """本地检索、多路学术检索、通用网页检索并行执行；单路失败隔离。

    include_papers=False（非文献调研，PLAN 模块 B）：跳过全部学术源，
    只走本地知识库 + 通用网页检索。
    """
    started = time.perf_counter()
    semaphore = asyncio.Semaphore(2)  # 联网学术并发限 2，避免学术源限流

    # 本人 X-MOL 登录态（6a-3）：只加载一次，三路公开检索共用
    xmol_storage_state: dict[str, Any] | None = None
    if include_papers:
        try:
            xmol_storage_state = await load_storage_state(
                db, user_id=user_id, source=SOURCE_XMOL
            )
        except Exception:
            logger.warning("加载 X-MOL 登录态失败 user=%s", user_id, exc_info=True)

    async def web_task(query: str) -> dict[str, Any]:
        async with semaphore:
            # 深度研究需要尽可能多的相关文献：不限顶刊顶会；时间范围由参数
            # 控制（默认 3 年；学术 API 不稳定时，由通用网页检索兜底）
            return await search_academic(
                query, limit=10, direction=research_direction,
                only_top_venues=False, time_range=time_range,
                storage_state=xmol_storage_state, user_id=user_id,
            )

    async def general_task() -> list[dict[str, Any]]:
        """通用网页检索（SearXNG 主通道）：并发压力下上游偶发空结果，重试一次。"""
        results = await asyncio.wait_for(
            search_web_general(topic, limit=8, time_range="year"), timeout=15.0
        )
        if results:
            return results
        await asyncio.sleep(0.8)
        return await asyncio.wait_for(
            search_web_general(topic, limit=8, time_range="year"), timeout=15.0
        )

    tasks: list[asyncio.Task] = [
        asyncio.ensure_future(
            retrieve_context(
                db,
                topic,
                user_id,
                research_direction=research_direction,
                include_web=False,
                include_wiki=True,
                top_k=10,
            )
        ),
        asyncio.ensure_future(general_task()),
    ]
    if include_papers:
        tasks.extend(asyncio.ensure_future(web_task(query)) for query in queries)

    try:
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=RETRIEVAL_TIMEOUT_S,
        )
    except TimeoutError:
        for task in tasks:
            task.cancel()
        logger.warning("deep research retrieval timed out after %.0fs", RETRIEVAL_TIMEOUT_S)
        results = [TimeoutError("retrieval timeout")] * len(tasks)

    local_items: list[Any] = []
    web_papers: list[dict[str, Any]] = []
    general_results: list[dict[str, Any]] = []
    source_stats: list[dict[str, Any]] = []

    local_result = results[0] if results else None
    if isinstance(local_result, Exception) or local_result is None:
        source_stats.append({"source": "local", "status": "failed"})
    else:
        local_items = list(local_result[0] or [])
        source_stats.append(
            {"source": "local", "status": "ok", "result_count": len(local_items)}
        )

    general_result = results[1] if len(results) > 1 else None
    if isinstance(general_result, Exception) or general_result is None:
        source_stats.append({"source": "web_general", "status": "failed"})
    else:
        general_results = list(general_result or [])
        source_stats.append(
            {
                "source": "web_general",
                "status": "ok",
                "result_count": len(general_results),
            }
        )

    for query, result in zip(queries, results[2:], strict=False):
        if isinstance(result, Exception):
            source_stats.append({"source": "academic", "query": query, "status": "failed"})
            continue
        papers = list(result.get("papers") or [])
        web_papers.extend(papers)
        source_stats.append(
            {
                "source": "academic",
                "query": query,
                "status": "ok",
                "result_count": len(papers),
            }
        )
    if not include_papers:
        # 非文献路径如实留痕，来源面板不会出现"academic 失败"的误导
        source_stats.append({"source": "academic", "status": "skipped"})

    return {
        "local_items": local_items,
        "web_papers": web_papers,
        "general_results": general_results,
        "source_stats": source_stats,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


# ---------------------------------------------------------------------------
# 文献精选（PLAN 阶段 5.2）：硬过滤 + 批量 LLM 判摘要
# ---------------------------------------------------------------------------


def time_range_to_year_from(time_range: str | None) -> int | None:
    """'2y'/'5y' → 当前年份减 N；'all'/未知 → 不限。"""
    years = DEEP_TIME_RANGES.get(time_range or "")
    if not years:
        return None
    from datetime import datetime

    return datetime.now().year - years


def _venue_in_top_list(paper: dict[str, Any], top_venues: set[str]) -> bool:
    venue = str(paper.get("venue") or "").strip().lower()
    if not venue:
        return False
    return any(v.lower() in venue or venue in v.lower() for v in top_venues)


def _parse_screen_result(content: str, candidate_count: int) -> list[dict[str, Any]]:
    """解析批量判摘要的 JSON 输出；容错码块围栏与尾部逗号。"""
    text = str(content or "").strip()
    text = re.sub(r"^```(?:json)?\s*|```\s*$", "", text, flags=re.MULTILINE).strip()
    try:
        data = json.loads(text)
        items = data if isinstance(data, list) else data.get("papers") or []
    except json.JSONDecodeError:
        match = re.search(r"\[.*\]", text, flags=re.DOTALL)
        if not match:
            return []
        try:
            items = json.loads(match.group(0))
        except json.JSONDecodeError:
            return []
    parsed: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            n = int(item.get("n"))
        except (TypeError, ValueError):
            continue
        if not 1 <= n <= candidate_count:
            continue
        parsed.append(
            {
                "n": n,
                "match": bool(item.get("match")),
                "reason": str(item.get("reason") or "").strip()[:200],
                "datasets": [str(d)[:60] for d in (item.get("datasets") or [])][:8],
            }
        )
    return parsed


async def screen_papers(
    topic: str,
    papers: list[dict[str, Any]],
    *,
    limit: int = 5,
    year_from: int | None = None,
    top_venues_only: bool = True,
    mode: str = "survey",
    research_direction: str | None = None,
) -> dict[str, Any]:
    """文献精选：硬过滤（年份/期刊级别/有无摘要）→ 批量 LLM 判摘要 → 前 N 篇。

    判摘要求一次 LLM 调用处理全部候选（PLAN 阶段 5.2）；LLM 失败时
    回退为按年份取前 N 篇（fallback=True，无匹配理由）。
    """
    started = time.perf_counter()
    stats: dict[str, Any] = {"input": len(papers)}

    top_venues: set[str] = set()
    for venues in (STRICT_TOP_VENUES.get(research_direction or "", [])
                   or STRICT_TOP_VENUES.values()):
        top_venues.update(venues)

    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    no_abstract = 0
    for paper in papers:
        title = str(paper.get("title") or "").strip()
        key = str(paper.get("url") or title).strip().lower()
        if not title or not key or key in seen:
            continue
        seen.add(key)
        year = _year_key(paper)
        if year_from and year and year < year_from:
            continue
        if top_venues_only and not _venue_in_top_list(paper, top_venues):
            continue
        if not str(paper.get("abstract") or "").strip():
            no_abstract += 1  # 判摘要需要摘要；无摘要的进不了精选
            continue
        candidates.append(paper)
        if len(candidates) >= SCREEN_MAX_CANDIDATES:
            break
    stats["no_abstract_dropped"] = no_abstract
    stats["candidates"] = len(candidates)

    if not candidates:
        stats.update({"judged": 0, "matched": 0})
        return {
            "selected": [],
            "stats": stats,
            "fallback": True,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }

    listing_lines = []
    for idx, paper in enumerate(candidates, start=1):
        venue = paper.get("venue") or "—"
        year = _year_key(paper) or "—"
        abstract = str(paper.get("abstract") or "").strip()[:600]
        listing_lines.append(
            f"[{idx}] 《{paper.get('title')}》（{year}，{venue}）：{abstract}"
        )
    criterion = (
        "判断每篇是否使用了公开数据集或基准，并从摘要中提取数据集名称"
        if mode == "dataset"
        else "判断每篇是否与主题高度相关"
    )
    screen_prompt = (
        f"研究主题：{topic}\n\n候选论文：\n" + "\n".join(listing_lines)
        + f"\n\n任务：{criterion}。只输出 JSON 数组，"
        '格式：[{"n": 编号, "match": true/false, '
        '"reason": "一句话依据（引自摘要）"'
        + (', "datasets": ["数据集名"]' if mode == "dataset" else "")
        + "]\n每篇都必须输出一条。"
    )
    fallback = False
    judgments: list[dict[str, Any]] = []
    try:
        message = await chat_complete(
            [
                {"role": "system", "content": "你是学术文献筛选助手，只输出 JSON，不输出解释。"},
                {"role": "user", "content": screen_prompt},
            ],
            max_tokens=SCREEN_MAX_TOKENS,
            temperature=0.0,
            timeout_s=SCREEN_TIMEOUT_S,
        )
        judgments = _parse_screen_result(
            str(message.get("content") or ""), len(candidates)
        )
        if not judgments:
            fallback = True
    except (AgentLLMError, Exception) as exc:  # noqa: BLE001 —— 筛选失败必须可回退
        logger.warning("deep research screening failed, fallback to year order: %s", exc)
        fallback = True
    stats["judged"] = len(judgments)

    by_n = {j["n"]: j for j in judgments if j.get("match")}
    if fallback or not by_n:
        # 回退：按年份取前 N（LLM 不可用时的保底，无匹配理由）
        ranked = sorted(
            candidates, key=_year_key, reverse=True
        )[:limit]
        selected = [
            {"paper": paper, "reason": "", "datasets": []} for paper in ranked
        ]
        stats["matched"] = len(selected)
    else:
        matched = []
        for paper, idx in zip(candidates, range(1, len(candidates) + 1), strict=True):
            judgment = by_n.get(idx)
            if judgment:
                matched.append(
                    {"paper": paper, "reason": judgment["reason"], "datasets": judgment["datasets"]}
                )
        # 命中的排前（年内新者优先），截取 limit
        matched.sort(key=lambda item: _year_key(item["paper"]), reverse=True)
        selected = matched[:limit]
        stats["matched"] = len(selected)

    return {
        "selected": selected,
        "stats": stats,
        "fallback": fallback,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


# ---------------------------------------------------------------------------
# 证据压缩与上下文构造
# ---------------------------------------------------------------------------


def _year_key(paper: dict[str, Any]) -> int:
    try:
        return int(paper.get("year") or 0)
    except (TypeError, ValueError):
        return 0


def compress_evidence(
    local_items: list[Any],
    web_papers: list[dict[str, Any]],
    general_results: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """去重、限量、构造与引用编号严格对齐的上下文文本。"""
    blocks: list[str] = []
    citations: list[dict[str, Any]] = []
    total_chars = 0

    # 本地：同一文档最多 2 个 chunk，最多 8 篇；Wiki 最多 3 页
    seen_docs: dict[str, int] = {}
    seen_wiki: set[str] = set()
    for item in local_items:
        if total_chars >= MAX_EVIDENCE_CHARS:
            break
        if isinstance(item, DocumentChunk):
            doc_id = str(item.document_id)
            if seen_docs.get(doc_id, 0) >= MAX_LOCAL_CHUNKS_PER_DOC:
                continue
            if len(seen_docs) >= MAX_LOCAL_DOCS and doc_id not in seen_docs:
                continue
            content = str(item.content or "").strip()
            if not content:
                continue
            seen_docs[doc_id] = seen_docs.get(doc_id, 0) + 1
            number = len(citations) + 1
            meta = item.chunk_metadata or {}
            title = str(meta.get("doc_title") or "未知文献")
            blocks.append(f"[{number}] 本地文献《{title}》：{content[:1600]}")
            citations.append(
                {
                    "number": number,
                    "type": "local",
                    "evidence_level": "full_text",
                    "title": title,
                    "document_id": doc_id,
                }
            )
            total_chars += len(blocks[-1])
        elif isinstance(item, WikiPage):
            slug = str(item.slug or "")
            if slug in seen_wiki or len(seen_wiki) >= MAX_WIKI_PAGES:
                continue
            content = str(item.content or "").strip()
            if not content:
                continue
            seen_wiki.add(slug)
            number = len(citations) + 1
            title = str(item.title or slug)
            blocks.append(f"[{number}] 实验室 Wiki《{title}》：{content[:1200]}")
            citations.append(
                {
                    "number": number,
                    "type": "wiki",
                    "evidence_level": "curated_summary",
                    "title": title,
                }
            )
            total_chars += len(blocks[-1])

    # 公开论文：按 url/标题去重；有摘要的优先进证据，无摘要的保留少量题录信息
    seen_papers: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for paper in web_papers:
        title = str(paper.get("title") or "").strip()
        key = str(paper.get("url") or paper.get("title") or "").strip().lower()
        if not title or not key or key in seen_papers:
            continue
        seen_papers.add(key)
        candidates.append(paper)
    abstract_papers = sorted(
        [p for p in candidates if str(p.get("abstract") or "").strip()],
        key=_year_key,
        reverse=True,  # 新论文优先占证据名额
    )[:MAX_PAPERS_WITH_ABSTRACT]
    metadata_papers = sorted(
        [p for p in candidates if not str(p.get("abstract") or "").strip()],
        key=_year_key,
        reverse=True,
    )[:MAX_PAPERS_METADATA_ONLY]

    papers_added = 0
    for paper in abstract_papers:
        if total_chars >= MAX_EVIDENCE_CHARS:
            break
        number = len(citations) + 1
        title = str(paper.get("title") or "未命名论文")
        year = paper.get("year") or "—"
        venue = paper.get("venue") or ""
        abstract = str(paper.get("abstract") or "").strip()
        reason = str(paper.get("match_reason") or "").strip()
        header = f"[{number}] 公开论文《{title}》（{year} {venue}）"
        if reason:
            header += f"【筛选依据：{reason}】"
        blocks.append(f"{header}：{abstract[:1200]}")
        citations.append(
            {
                "number": number,
                "type": "web",
                "evidence_level": "abstract",
                "title": title,
                "url": paper.get("url"),
                "match_reason": reason or None,
                "datasets": paper.get("datasets") or [],
            }
        )
        total_chars += len(blocks[-1])
        papers_added += 1

    metadata_added = 0
    for paper in metadata_papers:
        if total_chars >= MAX_EVIDENCE_CHARS:
            break
        number = len(citations) + 1
        title = str(paper.get("title") or "未命名论文")
        year = paper.get("year") or "—"
        venue = paper.get("venue") or ""
        blocks.append(f"[{number}] 公开论文《{title}》（{year} {venue}）：仅题录信息，无摘要。")
        citations.append(
            {
                "number": number,
                "type": "web",
                "evidence_level": "metadata",
                "title": title,
                "url": paper.get("url"),
            }
        )
        total_chars += len(blocks[-1])
        metadata_added += 1

    # 通用网页资料（SearXNG 等）：学术源不可用时的主要联网兜底
    seen_pages: set[str] = set()
    pages_added = 0
    for item in general_results or []:
        if pages_added >= MAX_WEB_PAGES or total_chars >= MAX_EVIDENCE_CHARS:
            break
        title = str(item.get("title") or "").strip()
        snippet = str(item.get("snippet") or item.get("content") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title or not (snippet or url):
            continue
        key = (url or title).lower()
        if key in seen_pages:
            continue
        seen_pages.add(key)
        number = len(citations) + 1
        blocks.append(f"[{number}] 网络资料《{title}》：{snippet[:800]}")
        citations.append(
            {
                "number": number,
                "type": "web_page",
                "evidence_level": "webpage",
                "title": title,
                "url": url,
            }
        )
        total_chars += len(blocks[-1])
        pages_added += 1

    return {
        "context_text": "\n\n".join(blocks),
        "citations": citations,
        "stats": {
            "local_documents": len(seen_docs),
            "wiki_pages": len(seen_wiki),
            "public_abstracts": papers_added,
            "public_metadata_only": metadata_added,
            "web_pages": pages_added,
            "chars": total_chars,
        },
    }


# ---------------------------------------------------------------------------
# 流式撰写
# ---------------------------------------------------------------------------


async def stream_report(
    topic: str,
    context_text: str,
    *,
    mode: str = "survey",
    stop_signal: StopSignal | None = None,
) -> AsyncGenerator[str, None]:
    """流式撰写综述；token 由调用方直接下发 SSE。"""
    settings = get_settings()
    mode_instruction = (
        "\n\n输出补充要求：除综述正文外，请额外输出「数据集与基准清单」章节，"
        "用 Markdown 表格列出：数据集名称、出处论文编号、任务类型与规模（如证据未提及则写—）。"
        if mode == "dataset"
        else ""
    )
    payload = {
        "model": settings.llm_model,
        "messages": [
            {"role": "system", "content": REPORT_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"研究主题：{topic}\n\n证据资料：\n{context_text}"
                    + mode_instruction
                ),
            },
        ],
        "max_tokens": REPORT_MAX_TOKENS,
        "temperature": 0.3,
        "stream": True,
        # 推理型模型在长证据上下文下会把输出预算耗在 reasoning_content，
        # 导致正文为空；与主问答链路保持同样的推理强度控制。
        "reasoning_effort": settings.rag_reasoning_effort,
    }
    async for token in _stream_llm_with_retry(payload, stop_signal):
        yield token


def build_fallback_report(
    citations: list[dict[str, Any]],
    *,
    reason: str,
) -> str:
    """撰写失败时的降级产出：说明 + 证据清单。"""
    lines = [
        f"> {reason}",
        "",
        "以下是本次已完成的检索结果，请基于原文进一步阅读：",
    ]
    for citation in citations[:20]:
        if citation["type"] == "web":
            lines.append(
                f"- [公开论文] {citation['title']} {citation.get('url') or ''}".rstrip()
            )
        else:
            label = "本地文献" if citation["type"] == "local" else "Wiki"
            lines.append(f"- [{label}] {citation['title']}")
    return "\n".join(lines)
