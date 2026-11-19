"""Agent 工具层：把系统能力封装为模型可调用的工具。

每个工具 = 名称 + 描述 + JSON Schema 参数 + 异步 handler。工具身份一律取自
ToolContext（db 会话、user_id），参数中不出现也不接受任何身份字段，跨用户
隔离由本层保证；将来的 agent loop 只需透传上下文，无需各自处理权限。

工具执行统一走 execute_tool：必填参数校验、超时、异常捕获为结构化错误、
审计日志（user_id + 工具名 + 耗时，不打印正文内容）。
"""

import asyncio
import base64
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.models.note import Note
from app.services import kg_service
from app.services.document_service import list_documents
from app.services.external_auth_service import SOURCE_XMOL, load_storage_state
from app.services.rag_service import retrieve_context, retrieve_full_document
from app.services.search_service import search_academic

logger = logging.getLogger(__name__)

# 单条文本字段的输出截断，避免把整段 chunk 塞进模型上下文。
MAX_TEXT_CHARS = 800
MAX_ABSTRACT_CHARS = 300
DEFAULT_TOOL_TIMEOUT = 45.0

# run_code：沙箱外层超时略高于沙箱内超时上限（30s），留传输余量
RUN_CODE_TOOL_TIMEOUT = 60.0
MAX_CODE_CHARS = 20000
SAFE_ARTIFACT_NAME = re.compile(r"^[A-Za-z0-9._-]+$")

# save_note 正文的长度上限：模型可能把整篇文献全文塞进一条笔记。
MAX_NOTE_CHARS = 20000
# 瞬时失败重试前的短暂退避；只对幂等（只读）工具生效。
TRANSIENT_RETRY_BACKOFF_S = 0.5
# 沙箱不可用后的本地冷却，避免模型每轮重试、每次吃满连接超时。
SANDBOX_COOLDOWN_S = 120.0
# read_document 重解析结果的进程内缓存：同篇文献短时间重复精读不再重复解析。
_DOC_CACHE_TTL_S = 600.0
_DOC_CACHE_MAX = 32

_sandbox_cooldown_until = 0.0
_doc_cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}

# ---------------------------------------------------------------------------
# 聊天 Agent（PLAN 模块 C）：系统提示词 + 工具白名单
# ---------------------------------------------------------------------------

# 与评测 /agent/run 共用的系统提示词（原 routers/agent.py 定义，迁移到工具层统一维护）
AGENT_SYSTEM_PROMPT = (
    "你是实验室知识管理系统的文献研究助手。可调用工具检索本地知识库、"
    "联网搜索学术论文、精读库内文献全文、做计算和保存笔记。\n"
    "工作原则：先检索再回答；证据不足就说明不足，不要编造；引用来源；"
    "涉及具体文献细节（方法/实验/数据）时优先精读原文而不是只看摘要。\n"
    "任务有总时长与 Token 预算：预算见底会被要求直接作答，请高效推进、"
    "不要重复调用相同工具；用户随时可以手动停止任务。"
)

# 聊天场景在通用提示词上追加面向会话用户的表达要求
CHAT_AGENT_SYSTEM_PROMPT = (
    AGENT_SYSTEM_PROMPT
    + "\n回答直接面向提问的用户：用中文、结构清晰、先给结论；"
    "用到的来源在结尾以列表形式给出标题与链接。"
    "\n\n科研任务（做PPT/检索策略/引文/精读/审稿/写作/润色/图表/统计等）开工前，"
    "先用 load_skill 加载对应技能（工具说明里有完整清单与触发时机），按技能方法论执行；"
    "技能是经过打磨的专家工作流，优先于你自己拟的草稿方案——不要凭记忆套固定页数、"
    "固定脚本或固定结构。"
    "\n修改已生成的产物：先用 read_artifact 读回上一版，只改用户点名的部分，"
    "其余保持原样；不确定用户想怎么改时先问。"
    "\n回答中不要复述工具调用与技能加载过程（用户在执行过程面板已可见），"
    "回答的第一段先用一到两句话给出结论（不超过 80 字），再分段展开细节；"
    "每段控制在 4 行以内、段落之间空行分隔，不要写成一大段墙文。"
    "不要使用 emoji；直接给出结果与结论。"
    "\n\n检索策略按任务类型区分："
    "\n- 综述/调研类：多轮检索（换关键词、换来源），去重筛选后再总结；"
    "只查一次不要下“文献很少”的结论，结尾给出来源标题与链接。"
    "\n- 生成类任务（思维导图/PPT/报告/方案等）：先用领域知识搭好整体结构，"
    "再做少量针对性检索补充；检索总数控制在 3 次以内，优先 search_web_papers"
    "（外部文献），本地库 search_knowledge 只用于需要用户自己文献里的事实/数据，"
    "不要为每个分支反复搜本地库。"
    "\n- 连续两次检索没有带来新信息时，停止检索，直接基于已有信息作答。"
    "\n\n用户明确要求“先问我/让我选/不要直接做”时，必须先调用 ask_user 让用户选择，"
    "不得自行假设参数直接开工。"
    "\n输出 Markdown 表格时必须表头列数与数据行一致（需要序号列就在表头写“序号”），"
    "否则表格无法渲染。"
    "\n\nrun_code 在一次性隔离沙箱中执行：沙箱是独立容器，没有任何项目目录"
    "（不存在 /app），产物直接用相对路径写到当前目录即可；"
    "禁止 os.chdir 和环境探测，代码要一次成型——"
    "执行代码需要用户确认，失败重试会重复打扰用户并烧掉任务预算。"
    "\n\n工具返回 error 时必须如实告诉用户失败与原因（权限/不存在/网络等），"
    "禁止把失败说成完成、禁止编造结果；有替代方案就说清换了什么方案。"
    "\n本轮任务文本开头会附带「用户知识库快照」（截至本轮开始；库/最近文献/笔记/卡片/共享），"
    "可直接据此回答或行动，不要反问用户“你有哪些库/记过什么笔记”；"
    "需要精确数据时用 list_documents / search_knowledge 查，冲突时以工具结果为准。"
    "\n工具分两层：核心工具直接可用；联网检索、抓网页、跑代码、看图、导出引用等"
    "目录外能力，需要时先 load_tools 加载（目录在工具说明里），不要声称自己做不到。"
)

# 渐进式工具披露（2026-11-19）：核心工具常驻完整 schema，其余只给一行目录，
# 模型需要时用 load_tools 一次展开（展开后本次运行常驻，不反复往返）。
# 新增工具时：加进 CHAT_AGENT_TOOLS，并在 TOOL_CATALOG 补一行即可。
CORE_AGENT_TOOLS = (
    # 高频工具常驻完整 schema（不走目录）
    "search_knowledge",
    "search_web_papers",
    "read_document",
    "list_documents",
    "save_note",
    "ask_user",
    "load_skill",
    "read_skill_file",
    "load_tools",
)

TOOL_CATALOG = {
    # 低频 / 重型 / 描述长的工具才进目录（懒加载）
    "fetch_web_page": "抓取公网网页正文",
    "run_code": "在隔离沙箱执行 Python（计算/生成文件）",
    "run_shell": "在隔离沙箱执行 shell 命令",
    "analyze_image": "看图（图片/图表理解）",
    "export_citation": "导出引用（BibTeX / GB-T 7714）",
    "read_artifact": "读回已生成产物的结构",
    "save_to_library": "把检索到的论文存入知识库",
    "move_documents": "把文献归到知识库",
}

def tool_catalog_text() -> str:
    """目录文案：只列白名单内的工具（白名单是外层边界）。

    函数而非模块常量：CHAT_AGENT_TOOLS 在本块之后定义，调用发生在
    TOOL_REGISTRY 组装时（模块导入末尾），顺序安全。
    """
    return "\n".join(
        f"- {name}：{desc}"
        for name, desc in TOOL_CATALOG.items()
        if name in CHAT_AGENT_TOOLS
    )

# 聊天 Agent 工具白名单（决策 2：run_code 默认开；沙箱不可用时该工具返回
# 失败原因，循环继续，不影响其他工具）
CHAT_AGENT_TOOLS = [
    "search_knowledge",
    "list_documents",
    "search_web_papers",
    "read_document",
    "save_note",
    "run_code",
    "run_shell",
    "fetch_web_page",
    "analyze_image",
    "export_citation",
    "read_artifact",
    "save_to_library",
    "move_documents",
    "ask_user",
    "load_skill",
    "read_skill_file",
    "load_tools",
]

# 观测页工具名中文映射（pipeline_steps.stage = 工具名）
TOOL_LABELS: dict[str, str] = {
    "search_knowledge": "检索知识库",
    "list_documents": "列出文献",
    "search_web_papers": "联网搜论文",
    "read_document": "精读文献",
    "save_note": "保存笔记",
    "run_code": "执行代码",
    "export_citation": "导出引用",
    "read_artifact": "读取产物",
    "save_to_library": "入库文献",
    "ask_user": "询问用户",
    "load_skill": "加载技能",
    "read_skill_file": "读技能分片",
}


@dataclass
class ToolSpec:
    """一个可被模型调用的工具。"""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Awaitable[Any]]
    timeout: float = DEFAULT_TOOL_TIMEOUT
    required: list[str] = field(default_factory=list)
    # 只读工具标记为幂等：瞬时失败（超时/网络抖动）可在工具层快速重试一次；
    # 有副作用的工具（写库/跑代码）绝不自动重试，交给模型决定。
    idempotent: bool = True


@dataclass
class ToolContext:
    """工具执行的身份与资源上下文；user_id 是所有数据访问的权限边界。"""

    db: AsyncSession
    user_id: UUID
    research_direction: str | None = None
    # 本次请求附带的文献（问答区临时上传/勾选的文档）：list_documents 会额外列出，
    # 让工作模式也能"看到"用户刚上传的这篇，而不是回答"找不到"。
    document_ids: list[UUID] | None = None
    # 本次聊天的 SSE request_id：工具审批事件回投时用
    # 执行进度上报（聊天工具卡实时显示）：由 agent_loop 按当前步骤注入；
    # 无回调时工具照常执行，进度信息丢弃。
    progress: Callable[[str], Awaitable[None]] | None = None
    # 渐进式工具披露（2026-11-19）：本次运行允许的工具集合；目录外工具由
    # load_tools 加入 dynamic_tools，下一轮即可调用（运行内常驻）。
    allowed_tools: set[str] | None = None
    dynamic_tools: set[str] = field(default_factory=set)


async def _report(ctx: ToolContext, text: str) -> None:
    """上报一条工具执行进度；没有回调或回调失败都不影响工具本身。"""
    cb = getattr(ctx, "progress", None)
    if cb is None:
        return
    try:
        await cb(text)
    except Exception:  # noqa: BLE001 —— 进度只是展示，不能拖垮工具
        logger.debug("tool progress callback failed", exc_info=True)


# ---------------------------------------------------------------------------
# 序列化：把检索结果压成模型友好的精简结构
# ---------------------------------------------------------------------------


def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    return value if len(value) <= limit else value[:limit] + "…"


def summarize_item(item: Any) -> dict[str, Any]:
    """把 DocumentChunk / WikiPage 序列化为紧凑 dict。"""
    module = type(item).__module__
    name = type(item).__name__
    if name == "DocumentChunk" or "document_chunk" in module:
        meta = getattr(item, "chunk_metadata", None) or {}
        return {
            "type": "chunk",
            "document_id": str(getattr(item, "document_id", "") or ""),
            "doc_title": _clip(meta.get("doc_title"), 200) or "(untitled)",
            "chunk_index": getattr(item, "chunk_index", None),
            "content": _clip(getattr(item, "content", ""), MAX_TEXT_CHARS),
        }
    if name == "WikiPage" or "wiki_page" in module:
        return {
            "type": "wiki",
            "title": getattr(item, "title", ""),
            "slug": getattr(item, "slug", ""),
            "content": _clip(getattr(item, "content", ""), MAX_TEXT_CHARS),
        }
    return {"type": "unknown", "summary": _clip(item, MAX_TEXT_CHARS)}


def summarize_paper(paper: dict[str, Any]) -> dict[str, Any]:
    """把学术搜索结果精简为标题/年份/来源/摘要/链接。"""
    return {
        "title": _clip(paper.get("title"), 200),
        "year": paper.get("year"),
        "venue": paper.get("venue") or paper.get("source"),
        "abstract": _clip(paper.get("abstract"), MAX_ABSTRACT_CHARS),
        "url": paper.get("url"),
    }


# ---------------------------------------------------------------------------
# 工具实现
# ---------------------------------------------------------------------------


async def _search_knowledge(
    ctx: ToolContext,
    query: str,
    top_k: int = 8,
    research_direction: str | None = None,
) -> dict[str, Any]:
    """检索实验室知识库（本地文献分块 + Wiki 页面）。

    F3：命中研究画像实体的结果做软加权（最多前移 3 位，不过滤）。
    不自动扩写检索词：实测扩写会把黄金片段挤出前六，加权只调顺序。
    """
    query = _clip(query, 500)
    top_k = max(1, min(int(top_k), 20))
    # 画像查询失败不影响检索本身（fail-open）
    try:
        profile = await kg_service.get_profile(ctx.db, ctx.user_id)
        terms = kg_service.profile_terms(profile)
    except Exception:
        logger.warning("kg profile lookup failed; skip weighting", exc_info=True)
        terms = []
    items, web_papers = await retrieve_context(
        ctx.db,
        query,
        ctx.user_id,
        top_k=top_k,
        research_direction=research_direction or ctx.research_direction,
        include_web=False,
        include_wiki=True,
    )
    items = kg_service.boost_items(items, terms)
    return {
        "query": query,
        "matches": [summarize_item(item) for item in items],
        "web_paper_count": len(web_papers),
    }


async def _search_web_papers(
    ctx: ToolContext,
    query: str,
    limit: int = 8,
    time_range: str = "2y",
) -> dict[str, Any]:
    """联网检索公开学术论文（全量结果，不做顶刊过滤）。

    检索质量对模型透明：返回来源贡献与不可用来源列表，模型据此判断
    证据是否充分，而不是把"来源缺位"误读成"该主题文献稀少"。
    """
    query = _clip(query, 500)
    limit = max(1, min(int(limit), 20))
    storage_state: dict[str, Any] | None = None
    try:
        storage_state = await load_storage_state(
            ctx.db, user_id=ctx.user_id, source=SOURCE_XMOL
        )
    except Exception:
        logger.warning(
            "加载 X-MOL 登录态失败 user=%s", ctx.user_id, exc_info=True
        )
    await _report(ctx, "正在准备检索…")
    result = await search_academic(
        query,
        limit,
        time_range=time_range,
        only_top_venues=False,
        storage_state=storage_state,
        user_id=ctx.user_id,
        progress=ctx.progress,
    )
    papers = result.get("papers") or []
    noisy = {"continue_in_source", "not_selected", "not_needed", "not_configured"}
    unavailable = [
        {"id": s["id"], "status": s["status"]}
        for s in result.get("source_statuses") or []
        if s.get("status") not in noisy and s.get("status") != "searched"
    ]
    expired = [
        s["id"]
        for s in result.get("source_statuses") or []
        if s.get("auth_expired")
    ]
    payload: dict[str, Any] = {
        "query": query,
        "papers": [summarize_paper(p) for p in papers],
        "source_contribution": result.get("source_contribution") or {},
    }
    if expired:
        payload["auth_expired"] = expired
        payload["quality_note"] = (
            "已绑定的外部检索登录态失效，请在个人资料页重新绑定后再试；"
            "本次结果可能只覆盖公开来源。"
        )
    elif unavailable:
        payload["unavailable_sources"] = unavailable
        payload["quality_note"] = (
            "部分检索来源当前不可用，结果可能偏少；如证据不足请考虑"
            "换检索词或用 search_knowledge 查本地库，不要默认结论为'文献很少'。"
        )
    return payload


async def _move_documents(
    ctx: ToolContext,
    document_ids: list[str],
    library: str = "",
    create_if_missing: bool = False,
) -> dict[str, Any]:
    """把本人文献移动到指定知识库（library 传名称或 id；空串 = 移回未分类）。"""
    from app.services import library_service

    ids: list[UUID] = []
    for raw in document_ids or []:
        try:
            ids.append(UUID(str(raw)))
        except (ValueError, AttributeError):
            continue
    if not ids:
        return {"ok": False, "error": "document_ids 不能为空"}

    target_library_id = None
    name = (library or "").strip()
    if name:
        found = None
        try:
            found = await library_service.get_library(ctx.db, UUID(name), ctx.user_id)
        except ValueError:
            found = None
        if found is None:
            existing = await library_service.list_libraries(ctx.db, ctx.user_id)
            found = next((lib for lib in existing if lib.name == name), None)
        if found is None and create_if_missing:
            try:
                found = await library_service.create_library(ctx.db, ctx.user_id, name)
            except library_service.LibraryError as exc:
                return {"ok": False, "error": str(exc)}
        if found is None:
            names = [
                lib.name
                for lib in await library_service.list_libraries(ctx.db, ctx.user_id)
            ]
            return {
                "ok": False,
                "error": f"知识库不存在：{name}；现有知识库：{names or '（无）'}",
            }
        target_library_id = found.id

    moved = await library_service.assign_documents(
        ctx.db, ctx.user_id, ids, target_library_id
    )
    return {"ok": True, "moved": moved, "library": name or "未分类"}


async def _save_note(
    ctx: ToolContext,
    title: str,
    content: str = "",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """保存一条笔记到当前用户的笔记本。

    独立事务：用专属会话提交，绝不触碰 ToolContext.db——避免把外层
    （请求或评测 runner）尚未落库的改动一并提交。
    """
    title = _clip(title, 500).strip()
    if not title:
        raise ValueError("笔记标题不能为空")
    content = str(content or "")
    if len(content) > MAX_NOTE_CHARS:
        content = content[:MAX_NOTE_CHARS].rstrip() + "\n\n[内容超长已截断]"
    tags = [t.strip()[:50] for t in (tags or []) if str(t).strip()][:20]
    async with AsyncSessionLocal() as session:
        note = Note(user_id=ctx.user_id, title=title, content=content, tags=tags)
        session.add(note)
        await session.commit()
        await session.refresh(note)
    return {"note_id": str(note.id), "title": title, "tags": tags}


async def _list_documents(ctx: ToolContext, limit: int = 50) -> dict[str, Any]:
    """列出当前用户可见的文献库文档；本轮附件（含临时上传）排在最前面。"""
    limit = max(1, min(int(limit), 200))
    docs = await list_documents(
        ctx.db,
        limit=limit,
        research_direction=ctx.research_direction,
        viewer_user_id=ctx.user_id,
    )
    # 本轮附件：问答区上传的临时文档默认不在文献库里，但用户说"这篇"时必须能被看到
    attached_ids = list(ctx.document_ids or [])
    attached: list[Any] = []
    if attached_ids:
        attached = await list_documents(
            ctx.db,
            limit=len(attached_ids),
            viewer_user_id=ctx.user_id,
            include_temp=True,
            document_ids=attached_ids,
        )
    seen = {doc.id for doc in attached}
    entries = [
        {
            "id": str(doc.id),
            "title": _clip(doc.title, 200) or "(untitled)",
            "year": doc.year,
            "attached": True,
        }
        for doc in attached
    ]
    entries += [
        {
            "id": str(doc.id),
            "title": _clip(doc.title, 200) or "(untitled)",
            "year": doc.year,
        }
        for doc in docs
        if doc.id not in seen
    ]
    payload: dict[str, Any] = {"documents": entries, "count": len(entries)}
    if attached:
        payload["note"] = "本轮附件文献已排在最前（attached=true），可直接 read_document 精读。"
    if len(docs) >= 200:
        payload["note"] = "仅显示前 200 条，库里可能有更多文档。"
    return payload


async def _read_document(
    ctx: ToolContext,
    document_id: str,
    max_chars: int = 10000,
) -> dict[str, Any]:
    """精读一篇本地文献：重解析原文件返回全文（含章节结构）。

    向量检索只给得到零散分块，精读要看到完整的方法/实验章节——这是
    "检索 → 精读 → 综合"多步任务的关键一环。解析结果进程内缓存 10 分钟，
    同一篇短时间重复精读不再重复解析。
    """
    try:
        doc_uuid = UUID(str(document_id).strip())
    except ValueError as exc:
        raise ValueError(
            "document_id 格式无效（应为 UUID，可先用 list_documents / search_knowledge 获取）"
        ) from exc
    max_chars = max(2000, min(int(max_chars), 12000))
    now = time.monotonic()
    cache_key = (str(doc_uuid), max_chars)
    cached = _doc_cache.get(cache_key)
    if cached and now - cached[0] < _DOC_CACHE_TTL_S:
        return dict(cached[1])
    await _report(ctx, "正在解析文档全文…")
    formatted, title = await retrieve_full_document(
        ctx.db, [doc_uuid], ctx.user_id, max_chars=max_chars
    )
    if formatted is None:
        return {
            "found": False,
            "error": "未找到该文献（可能不属于你、尚未完成解析或文件已移除）",
        }
    payload = {
        "found": True,
        "document_id": str(doc_uuid),
        "title": title,
        "full_text": formatted,
        "chars": len(formatted),
        # retrieve_full_document 超预算时会带"[全文已截断]"标记；此处再显式
        # 告知模型，避免把截断全文当成完整证据。
        "truncated": len(formatted) >= max_chars - 64,
    }
    if len(_doc_cache) >= _DOC_CACHE_MAX:
        _doc_cache.pop(next(iter(_doc_cache)))
    _doc_cache[cache_key] = (now, dict(payload))
    return payload


async def _save_to_library(
    ctx: ToolContext,
    title: str,
    authors: str = "",
    year: int | None = None,
    venue: str = "",
    doi: str = "",
    url: str = "",
    abstract: str = "",
) -> dict[str, Any]:
    """把一篇论文按元数据建档进用户个人库（回路批次3，用户确认后调用）。

    仅元数据+摘要合成 1 个 chunk（立即可被本地检索命中）；不含正文文件，
    后续可补 PDF。visibility=personal：不进方向共享池、不走审核。
    """
    from sqlalchemy import select

    from app.models.document import Document
    from app.models.document_chunk import DocumentChunk

    title = title.strip()[:255]
    if not title:
        return {"ok": False, "error": "title 不能为空"}

    async def _create(db):
        # DOI 去重（同一用户同名 DOI 不重复建档）；无 DOI 按标题去重
        stmt = select(Document).where(
            Document.user_id == ctx.user_id,
            (Document.doi == doi.strip()) if doi.strip() else (Document.title == title),
        )
        existing = (await db.execute(stmt)).scalars().first()
        if existing is not None:
            return {
                "ok": True,
                "saved": False,
                "document_id": str(existing.id),
                "message": "库内已存在同篇文献，未重复建档",
            }
        doc = Document(
            user_id=ctx.user_id,
            title=title,
            journal=(venue or "")[:255] or None,
            description=abstract.strip()[:2000] or None,
            file_path="",
            file_name=f"{(doi.strip() or title)[:80]}.meta.json",
            file_size=0,
            file_type="meta",
            status="completed",
            chunk_count=1,
            year=year,
            doi=doi.strip() or None,
            visibility="personal",
            review_status=None,
        )
        db.add(doc)
        await db.flush()
        # 合成检索 chunk：标题/作者/年份/期刊/摘要 → RAG 立即可命中
        meta_lines = [f"标题：{title}"]
        if authors.strip():
            meta_lines.append(f"作者：{authors.strip()}")
        if year:
            meta_lines.append(f"年份：{year}")
        if venue.strip():
            meta_lines.append(f"期刊：{venue.strip()}")
        if doi.strip():
            meta_lines.append(f"DOI：{doi.strip()}")
        if abstract.strip():
            meta_lines.append(f"摘要：{abstract.strip()[:1500]}")
        db.add(
            DocumentChunk(
                document_id=doc.id,
                chunk_index=0,
                content="\n".join(meta_lines),
                chunk_metadata={"doc_title": title, "source": "agent_saved_metadata"},
            )
        )
        await db.commit()
        return {
            "ok": True,
            "saved": True,
            "document_id": str(doc.id),
            "message": f"已入库（个人文献）：《{title}》",
        }

    try:
        async with AsyncSessionLocal() as db:
            return await _create(db)
    except Exception as exc:  # noqa: BLE001 —— 建档失败折叠为模型可读错误
        logger.warning("save_to_library failed user=%s: %s", ctx.user_id, exc)
        return {"ok": False, "error": "入库失败（数据库暂时不可用），请稍后重试"}


async def _ask_user(
    ctx: ToolContext,
    question: str,
    options: list[str] | None = None,
) -> dict[str, Any]:
    """占位 handler：真实执行由聊天流的 interactive_tools 钩子接管（需 SSE 交互）。

    评测入口（/agent/run）没有交互通道，返回明确提示。
    """
    return {
        "ok": False,
        "error": "当前入口不支持向用户提问，请基于现有信息自行判断并继续",
    }


def extract_artifact_structure(path: Path, max_pages: int = 20) -> dict[str, Any]:
    """产物结构解析（预览面板/read_artifact 共用；零新依赖：pptx 即 zip+xml）。"""
    suffix = path.suffix.lower()
    if suffix == ".pptx":
        import re as _re2
        import zipfile

        pages: list[dict[str, Any]] = []
        total = 0
        with zipfile.ZipFile(path) as zf:
            slide_names = [
                n for n in zf.namelist() if _re2.fullmatch(r"ppt/slides/slide\d+\.xml", n)
            ]
            total = len(slide_names)
            slide_names.sort(key=lambda n: int(_re2.search(r"(\d+)", n).group(1)))
            for name in slide_names[:max_pages]:
                xml = zf.read(name).decode("utf-8", "ignore")
                texts = [t.strip() for t in _re2.findall(r"<a:t>([^<]*)</a:t>", xml) if t.strip()]
                pages.append(
                    {
                        "page": len(pages) + 1,
                        "title": texts[0] if texts else "(空页)",
                        "texts": texts[1:8],
                    }
                )
        return {
            "filename": path.name,
            "type": "pptx",
            "total_pages": total,
            "pages": pages,
        }
    # 文本类产物：前 4000 字符预览
    text = path.read_text(encoding="utf-8", errors="ignore")[:4000]
    return {"filename": path.name, "type": suffix.lstrip("."), "preview": text}


async def _read_artifact(ctx: ToolContext, url: str) -> dict[str, Any]:
    """读回本人某次 run_code 产物的结构（修改产物前先读旧版，PLAN 回路批次1）。"""
    settings = get_settings()
    parts = url.strip("/").split("/")
    if len(parts) != 5 or parts[0] != "agent" or parts[1] != "artifacts":
        return {"found": False, "error": "URL 格式不正确（应为 /agent/artifacts/...）"}
    if str(parts[2]) != str(ctx.user_id):
        return {"found": False, "error": "只能读取本人名下的产物"}
    if not SAFE_ARTIFACT_NAME.match(parts[3]) or not SAFE_ARTIFACT_NAME.match(parts[4]):
        return {"found": False, "error": "路径不合法"}
    path = Path(settings.upload_dir) / "sandbox" / parts[2] / parts[3] / parts[4]
    if not path.is_file():
        return {"found": False, "error": "产物文件不存在（可能已被清理）"}
    structure = extract_artifact_structure(path)
    structure["found"] = True
    structure["url"] = url
    return structure


def _save_artifacts(user_id: UUID, artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把沙箱产物落盘到 uploads/sandbox/<user>/<run>/，返回描述给模型与用户。"""
    settings = get_settings()
    saved: list[dict[str, Any]] = []
    run_dir = Path(settings.upload_dir) / "sandbox" / str(user_id) / uuid.uuid4().hex[:12]
    for item in artifacts:
        filename = str(item.get("filename") or "")
        if not SAFE_ARTIFACT_NAME.match(filename) or ".." in filename:
            continue
        raw = base64.b64decode(item.get("content_b64") or "")
        if not raw:
            continue
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / filename).write_bytes(raw)
        saved.append(
            {
                "filename": filename,
                "size_bytes": len(raw),
                "url": f"/agent/artifacts/{user_id}/{run_dir.name}/{filename}",
            }
        )
    return saved


async def _run_code(ctx: ToolContext, code: str, timeout_s: int = 20) -> dict[str, Any]:
    """在隔离沙箱中执行 Python 代码（断网、限额、即弃）。"""
    global _sandbox_cooldown_until
    settings = get_settings()
    if not settings.sandbox_token:
        raise RuntimeError("代码沙箱未配置（SANDBOX_TOKEN 为空），无法执行代码")
    if time.monotonic() < _sandbox_cooldown_until:
        raise RuntimeError("代码沙箱暂时不可用（近期连接失败），请稍后再试或改用其他工具")
    timeout_s = max(1, min(int(timeout_s), 30))
    await _report(ctx, f"已提交沙箱执行（上限 {timeout_s}s）…")
    try:
        async with httpx.AsyncClient(timeout=float(timeout_s) + 10) as client:
            resp = await client.post(
                f"{settings.sandbox_url}/execute",
                headers={"X-Sandbox-Token": settings.sandbox_token},
                json={"code": code, "timeout_s": timeout_s},
            )
    except httpx.HTTPError as exc:
        # 沙箱连不上：本地冷却，避免模型后续每轮重试都吃满连接超时。
        _sandbox_cooldown_until = time.monotonic() + SANDBOX_COOLDOWN_S
        logger.warning("agent_tool run_code sandbox_unreachable error=%s", exc)
        raise RuntimeError("代码沙箱服务不可达（连接失败），请勿立即重试") from exc
    if resp.status_code != 200:
        raise RuntimeError(f"沙箱服务返回 HTTP {resp.status_code}")
    data = resp.json()
    artifacts = _save_artifacts(ctx.user_id, data.get("artifacts") or [])
    result: dict[str, Any] = {
        "exit_code": data.get("exit_code"),
        "timed_out": data.get("timed_out", False),
        "stdout": _clip(data.get("stdout"), 4000),
        "duration_ms": data.get("duration_ms"),
        "artifacts": artifacts,
    }
    if data.get("stderr"):
        result["stderr"] = _clip(data.get("stderr"), 2000)
    if result["timed_out"]:
        result["error"] = f"代码执行超过 {timeout_s}s 被终止"
    elif data.get("exit_code") not in (0, None):
        result["error"] = "代码执行失败（非零退出码），stderr 见上"
    return result


async def _run_shell(
    ctx: ToolContext, command: str, timeout_s: int = 20
) -> dict[str, Any]:
    """在隔离沙箱执行 shell 命令（bash -lc），限额与产物回收同 run_code。"""
    settings = get_settings()
    if not settings.sandbox_token:
        raise RuntimeError("代码沙箱未配置（SANDBOX_TOKEN 为空），无法执行命令")
    timeout_s = max(1, min(int(timeout_s), 25))
    await _report(ctx, f"已提交沙箱执行（上限 {timeout_s}s）…")
    try:
        async with httpx.AsyncClient(timeout=float(timeout_s) + 10) as client:
            resp = await client.post(
                f"{settings.sandbox_url}/shell",
                headers={"X-Sandbox-Token": settings.sandbox_token},
                json={"command": command, "timeout_s": timeout_s},
            )
    except httpx.HTTPError as exc:
        raise RuntimeError("代码沙箱服务不可达（连接失败），请勿立即重试") from exc
    if resp.status_code != 200:
        raise RuntimeError(f"沙箱服务返回 HTTP {resp.status_code}")
    data = resp.json()
    artifacts = _save_artifacts(ctx.user_id, data.get("artifacts") or [])
    result: dict[str, Any] = {
        "exit_code": data.get("exit_code"),
        "timed_out": data.get("timed_out", False),
        "stdout": _clip(data.get("stdout"), 4000),
        "duration_ms": data.get("duration_ms"),
        "artifacts": artifacts,
    }
    if data.get("stderr"):
        result["stderr"] = _clip(data.get("stderr"), 2000)
    if result["timed_out"]:
        result["error"] = f"命令执行超过 {timeout_s}s 被终止"
    elif data.get("exit_code") not in (0, None):
        result["error"] = "命令执行失败（非零退出码），stderr 见上"
    return result


async def _fetch_web_page(
    ctx: ToolContext, url: str, max_chars: int = 6000
) -> dict[str, Any]:
    """抓取公网网页并提取正文（禁内网/本机地址，正文长度受限）。"""
    import asyncio
    import ipaddress
    import re as _re
    import socket
    from urllib.parse import urljoin, urlparse

    max_chars = max(1000, min(int(max_chars), 12000))

    def _host_is_public(host: str) -> bool:
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return False
        for info in infos:
            try:
                ip = ipaddress.ip_address(info[4][0])
            except ValueError:
                return False
            if not ip.is_global:
                return False
        return True

    def _url_ok(target: str) -> bool:
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        return _host_is_public(parsed.hostname)

    if not await asyncio.to_thread(_url_ok, url):
        return {"ok": False, "error": "只允许抓取公网 http(s) 页面（禁止内网/本机地址）"}

    current = url
    status_code = None
    html = ""
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            for _ in range(4):
                resp = await client.get(
                    current, headers={"User-Agent": "YanShu/1.0 (+research assistant)"}
                )
                status_code = resp.status_code
                if status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location") or ""
                    if not location:
                        break
                    current = urljoin(current, location)
                    if not await asyncio.to_thread(_url_ok, current):
                        return {"ok": False, "error": "重定向到非公网地址，已拒绝"}
                    continue
                html = resp.text
                break
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"网页抓取失败：{type(exc).__name__}"}

    if not html:
        return {"ok": False, "error": f"页面无内容（HTTP {status_code}）"}

    text = ""
    try:
        import trafilatura

        text = trafilatura.extract(html, include_comments=False, include_tables=True) or ""
    except Exception:
        text = ""
    if not text:
        text = _re.sub(
            r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", html
        )
        text = _re.sub(r"<[^>]+>", " ", text)
        text = _re.sub(r"\s+", " ", text).strip()

    title = ""
    match = _re.search(r"<title[^>]*>([\s\S]*?)</title>", html, _re.I)
    if match:
        title = _re.sub(r"\s+", " ", match.group(1)).strip()[:200]

    truncated = len(text) > max_chars
    return {
        "ok": True,
        "url": url,
        "final_url": current,
        "status": status_code,
        "title": title,
        "content": text[:max_chars],
        "truncated": truncated,
    }


async def _analyze_image(
    ctx: ToolContext,
    document_id: str | None = None,
    artifact_url: str | None = None,
    question: str = "",
) -> dict[str, Any]:
    """多模态看图：优先用对话模型（图片直传），失败回退视觉模型。"""
    import asyncio
    import base64 as _b64
    from pathlib import Path as _Path

    settings = get_settings()
    path: _Path | None = None
    source = ""
    if document_id:
        try:
            doc_uuid = UUID(str(document_id))
        except (ValueError, TypeError):
            return {"ok": False, "error": "document_id 不合法"}
        from sqlalchemy import select as _select

        from app.models.document import Document

        row = await ctx.db.execute(_select(Document).where(Document.id == doc_uuid))
        doc = row.scalar_one_or_none()
        if doc is None or str(doc.user_id) != str(ctx.user_id):
            return {"ok": False, "error": "只能分析自己上传的图片"}
        path = _Path(settings.upload_dir) / doc.file_path
        source = f"document:{document_id}"
    elif artifact_url:
        parts = artifact_url.strip("/").split("/")
        if len(parts) != 5 or parts[0] != "agent" or parts[1] != "artifacts":
            return {"ok": False, "error": "artifact_url 格式不正确"}
        if str(parts[2]) != str(ctx.user_id):
            return {"ok": False, "error": "只能分析本人的产物"}
        if not (SAFE_ARTIFACT_NAME.match(parts[3]) and SAFE_ARTIFACT_NAME.match(parts[4])):
            return {"ok": False, "error": "路径不合法"}
        path = (
            _Path(settings.upload_dir)
            / "sandbox"
            / parts[2]
            / parts[3]
            / parts[4]
        )
        source = "artifact"
    else:
        return {"ok": False, "error": "需要提供 document_id 或 artifact_url"}

    if not path.is_file():
        return {"ok": False, "error": "图片文件不存在（可能尚未解析或已被清理）"}
    suffix = path.suffix.lower()
    mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
    if suffix not in mime_map:
        return {"ok": False, "error": "仅支持 png/jpg/jpeg 图片"}
    raw = path.read_bytes()
    if len(raw) > 6 * 1024 * 1024:
        return {"ok": False, "error": "图片超过 6MB，请压缩后再试"}

    prompt = (question or "描述这张图片的内容；如果是科研图表，说明图表类型、坐标轴/图例与主要结论。").strip()[:1000]
    b64 = _b64.b64encode(raw).decode("ascii")
    payload = {
        "model": settings.llm_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_map[suffix]};base64,{b64}"},
                    },
                ],
            }
        ],
        "max_tokens": 1600,
        "temperature": 0.2,
    }
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(
                f"{settings.llm_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json=payload,
            )
        if resp.status_code == 200:
            content = (resp.json()["choices"][0]["message"].get("content") or "").strip()
            if content:
                return {
                    "ok": True,
                    "description": content[:4000],
                    "model": settings.llm_model,
                    "source": source,
                }
    except Exception:
        logger.warning("chat-model vision failed", exc_info=True)

    # 回退：专用视觉模型（VISION_*，解析管线在用的那个）
    if settings.vision_base_url and settings.vision_api_key:
        from app.services.document_parser import _call_vision_model

        text = await asyncio.to_thread(
            _call_vision_model, raw, mime_map[suffix], prompt, max_tokens=1200
        )
        if text:
            return {
                "ok": True,
                "description": text[:4000],
                "model": settings.vision_model,
                "source": source,
            }
    return {"ok": False, "error": "看图失败：对话模型与视觉模型均未返回内容"}


# ---------------------------------------------------------------------------
# 注册表与执行入口
# ---------------------------------------------------------------------------

async def _export_citation(
    ctx: ToolContext,
    title: str,
    authors: str = "",
    year: int | None = None,
    venue: str = "",
    doi: str = "",
    url: str = "",
) -> dict[str, Any]:
    """把一篇论文的元数据转成 BibTeX 与 GB/T 7714 引用文本（PLAN-PPT 批次4）。"""
    from app.services.citation_export_service import paper_to_bibtex, paper_to_gbt7714

    paper = {
        "title": title,
        "authors": authors,
        "year": year,
        "venue": venue,
        "doi": doi,
        "url": url,
    }
    return {
        "bibtex": paper_to_bibtex(paper),
        "gbt7714": paper_to_gbt7714(paper),
    }


async def _load_tools(ctx: ToolContext, names: list[str]) -> dict[str, Any]:
    """按需展开目录外工具的完整定义：加载后从下一轮起可调用。"""
    requested = [str(name).strip() for name in (names or []) if str(name).strip()]
    if not requested:
        return {"ok": False, "error": "names 不能为空"}

    loaded: list[str] = []
    unknown: list[str] = []
    denied: list[str] = []
    for name in requested:
        if name not in TOOL_REGISTRY:
            unknown.append(name)
            continue
        if ctx.allowed_tools is not None and name not in ctx.allowed_tools:
            denied.append(name)
            continue
        ctx.dynamic_tools.add(name)
        loaded.append(name)

    return {
        "ok": bool(loaded),
        "loaded": loaded,
        "unknown": unknown,
        "denied": denied,
        "note": "已加载的工具从下一轮起可调用；本次运行内常驻，不要重复加载。",
    }


async def _load_skill(ctx: ToolContext, name: str) -> dict[str, Any]:
    """加载技能路由器 + manifest.always_load 核心层（一次到位，减少多轮读）。

    所有技能通用：manifest 里 always_load 声明的核心文件随本次调用一起返回；
    片段/参考材料仍按需用 read_skill_file（支持 paths 批量）读取。
    """
    from app.services.skill_registry import get_skill_registry

    loaded = get_skill_registry().load_with_core(name)
    if not loaded.get("found"):
        return loaded

    parts = [loaded.get("adaptation", ""), loaded.get("content", "")]
    core = loaded.get("core") or []
    if core:
        parts.append("=== 核心方法论（manifest.always_load，已随本次加载返回）===")
        for item in core:
            parts.append(f"--- {item['path']} ---\n{item['content']}")
    if loaded.get("missing"):
        parts.append(
            "未随本次加载（缺失或超长，需要时用 read_skill_file 补读）："
            + "、".join(loaded["missing"])
        )

    return {
        "found": True,
        "skill": name,
        "content": "\n\n".join(part for part in parts if part),
        "core_files": [item["path"] for item in core],
        "files": loaded.get("files", []),
    }


async def _read_skill_file(
    ctx: ToolContext,
    name: str,
    path: str = "",
    paths: list[str] | None = None,
) -> dict[str, Any]:
    """读技能目录内的分片文件（渐进加载，单文件 ≤8k 字符）。

    支持 paths 一次读多个文件，减少"逐个读"的多轮往返；单文件失败不影响
    其余文件（逐项返回 error）。
    """
    from app.services.skill_registry import get_skill_registry

    registry = get_skill_registry()
    targets = [item for item in (paths or []) if item]
    if path:
        targets.insert(0, path)
    if not targets:
        return {"found": False, "error": "path 或 paths 不能为空"}
    if len(targets) == 1:
        return registry.read_file(name, targets[0])

    merged: list[dict[str, Any]] = []
    for item in targets:
        result = registry.read_file(name, item)
        if result.get("found"):
            merged.append(
                {
                    "path": item,
                    "content": result.get("content", ""),
                    "truncated": result.get("truncated", False),
                }
            )
        else:
            merged.append({"path": item, "error": result.get("error", "读取失败")})
    return {"found": True, "skill": name, "files": merged, "count": len(merged)}



TOOL_REGISTRY: dict[str, ToolSpec] = {
    "search_knowledge": ToolSpec(
        name="search_knowledge",
        description=(
            "检索实验室私有知识库：本地文献全文分块与 Wiki 页面。"
            "回答论文内容、实验室沉淀知识相关问题时优先使用。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索问题或关键词"},
                "top_k": {
                    "type": "integer",
                    "description": "返回条数上限，默认 8，最大 20",
                },
                "research_direction": {
                    "type": "string",
                    "description": "限定研究方向（可选）；不填则用当前用户方向",
                },
            },
        },
        handler=_search_knowledge,
        required=["query"],
        timeout=20.0,
    ),
    "search_web_papers": ToolSpec(
        name="search_web_papers",
        description=(
            "联网检索公开学术论文，返回全量结果（不做顶刊过滤）。"
            "返回值含来源贡献与不可用来源提示：来源不可用时结果偏少，"
            "不要把'检索结果少'直接当成'该主题文献稀少'。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "学术检索词"},
                "limit": {"type": "integer", "description": "返回篇数，默认 8"},
                "time_range": {
                    "type": "string",
                    "enum": ["all", "2y", "5y"],
                    "description": "时间范围：all=全部 / 2y=近2年（默认）/ 5y=近5年",
                },
            },
        },
        handler=_search_web_papers,
        required=["query"],
        timeout=30.0,
    ),
    "save_note": ToolSpec(
        name="save_note",
        description="把要点保存为当前用户的一条笔记，供用户之后在笔记本中查看。",
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "笔记标题（必填）"},
                "content": {"type": "string", "description": "笔记正文，Markdown"},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
        },
        handler=_save_note,
        required=["title"],
        timeout=20.0,
        idempotent=False,
    ),
    "list_documents": ToolSpec(
        name="list_documents",
        description="列出当前用户可见的文献库文档（id、标题、年份），用于了解库里有什么。",
        parameters={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "返回条数，默认 50"}
            },
        },
        handler=_list_documents,
        timeout=15.0,
    ),
    "read_document": ToolSpec(
        name="read_document",
        description=(
            "精读本地文献库中的一篇文献：返回重解析后的全文（含章节结构），"
            "默认约 1 万字符，超过预算会带 truncated=true 标记。"
            "先用 list_documents 或 search_knowledge 拿到 document_id 再调用。"
            "适合摘要不够、需要方法/实验/结论细节的场景。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "document_id": {"type": "string", "description": "文献 ID（UUID）"},
                "max_chars": {
                    "type": "integer",
                    "description": "全文字符预算，默认 10000，最大 12000",
                },
            },
        },
        handler=_read_document,
        timeout=60.0,
        required=["document_id"],
    ),
    "run_code": ToolSpec(
        name="run_code",
        description=(
            "在隔离沙箱中执行 Python 代码（无网络访问，预装 pandas/numpy/matplotlib/python-pptx）。"
            "适用于统计、计算、生成图表与 PPT。"
            "沙箱是一次性隔离容器：与系统其他部分不共享文件系统（不存在 /app 等项目目录），"
            "代码在临时工作目录中执行，产物直接用相对路径写到当前目录即可被回收；"
            "禁止 os.chdir、禁止探测路径，否则该次执行作废。"
            "画图用 matplotlib 且不需要 plt.show()；生成 PPT 时直接 import pptx 写文件，"
            "不要先写探测环境的代码。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "完整 Python 脚本"},
                "timeout_s": {"type": "integer", "description": "执行超时秒数，默认 20，最大 30"},
            },
        },
        handler=_run_code,
        timeout=RUN_CODE_TOOL_TIMEOUT,
        required=["code"],
        idempotent=False,
    ),
    "run_shell": ToolSpec(
        name="run_shell",
        description=(
            "在隔离沙箱中执行 shell 命令（bash -lc；断网、只读文件系统、512MB 内存、单次≤25s）。"
            "适合列目录/处理已有文件/运行简单命令；生成的文件写到当前目录即可被回收为产物。"
            "无网络，不能安装软件；执行前需要用户确认。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "完整 shell 命令"},
                "timeout_s": {
                    "type": "integer",
                    "description": "执行超时秒数，默认 20，最大 25",
                },
            },
        },
        handler=_run_shell,
        timeout=60.0,
        required=["command"],
        idempotent=False,
    ),
    "fetch_web_page": ToolSpec(
        name="fetch_web_page",
        description=(
            "抓取一个公网网页并提取正文（仅 http/https，禁内网/本机地址，正文≤6000字）。"
            "用于阅读论文页面、项目主页、文档等；付费墙/登录页通常拿不到正文。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "网页地址"},
                "max_chars": {
                    "type": "integer",
                    "description": "正文最大字符数，默认 6000，最大 12000",
                },
            },
        },
        handler=_fetch_web_page,
        timeout=30.0,
        required=["url"],
        idempotent=True,
    ),
    "analyze_image": ToolSpec(
        name="analyze_image",
        description=(
            "让多模态模型看图并回答：传入自己上传的图片 document_id 或图片产物 artifact_url，"
            "可指定 question（如“这张图的趋势是什么”“表格第三行是什么”）。"
            "适合实验图、截图、图表；PDF 正文请用 read_document。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "document_id": {"type": "string", "description": "图片型文献的 ID"},
                "artifact_url": {"type": "string", "description": "图片产物的下载地址"},
                "question": {"type": "string", "description": "想从图里了解什么"},
            },
        },
        handler=_analyze_image,
        timeout=90.0,
    ),
    "export_citation": ToolSpec(
        name="export_citation",
        description=(
            "把一篇论文的元数据转成可复制的引用文本：BibTeX 与 GB/T 7714（国标）。"
            "用户要引用格式/参考文献条目时使用；字段不全也能输出（自动降级简式）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "论文标题（必填）"},
                "authors": {"type": "string", "description": "作者，逗号分隔"},
                "year": {"type": "integer", "description": "发表年份"},
                "venue": {"type": "string", "description": "期刊/会议名"},
                "doi": {"type": "string", "description": "DOI"},
                "url": {"type": "string", "description": "原文链接"},
            },
        },
        handler=_export_citation,
        required=["title"],
        timeout=15.0,
    ),
    "read_artifact": ToolSpec(
        name="read_artifact",
        description=(
            "读回你之前用 run_code 生成的产物结构（pptx 返回每页标题与要点；"
            "文本类返回开头内容）。用户要求修改产物时必须先读本工具核对旧版，"
            "只改用户点名的部分，不要凭记忆重做。传产物下载 URL。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "产物 URL（artifact 卡片上的下载链接）"},
            },
        },
        handler=_read_artifact,
        required=["url"],
        timeout=15.0,
    ),
    "move_documents": ToolSpec(
        name="move_documents",
        description=(
            "把本人文献归到某个知识库，或从库里移出（library 传空串 = 移回未分类）。"
            "只在用户明确要求整理/归类文献时调用；不要为了“看起来完成了”而调用。"
            "知识库名以本轮任务文本开头的「用户知识库快照」为准；库不存在且用户没要求新建时不要擅自建库。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "document_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要移动的文献 id 列表（来自 list_documents/search_knowledge）",
                },
                "library": {
                    "type": "string",
                    "description": "目标知识库名称或 id；空串表示移回未分类",
                },
                "create_if_missing": {
                    "type": "boolean",
                    "description": "库不存在时是否新建（默认 false，用户明确要求时才传 true）",
                },
            },
        },
        handler=_move_documents,
        required=["document_ids"],
        timeout=20.0,
        idempotent=True,
    ),
    "save_to_library": ToolSpec(
        name="save_to_library",
        description=(
            "把一篇论文按元数据建档进用户个人文献库（仅元数据+摘要，不含正文文件）。"
            "仅在用户明确同意入库后调用；DOI 相同或标题相同会自动去重。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "论文标题（必填）"},
                "authors": {"type": "string", "description": "作者，逗号分隔"},
                "year": {"type": "integer", "description": "发表年份"},
                "venue": {"type": "string", "description": "期刊/会议名"},
                "doi": {"type": "string", "description": "DOI"},
                "url": {"type": "string", "description": "原文链接"},
                "abstract": {"type": "string", "description": "摘要（用于检索命中）"},
            },
        },
        handler=_save_to_library,
        required=["title"],
        timeout=20.0,
        idempotent=False,
    ),
    "ask_user": ToolSpec(
        name="ask_user",
        description=(
            "向用户提问并提供选项，等用户选择后继续。仅在答案会显著改变任务方向时使用"
            "（如综述范围、产物风格二选一），每个任务最多问 2 次；不要问常识问题。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "问题（一句话）"},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "2-4 个选项",
                },
            },
        },
        handler=_ask_user,
        required=["question", "options"],
        timeout=190.0,
        idempotent=False,
    ),
    "load_tools": ToolSpec(
        name="load_tools",
        description=(
            "加载目录外工具的完整定义（参数 schema）。当前目录：\n"
            + tool_catalog_text()
            + "\n需要其中某个工具时先调用 load_tools 传入工具名，下一轮即可调用；"
            "本次运行内已加载的不要重复加载。核心工具（本地检索/学术检索/精读/列文献/笔记/技能/提问）无需加载。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要加载的工具名列表",
                },
            },
        },
        handler=_load_tools,
        required=["names"],
        timeout=20.0,
    ),
    "load_skill": ToolSpec(
        name="load_skill",
        description=(
            "加载一个科研技能：返回路由器 + manifest.always_load 声明的核心方法论"
            "（一次到位，不必再逐个读 core 文件）；参考材料/片段用 read_skill_file 按需补读。"
            "可用技能与触发时机：\n"
            + '- nature-academic-search（文献检索策略/引文核对/检索式）\n- nature-citation（引用格式与引文管理）\n- nature-figure（科研图表绘制）\n- nature-literature-pipeline（文献综述流水线）\n- nature-paper-card（论文要点卡片）\n- nature-paper2ppt（论文做PPT/文献汇报/组会PPT）\n- nature-polishing（润色/降重/语言润饰）\n- nature-reader（论文精读方法）\n- nature-ref-verifier（参考文献真实性验证）\n- nature-reviewer（审稿视角分析/找问题）\n- nature-statistics（统计方法与结果报告）\n- nature-writing（学术论文写作）'
            + "\n遇到上述任务时先 load_skill 对应技能，按其方法论执行；"
            "路由器里引用的分片文件用 read_skill_file 读取。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "技能名，如 nature-paper2ppt"},
            },
        },
        handler=_load_skill,
        required=["name"],
        timeout=20.0,
    ),
    "read_skill_file": ToolSpec(
        name="read_skill_file",
        description=(
            "读取技能目录内的分片文件（manifest.yaml / core / 工作流片段）。"
            "先 load_skill 拿到文件清单，再按需读取；单文件最多 8k 字符。"
            "一次需要多个文件时用 paths 数组一次读完（比逐个读少好几轮往返，推荐）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "技能名"},
                "path": {"type": "string", "description": "技能内相对路径，如 manifest.yaml"},
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "一次读多个文件（可只传 paths，不传 path）",
                },
            },
        },
        handler=_read_skill_file,
        required=["name"],
        timeout=20.0,
    ),
}


def get_tool(name: str) -> ToolSpec | None:
    return TOOL_REGISTRY.get(name)


def to_openai_tools() -> list[dict[str, Any]]:
    """导出为 OpenAI function calling 的 tools 数组格式。"""
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            },
        }
        for spec in TOOL_REGISTRY.values()
    ]


def _friendly_error(exc: Exception, timeout: float) -> str:
    """把异常折叠成模型可读、可决策的错误文案（保留类型名便于排查）。"""
    if isinstance(exc, TimeoutError):
        return f"工具执行超时（上限 {timeout:.0f}s），多为上游暂时拥挤，可稍后重试一次或改用其他工具"
    if isinstance(exc, httpx.ConnectError):
        return "无法连接目标服务（网络不可达），该工具暂时不可用，请改用其他工具"
    if isinstance(exc, httpx.TimeoutException):
        return "上游服务响应超时，可稍后重试一次或改用其他工具"
    if isinstance(exc, ValueError):
        return f"参数无效：{exc}"
    return f"{type(exc).__name__}: {exc}"


def _is_transient(exc: Exception) -> bool:
    return isinstance(exc, (TimeoutError, httpx.TimeoutException, httpx.ConnectError))


async def execute_tool(
    name: str, arguments: dict[str, Any] | None, ctx: ToolContext
) -> dict[str, Any]:
    """按注册表执行一个工具，永不抛出：所有失败折叠为 ok=False 的结构化结果。

    幂等（只读）工具遇到瞬时失败（超时/网络抖动）会在工具层快速重试一次，
    不消耗 agent 的轮数预算；有副作用的工具绝不自动重试。
    """
    spec = get_tool(name)
    if spec is None:
        return {"tool": name, "ok": False, "error": f"unknown tool: {name}"}

    args = dict(arguments or {})
    missing = [key for key in spec.required if not args.get(key)]
    if missing:
        return {
            "tool": name,
            "ok": False,
            "error": f"missing required argument(s): {', '.join(missing)}",
        }

    started = time.perf_counter()
    attempts = 2 if spec.idempotent else 1
    for attempt in range(1, attempts + 1):
        try:
            result = await asyncio.wait_for(spec.handler(ctx, **args), timeout=spec.timeout)
            elapsed = (time.perf_counter() - started) * 1000
            logger.info(
                "agent_tool name=%s user=%s status=ok elapsed_ms=%.0f%s",
                name,
                ctx.user_id,
                elapsed,
                " (retried)" if attempt > 1 else "",
            )
            return {"tool": name, "ok": True, "result": result}
        except Exception as exc:  # noqa: BLE001 —— 工具层必须把异常折叠为可展示错误
            if attempt < attempts and _is_transient(exc):
                logger.info(
                    "agent_tool name=%s user=%s status=transient attempt=%d error=%s",
                    name,
                    ctx.user_id,
                    attempt,
                    exc,
                )
                await asyncio.sleep(TRANSIENT_RETRY_BACKOFF_S)
                continue
            logger.warning(
                "agent_tool name=%s user=%s status=error error=%s",
                name,
                ctx.user_id,
                exc,
            )
            return {"tool": name, "ok": False, "error": _friendly_error(exc, spec.timeout)}
