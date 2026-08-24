"""文档分块服务：按语义边界（标题/段落/句子）和 token 数切分。"""

import logging
import re
from dataclasses import dataclass
from typing import Any

import tiktoken

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# 按句子结束的标点切分。
# 英文句点只在"后随空白 + 大写字母/引号"时视为句界，避免小数（0.85）、
# 缩写（et al. / e.g. / Fig. 3 / U.S.）被切碎；")." 结尾的句子同样切分。
_SENTENCE_SPLIT_RE = re.compile(
    r"(?<=[。．！？!?])\s*"
    r"|(?<=\.)\s+(?=[A-Z\"“‘’])"
    r"|(?<=\.\))\s+(?=[A-Z\"“‘’])"
    r"|\n+"
)

# 按段落切分
_PARAGRAPH_SPLIT_RE = re.compile(r"\n\s*\n")


def _get_encoder():
    """获取 tiktoken encoder，兼容常见模型。"""
    try:
        return tiktoken.encoding_for_model(settings.embedding_model)
    except KeyError:
        return tiktoken.get_encoding("cl100k_base")


def _count_tokens(text: str) -> int:
    """计算文本的 token 数。"""
    encoder = _get_encoder()
    return len(encoder.encode(text))


def _split_into_sentences(text: str) -> list[str]:
    """将文本按句子边界切分。"""
    parts = _SENTENCE_SPLIT_RE.split(text)
    sentences = [p.strip() for p in parts if p.strip()]
    if len(sentences) <= 1 and len(text) > 100:
        fallback_size = 80
        sentences = [
            text[i : i + fallback_size].strip()
            for i in range(0, len(text), fallback_size)
            if text[i : i + fallback_size].strip()
        ]
    return sentences


def _split_into_paragraphs(text: str) -> list[str]:
    """将文本按段落边界切分。"""
    parts = _PARAGRAPH_SPLIT_RE.split(text)
    return [p.strip() for p in parts if p.strip()]


@dataclass
class Chunk:
    """分块结果，包含文本和元数据。

    content 含 [标题] 上下文前缀（用于展示与 LLM 上下文）；
    embed_content 为无前缀正文（用于生成向量，避免重复标题稀释语义）；
    kind 标记块类型（text/table/figure/formula/ref），供检索按类型过滤或降权。
    """

    content: str
    metadata: dict[str, Any]
    embed_content: str = ""
    kind: str = "text"

    def __post_init__(self) -> None:
        if not self.embed_content:
            self.embed_content = self.content


# 原子块：表格/图/公式整段成块，不切句、不与正文混切
ATOMIC_KINDS = {"table", "figure", "formula"}


def _build_heading_map(
    sections: list[dict[str, Any]],
) -> tuple[dict[int, str], dict[int, int]]:
    """从 sections 构建段落索引 -> 最近标题 / 页码的映射。

    只计入 type='paragraph' 的 section，与 split_text_semantic 直接
    从 sections 提取段落时的序号保持一致，避免用重分割后的文本索引错位。

    Returns:
        (heading_map, page_map)
        heading_map: {para_idx: heading_text}
        page_map:    {para_idx: page_num}
    """
    heading_map: dict[int, str] = {}
    page_map: dict[int, int] = {}
    kind_map: dict[int, str] = {}
    current_heading = ""
    current_page = 1
    para_idx = 0
    for sec in sections:
        # 任意类型的 section 都可能携带 page，优先更新当前页码
        if "page" in sec:
            current_page = sec["page"]
        if sec.get("type") == "heading":
            current_heading = sec.get("text", "").strip()
        elif sec.get("type") == "paragraph":
            if current_heading:
                heading_map.setdefault(para_idx, current_heading)
            page_map[para_idx] = current_page
            kind_map[para_idx] = sec.get("kind", "text")
            para_idx += 1
    return heading_map, page_map, kind_map


def split_text_semantic(
    text: str,
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
    sections: list[dict[str, Any]] | None = None,
    doc_title: str = "",
) -> list[Chunk]:
    """按语义边界（标题/段落/句子）和 token 数切分文本。

    策略：
    1. 优先从 sections 中直接提取 paragraph 文本（及其页码/标题信息），
       使 paragraph_index 与 heading_map/page_map 的索引严格对应。
    2. 若无 sections，回退到对 text 做双换行分割。
    3. 对每个段落，按句子切分。
    4. 将句子组合成 chunk，保证 token 数不超过 chunk_size。
    5. 相邻 chunk 之间保留 overlap（按 token 数计算）。
    6. 每个 chunk 注入标题上下文前缀，并在 metadata 中写入 page。

    Args:
        text: 原始文本（无 sections 时使用）
        chunk_size: 每块最大 token 数
        chunk_overlap: 块间重叠 token 数
        sections: 解析出的 sections 列表（含 heading/paragraph 信息）
        doc_title: 文档标题，用于上下文前缀

    Returns:
        Chunk 列表
    """
    chunk_size = chunk_size or settings.chunk_size
    chunk_overlap = chunk_overlap if chunk_overlap is not None else settings.chunk_overlap

    if not text or not text.strip():
        return []

    # ── 段落来源 ──────────────────────────────────────────────────────────────
    # 优先从 sections 直接提取 paragraph 文本，保持 para_idx 与 heading/page 映射一致。
    heading_map: dict[int, str] = {}
    page_map: dict[int, int] = {}
    kind_map: dict[int, str] = {}

    if sections:
        heading_map, page_map, kind_map = _build_heading_map(sections)
        paragraphs = [
            sec["text"].strip()
            for sec in sections
            if sec.get("type") == "paragraph" and sec.get("text", "").strip()
        ]
        if not paragraphs:
            # sections 里没有 paragraph（如纯 txt），回退到文本分割
            paragraphs = _split_into_paragraphs(text) or [text.strip()]
    else:
        paragraphs = _split_into_paragraphs(text) or [text.strip()]

    chunks: list[Chunk] = []
    current_chunk_sentences: list[str] = []
    current_chunk_tokens = 0
    current_chunk_paragraph_index = 0
    current_heading = ""
    current_kind = "text"
    sentence_index = 0

    def _heading_prefix(heading: str) -> str:
        """构建 chunk 上下文前缀。"""
        parts = []
        if doc_title:
            parts.append(f"[{doc_title}]")
        if heading:
            parts.append(f"[{heading}]")
        if parts:
            return " ".join(parts) + " "
        return ""

    def _flush_chunk(force: bool = False, heading: str = "") -> None:
        """将当前积累的句子写入 chunk 列表。"""
        nonlocal current_chunk_sentences, current_chunk_tokens, sentence_index
        if not current_chunk_sentences:
            return
        if not force and current_chunk_tokens < chunk_size:
            return

        raw = " ".join(current_chunk_sentences)
        prefix = _heading_prefix(heading)
        content = prefix + raw

        meta: dict[str, Any] = {
            "paragraph_index": current_chunk_paragraph_index,
            "sentence_start": sentence_index - len(current_chunk_sentences),
            "sentence_end": sentence_index - 1,
            "token_count": _count_tokens(content),
            "heading": heading or None,
            "kind": current_kind,
        }
        # 从 page_map 取页码（sections 模式下才有）
        if current_chunk_paragraph_index in page_map:
            meta["page"] = page_map[current_chunk_paragraph_index]

        chunks.append(
            Chunk(content=content, metadata=meta, embed_content=raw, kind=current_kind)
        )

        # 保留 overlap
        overlap_sentences: list[str] = []
        overlap_tokens = 0
        for s in reversed(current_chunk_sentences):
            s_tokens = _count_tokens(s)
            if overlap_tokens + s_tokens > chunk_overlap and overlap_sentences:
                break
            overlap_sentences.insert(0, s)
            overlap_tokens += s_tokens

        current_chunk_sentences = overlap_sentences
        current_chunk_tokens = overlap_tokens

    # 主循环：按段落和句子累积
    for para_idx, paragraph in enumerate(paragraphs):
        # 检查是否进入新标题区域（硬边界）
        new_heading = heading_map.get(para_idx, "")
        if new_heading and new_heading != current_heading:
            # 标题变化 → flush 当前 chunk
            _flush_chunk(force=True, heading=current_heading)
            current_heading = new_heading

        kind = kind_map.get(para_idx, "text")

        # 原子块（表格/图/公式）：整段成块，不切句、不与正文混切。
        # 先 flush 之前累积的句子（仍带其原有 kind），再输出原子块。
        if kind in ATOMIC_KINDS:
            _flush_chunk(force=True, heading=current_heading)
            content = _heading_prefix(current_heading) + paragraph
            meta: dict[str, Any] = {
                "paragraph_index": para_idx,
                "token_count": _count_tokens(content),
                "heading": current_heading or None,
                "kind": kind,
            }
            if para_idx in page_map:
                meta["page"] = page_map[para_idx]
            chunks.append(
                Chunk(content=content, metadata=meta, embed_content=paragraph, kind=kind)
            )
            current_chunk_sentences = []
            current_chunk_tokens = 0
            current_kind = "text"
            sentence_index += 1
            continue

        current_kind = kind
        sentences = _split_into_sentences(paragraph)

        for sent_idx, sentence in enumerate(sentences):
            sentence_tokens = _count_tokens(sentence)
            sentence_index += 1

            if not current_chunk_sentences:
                current_chunk_paragraph_index = para_idx

            # 单句超过 chunk_size → 截断
            if sentence_tokens > chunk_size:
                _flush_chunk(force=True, heading=current_heading)
                encoder = _get_encoder()
                tokens = encoder.encode(sentence)
                start = 0
                while start < len(tokens):
                    end = min(start + chunk_size, len(tokens))
                    fragment = encoder.decode(tokens[start:end])
                    meta: dict[str, Any] = {
                        "paragraph_index": para_idx,
                        "sentence_start": sent_idx,
                        "sentence_end": sent_idx,
                        "token_count": end - start,
                        "truncated": True,
                        "heading": current_heading or None,
                        "kind": current_kind,
                    }
                    if para_idx in page_map:
                        meta["page"] = page_map[para_idx]
                    chunks.append(
                        Chunk(
                            content=_heading_prefix(current_heading) + fragment,
                            metadata=meta,
                            embed_content=fragment,
                            kind=current_kind,
                        )
                    )
                    start = end
                current_chunk_sentences = []
                current_chunk_tokens = 0
                continue

            # 超过 chunk_size → flush
            # 用实际 joined（含 heading 前缀）的 token 数判断，避免 BPE 跨边界或
            # heading 前缀拼接后超限
            if current_chunk_sentences:
                raw_candidate = " ".join(current_chunk_sentences + [sentence])
                prefix = _heading_prefix(current_heading)
                actual_candidate_tokens = _count_tokens(prefix + raw_candidate)
                if actual_candidate_tokens > chunk_size:
                    _flush_chunk(force=True, heading=current_heading)
                    current_chunk_paragraph_index = para_idx
                    # 重新获取当前标题（可能已经变了）
                    current_heading = heading_map.get(para_idx, current_heading)

            current_chunk_sentences.append(sentence)
            current_chunk_tokens = _count_tokens(
                _heading_prefix(current_heading) + " ".join(current_chunk_sentences)
            )

    # flush 最后一块
    _flush_chunk(force=True, heading=current_heading)

    return chunks


# 保留旧接口
def split_text(
    text: str, chunk_size: int | None = None, chunk_overlap: int | None = None
) -> list[str]:
    chunks = split_text_semantic(text, chunk_size, chunk_overlap)
    return [c.content for c in chunks]
