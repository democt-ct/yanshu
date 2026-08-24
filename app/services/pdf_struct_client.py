"""marker sidecar（pdf-struct）客户端与块映射。

后端契约（sidecar 需安装 marker 后单独部署，见 docs/DESIGN-multimodal-parsing.md §4）：
    POST {PDF_STRUCT_BASE_URL}/parse   multipart: file=<pdf 二进制>
    200 -> {"metadata": {"title": ..., ...},
            "blocks": [{"kind": ..., "text": ..., "page": 1}, ...]}

kind ∈ {heading, text, table, figure, formula, ref}。本模块负责把该契约映射回
ParsedDocument；map_struct_to_parsed 为纯函数，可脱离 marker 独立单测。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx

from app.services.document_parser import ParsedDocument

logger = logging.getLogger(__name__)

VALID_KINDS = {"heading", "text", "table", "figure", "formula", "ref"}


def parse_with_pdf_struct(
    file_path: Path,
    base_url: str,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """调用 pdf-struct 服务解析 PDF，返回结构化 payload。"""
    with file_path.open("rb") as fh, httpx.Client(timeout=timeout) as client:
        response = client.post(
            f"{base_url.rstrip('/')}/parse",
            files={"file": (file_path.name, fh, "application/pdf")},
        )
        response.raise_for_status()
        return response.json()


def map_struct_to_parsed(payload: dict[str, Any]) -> ParsedDocument:
    """把 pdf-struct 的 blocks 契约映射为 ParsedDocument。

    表格/图/公式作为带 kind 的段落 section 输出，供分块器按原子块处理；
    参考文献段同样带 kind="ref"，供检索侧降权（后续版本使用）。
    """
    metadata: dict[str, Any] = dict(payload.get("metadata") or {})
    sections: list[dict[str, Any]] = []
    text_parts: list[str] = []

    for block in payload.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("kind", "text")
        if kind not in VALID_KINDS:
            kind = "text"
        text = (block.get("text") or "").strip()
        if not text:
            continue
        sec: dict[str, Any] = {
            "type": "heading" if kind == "heading" else "paragraph",
            "text": text,
            "kind": kind,
        }
        if block.get("page"):
            sec["page"] = int(block["page"])
        sections.append(sec)
        text_parts.append(text)

    parsed = ParsedDocument(
        text="\n\n".join(text_parts),
        metadata=metadata,
        sections=sections,
    )
    if not parsed.text.strip():
        raise ValueError("pdf-struct 返回结果为空")
    return parsed
