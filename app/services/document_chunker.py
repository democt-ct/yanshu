"""文档分块服务：按语义边界（标题/段落/句子）和 token 数切分。"""

import logging
import re
from dataclasses import dataclass
from typing import Any

import tiktoken

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# 按句子结束的标点切分
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。\.\!\?\n])\s*")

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
    """分块结果，包含文本和元数据。"""

    content: str
    metadata: dict[str, Any]


def _build_heading_map(
    sections: list[dict[str, Any]],
) -> dict[int, str]:
    """从 PDF sections 构建段落索引 -> 最近标题的映射。

    遍历 sections 中的 heading 条目，记录每个 heading 之后的 paragraph 属于哪个标题。
    返回 {paragraph_index: heading_text} 映射。
    """
    heading_map: dict[int, str] = {}
    current_heading = ""
    para_idx = 0
    for sec in sections:
        if sec.get("type") == "heading":
            current_heading = sec.get("text", "").strip()
        elif sec.get("type") == "paragraph":
            # 如果该段落紧跟在标题后，映射到该标题
            if current_heading:
                heading_map.setdefault(para_idx, current_heading)
            para_idx += 1
        elif sec.get("type") == "page":
            # 页面标记不改变段落计数
            pass
    return heading_map


def split_text_semantic(
    text: str,
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
    sections: list[dict[str, Any]] | None = None,
    doc_title: str = "",
) -> list[Chunk]:
    """按语义边界（标题/段落/句子）和 token 数切分文本。

    策略：
    1. 先按段落切分，保留段落结构。
    2. 利用 PDF 标题层级作为硬分块边界。
    3. 对每个段落，按句子切分。
    4. 将句子组合成 chunk，保证 token 数不超过 chunk_size。
    5. 相邻 chunk 之间保留 overlap（按 token 数计算）。
    6. 每个 chunk 注入标题上下文前缀。

    Args:
        text: 原始文本
        chunk_size: 每块最大 token 数
        chunk_overlap: 块间重叠 token 数
        sections: PDF 解析出的 sections 列表（含 heading/paragraph 信息）
        doc_title: 文档标题，用于上下文前缀

    Returns:
        Chunk 列表
    """
    chunk_size = chunk_size or settings.chunk_size
    chunk_overlap = chunk_overlap if chunk_overlap is not None else settings.chunk_overlap

    if not text or not text.strip():
        return []

    # 构建标题映射
    heading_map: dict[int, str] = {}
    if sections:
        heading_map = _build_heading_map(sections)

    paragraphs = _split_into_paragraphs(text)
    if not paragraphs:
        paragraphs = [text.strip()]

    chunks: list[Chunk] = []
    current_chunk_sentences: list[str] = []
    current_chunk_tokens = 0
    current_chunk_paragraph_index = 0
    current_heading = ""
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

        chunks.append(
            Chunk(
                content=content,
                metadata={
                    "paragraph_index": current_chunk_paragraph_index,
                    "sentence_start": sentence_index - len(current_chunk_sentences),
                    "sentence_end": sentence_index - 1,
                    "token_count": _count_tokens(content),
                    "heading": heading or None,
                },
            )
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
                    chunks.append(
                        Chunk(
                            content=_heading_prefix(current_heading) + fragment,
                            metadata={
                                "paragraph_index": para_idx,
                                "sentence_start": sent_idx,
                                "sentence_end": sent_idx,
                                "token_count": end - start,
                                "truncated": True,
                                "heading": current_heading or None,
                            },
                        )
                    )
                    start = end
                current_chunk_sentences = []
                current_chunk_tokens = 0
                continue

            # 超过 chunk_size → flush
            if (
                current_chunk_tokens + sentence_tokens > chunk_size
                and current_chunk_sentences
            ):
                _flush_chunk(force=True, heading=current_heading)
                current_chunk_paragraph_index = para_idx
                # 重新获取当前标题（可能已经变了）
                current_heading = heading_map.get(para_idx, current_heading)

            current_chunk_sentences.append(sentence)
            current_chunk_tokens += sentence_tokens

    # flush 最后一块
    _flush_chunk(force=True, heading=current_heading)

    return chunks


# 保留旧接口
def split_text(
    text: str, chunk_size: int | None = None, chunk_overlap: int | None = None
) -> list[str]:
    chunks = split_text_semantic(text, chunk_size, chunk_overlap)
    return [c.content for c in chunks]
