"""文档入库动态语义自动归类服务。

当用户上传文档未手动指定分组（library_id is None）时，基于「标题 + 开头分块文本」与
该用户现有的知识库分组（KnowledgeLibrary + 代表文档标题样本）执行轻量结构化分类：
1. 命中已有分组（confidence >= 0.65） -> 直接归入该分组；
2. 明显属于全新领域（如现有分组只有视觉类，新上传一篇分布式/Agent 架构文档） ->
   在单用户分组上限内自动提炼 2~8 字的一级领域名创建新分组并归入；
3. 同步用语义结果修正泛化的 doc_category（如区分学术论文 / 技术规范 / 设备手册）；
4. 任何网络异常、未配密钥、正文过短或低置信度均静默降级（保留未分组），绝不阻断入库主链路。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.document import Document
from app.models.document_chunk import DocumentChunk
from app.models.knowledge_library import KnowledgeLibrary
from app.services import library_service
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)
settings = get_settings()

MAX_AUTO_LIBRARIES_PER_USER = 20
MIN_CONFIDENCE = 0.65
_RETRY_STATUS = frozenset({400, 404, 422})

ALLOWED_DOC_CATEGORIES = frozenset(
    {"学术论文", "技术规范", "设备手册", "合规制度", "数据表格", "网页资料", "图像资料", "通用文档"}
)
_FIXED_EXT_CATEGORIES = frozenset({"csv", "xlsx", "png", "jpg", "jpeg"})
_FORBIDDEN_LIBRARY_NAMES = frozenset(
    {"未分组", "未分类", "其他", "其它", "默认", "通用", "全部", "未知", "杂项", "测试", "文档", "论文"}
)
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.IGNORECASE | re.DOTALL)

_AUTO_CLASSIFY_PROMPT = """你是专业知识库的入库归档路由器。请根据文档标题与正文开头片段，完成两项判断并只输出 JSON：

【任务 1：归入知识库分组】
当前用户已有的分组列表：
{existing_libraries_block}

规则：
1. 优先复用已有分组：只要该文档研究主题/技术领域归属于某个已有分组，设 "action": "match"，"library_name" 精确填写该已有分组名。
2. 新领域受控建组：若该文档与所有已有分组均不属于同一领域（或当前没有任何分组），设 "action": "create"，"library_name" 提炼一个 **2 到 8 个字的一级技术/学科领域名**（例如："系统架构"、"智能体工程"、"自然语言处理"、"电力设备运维"）。
   - 严禁使用具体论文标题、具体项目代号（如把 DSH 架构论文建成 "DSH架构设计" 是错误的，应提炼为 "系统架构" 或 "分布式系统"）、作者名、年份或 "未分类/其他/通用" 等无意义词。
3. 若内容过杂、乱码或完全无法判断领域，设 "action": "skip"，"library_name": ""。

【任务 2：判定文档体裁类别】
"doc_category" 从以下枚举中选择最贴切的一项：
"学术论文" | "技术规范" | "设备手册" | "合规制度" | "数据表格" | "通用文档"

【待归档文档】
标题：{title}
文件名：{file_name}
期刊/来源：{journal}
正文片段：
{excerpt}

只输出一个合法 JSON 对象，格式如下（不要附带额外解释）：
{{"action": "match 或 create 或 skip", "library_name": "分组名称", "doc_category": "体裁类别", "confidence": 0.0到1.0之间的小数, "reason": "不超过25字的依据"}}"""


def parse_classification_json(raw_text: str) -> dict[str, Any] | None:
    """从模型输出中剥离思考标签与代码围栏，提取结构化 JSON。"""
    if not raw_text:
        return None
    cleaned = _THINK_BLOCK_RE.sub("", raw_text).strip()
    fence = _CODE_FENCE_RE.search(cleaned)
    if fence:
        cleaned = fence.group(1).strip()

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def normalize_proposed_library_name(raw_name: str | None) -> str:
    """清洗并校验模型建议的新分组名；不合法返回空串。"""
    if not raw_name:
        return ""
    clean = re.sub(r"[\r\n\t/\\:*?\"<>|]+", " ", str(raw_name)).strip()
    clean = re.sub(r"\s+", " ", clean).strip(" ·-—_《》「」『』[]()（）")
    if len(clean) < 2 or len(clean) > 16:
        return ""
    if clean in _FORBIDDEN_LIBRARY_NAMES:
        return ""
    return clean


async def _fetch_document_excerpt(db: AsyncSession, document: Document, max_chars: int = 1500) -> str:
    """优先从已入库的前 3 个分块读取正文片段，避免重复解析大文件。"""
    result = await db.execute(
        select(DocumentChunk.content)
        .where(DocumentChunk.document_id == document.id)
        .order_by(DocumentChunk.chunk_index.asc())
        .limit(3)
    )
    chunks = [row for row in result.scalars().all() if row and row.strip()]
    text = "\n".join(chunks).strip()
    if len(text) > max_chars:
        return text[:max_chars]
    return text


async def _build_existing_libraries_block(
    db: AsyncSession,
    libraries: list[KnowledgeLibrary],
) -> str:
    """构造已有分组及各组最多 3 篇代表文档标题，帮助模型对齐粒度。"""
    if not libraries:
        return "（当前暂无已有分组，请直接按规则 2 提炼一级领域名新建分组）"

    lib_ids = [lib.id for lib in libraries]
    rows = (
        await db.execute(
            select(Document.library_id, Document.title)
            .where(
                Document.library_id.in_(lib_ids),
                Document.is_temporary.is_(False),
                Document.title.is_not(None),
            )
            .order_by(Document.created_at.desc())
        )
    ).all()

    samples: dict[UUID, list[str]] = {lib.id: [] for lib in libraries}
    for lib_id, title in rows:
        bucket = samples.get(lib_id)
        if bucket is not None and len(bucket) < 3 and title:
            bucket.append(title[:60])

    lines: list[str] = []
    for lib in libraries:
        ex = samples.get(lib.id) or []
        suffix = f"（代表文档：{'；'.join(ex)}）" if ex else ""
        lines.append(f"- {lib.name}{suffix}")
    return "\n".join(lines)


async def _call_classify_llm(prompt: str, *, timeout: float = 25.0) -> dict[str, Any] | None:
    """调用轻量分类 LLM；对不支持 reasoning_effort 的网关自动去参重试。"""
    if not settings.llm_api_key:
        return None
    payload: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "temperature": 0.0,
        "max_tokens": 500,
        "reasoning_effort": "low",
    }
    client = get_async_client()
    response = await client.post(
        f"{settings.llm_base_url}/chat/completions",
        headers={"Authorization": f"Bearer {settings.llm_api_key}"},
        json=payload,
        timeout=timeout,
    )
    if getattr(response, "status_code", None) in _RETRY_STATUS and "reasoning_effort" in payload:
        retry_payload = dict(payload)
        retry_payload.pop("reasoning_effort", None)
        response = await client.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json=retry_payload,
            timeout=timeout,
        )
    response.raise_for_status()
    data = response.json()
    content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
    return parse_classification_json(content)


async def _sync_chunk_doc_category(db: AsyncSession, document_id: UUID, doc_category: str) -> None:
    """当文档体裁类别被语义修正后，同步更新其分块元数据中的 doc_category。"""
    chunks = list(
        (
            await db.execute(
                select(DocumentChunk).where(DocumentChunk.document_id == document_id)
            )
        )
        .scalars()
        .all()
    )
    for chunk in chunks:
        meta = dict(chunk.chunk_metadata or {})
        if meta.get("doc_category") != doc_category:
            meta["doc_category"] = doc_category
            chunk.chunk_metadata = meta


async def auto_classify_document(
    db: AsyncSession,
    document: Document,
) -> dict[str, Any]:
    """对单篇未分组的正式文档执行动态语义归类。

    返回字典包含 action ('matched' | 'created' | 'skipped')、library_name 等诊断信息。
    """
    if getattr(document, "is_temporary", False):
        return {"action": "skipped", "reason": "temporary_document"}
    if getattr(document, "library_id", None) is not None:
        return {"action": "skipped", "reason": "already_assigned"}
    if not settings.llm_api_key:
        return {"action": "skipped", "reason": "no_llm_api_key"}

    try:
        excerpt = await _fetch_document_excerpt(db, document)
        title = (document.title or "").strip()
        if len(title) + len(excerpt) < 20:
            return {"action": "skipped", "reason": "insufficient_content"}

        libraries = await library_service.list_libraries(db, document.user_id)
        existing_block = await _build_existing_libraries_block(db, libraries)
        prompt = _AUTO_CLASSIFY_PROMPT.format(
            existing_libraries_block=existing_block,
            title=title or "（无标题）",
            file_name=document.file_name or "",
            journal=document.journal or "无",
            excerpt=excerpt or "（无正文片段）",
        )

        verdict = await _call_classify_llm(prompt)
        if not verdict:
            return {"action": "skipped", "reason": "invalid_llm_output"}

        action = str(verdict.get("action") or "").strip().lower()
        raw_lib_name = str(verdict.get("library_name") or "").strip()
        raw_cat = str(verdict.get("doc_category") or "").strip()
        try:
            confidence = float(verdict.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0

        # 1) 体裁类别语义修正（仅针对非表格/图片，且原类别为空或静态泛化默认类时）
        ext = (document.file_type or "").strip().lower().lstrip(".")
        cat_updated = False
        if (
            raw_cat in ALLOWED_DOC_CATEGORIES
            and ext not in _FIXED_EXT_CATEGORIES
            and confidence >= MIN_CONFIDENCE
            and document.doc_category in (None, "", "通用文档", "学术论文")
            and raw_cat != document.doc_category
        ):
            document.doc_category = raw_cat
            await _sync_chunk_doc_category(db, document.id, raw_cat)
            cat_updated = True

        if action == "skip" or confidence < MIN_CONFIDENCE:
            if cat_updated:
                await db.commit()
            return {"action": "skipped", "reason": "low_confidence_or_skip"}

        # 2) 优先按大小写无关匹配现有分组（即便模型写了 create 但名字已存在，也直接复用）
        by_lower = {lib.name.strip().lower(): lib for lib in libraries}
        matched_existing = by_lower.get(raw_lib_name.lower()) if raw_lib_name else None
        if matched_existing is not None:
            document.library_id = matched_existing.id
            await db.commit()
            logger.info(
                "auto_classify matched library=%s doc=%s",
                matched_existing.name,
                document.id,
            )
            return {"action": "matched", "library_name": matched_existing.name}

        # 3) 新领域受控建组
        if action in ("create", "match"):
            clean_new_name = normalize_proposed_library_name(raw_lib_name)
            if not clean_new_name:
                if cat_updated:
                    await db.commit()
                return {"action": "skipped", "reason": "invalid_proposed_name"}
            if len(libraries) >= MAX_AUTO_LIBRARIES_PER_USER:
                if cat_updated:
                    await db.commit()
                return {"action": "skipped", "reason": "library_cap_reached"}

            try:
                created_lib = await library_service.create_library(
                    db,
                    document.user_id,
                    clean_new_name,
                    description="系统根据入库文档主题自动创建",
                )
            except library_service.LibraryError:
                refreshed = await library_service.list_libraries(db, document.user_id)
                created_lib = next(
                    (lib for lib in refreshed if lib.name.strip().lower() == clean_new_name.lower()),
                    None,
                )
                if created_lib is None:
                    return {"action": "skipped", "reason": "create_conflict"}

            document.library_id = created_lib.id
            await db.commit()
            logger.info(
                "auto_classify created library=%s doc=%s",
                created_lib.name,
                document.id,
            )
            return {"action": "created", "library_name": created_lib.name}

        if cat_updated:
            await db.commit()
        return {"action": "skipped", "reason": "unknown_action"}
    except Exception:
        logger.warning("文档自动语义归类降级跳过 doc=%s", getattr(document, "id", None), exc_info=True)
        return {"action": "skipped", "reason": "exception"}


async def auto_classify_unclassified_documents(
    db: AsyncSession,
    user_id: UUID,
    *,
    limit: int = 25,
) -> dict[str, int]:
    """批量整理当前用户存量的「未分组」已完成文档。

    串行执行：前一篇新建出的领域分组会立即进入下一篇的候选分组列表，避免同领域重复建组。
    """
    docs = list(
        (
            await db.execute(
                select(Document)
                .where(
                    Document.user_id == user_id,
                    Document.is_temporary.is_(False),
                    Document.library_id.is_(None),
                    Document.status == "completed",
                )
                .order_by(Document.created_at.asc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    assigned = 0
    created_libs = 0
    skipped = 0
    for doc in docs:
        outcome = await auto_classify_document(db, doc)
        act = outcome.get("action")
        if act == "matched":
            assigned += 1
        elif act == "created":
            assigned += 1
            created_libs += 1
        else:
            skipped += 1
    return {"assigned": assigned, "created_libs": created_libs, "skipped": skipped}
