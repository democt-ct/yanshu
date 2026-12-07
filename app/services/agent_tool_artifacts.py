"""Agent 产物文件名校验与零依赖结构解析（PPTX 形状版式 + 文本预览）。"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

# 产物文件名安全规则：允许 Unicode 字母数字（含中文），拒绝路径分隔符/控制字符。
SAFE_ARTIFACT_NAME = re.compile(r"^[\w.\-()（）\[\]【】 ]{1,150}$", re.UNICODE)
# run_id（登记 URL 中的目录段）：系统生成的 12 位 hex，不放宽
RUN_ID_RE = re.compile(r"^[0-9a-f]{12}$")


def is_safe_artifact_filename(name: str) -> bool:
    """产物文件名安全判定（登记/下载共用）：允许中文等 Unicode 文件名。

    首字符必须是字母数字（挡住纯标点/空格开头），".." 路径穿越显式拒绝。
    """
    return (
        bool(name)
        and bool(SAFE_ARTIFACT_NAME.match(name))
        and name[0].isalnum()
        and ".." not in name
    )


def _parse_pptx_layout(zf: Any, slide_names: list[str], max_pages: int) -> list[dict[str, Any]]:
    """解析每页形状布局（批次D）：近似版式预览的数据源。

    零依赖：ElementTree 读 slide XML，位置从 xfrm（EMU）归一化为页面百分比。
    """
    ns_a = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    ns_p = "{http://schemas.openxmlformats.org/presentationml/2006/main}"

    cx, cy = 12192000.0, 6858000.0  # 默认 16:9
    try:
        pres = ET.fromstring(zf.read("ppt/presentation.xml"))
        sld_sz = pres.find(f"{ns_p}sldSz")
        if sld_sz is not None:
            cx = float(sld_sz.get("cx") or cx)
            cy = float(sld_sz.get("cy") or cy)
    except Exception:  # noqa: BLE001 —— 尺寸读不到用默认
        pass

    def _pct(v: float, total: float) -> float:
        return round(v / total * 100.0, 1) if total else 0.0

    def _first_color(el: Any) -> str:
        for node in el.iter():
            if node.tag.endswith("}srgbClr"):
                val = node.get("val") or ""
                if val:
                    return f"#{val}"
        return ""

    layouts: list[dict[str, Any]] = []
    for name in slide_names[:max_pages]:
        blocks: list[dict[str, Any]] = []
        try:
            root = ET.fromstring(zf.read(name))
        except Exception:  # noqa: BLE001 —— 坏页跳过
            layouts.append({"page": len(layouts) + 1, "blocks": []})
            continue
        sp_tree = root.find(f"{ns_p}cSld/{ns_p}spTree")
        if sp_tree is None:
            layouts.append({"page": len(layouts) + 1, "blocks": []})
            continue
        for shape in list(sp_tree):
            tag = shape.tag.rsplit("}", 1)[-1]
            kind = None
            if tag == "sp":
                texts = [t.text.strip() for t in shape.iter(f"{ns_a}t") if t.text and t.text.strip()]
                kind = "text" if texts else "shape"
            elif tag == "pic":
                kind = "image"
            elif tag == "graphicFrame":
                gd = shape.find(f".//{ns_a}graphicData")
                uri = gd.get("uri") if gd is not None else ""
                kind = "chart" if "chart" in uri else "table"
            else:
                continue
            xfrm = shape.find(f".//{ns_p}xfrm") if tag == "graphicFrame" else shape.find(f".//{ns_a}xfrm")
            off = xfrm.find(f"{ns_a}off") if xfrm is not None else None
            ext = xfrm.find(f"{ns_a}ext") if xfrm is not None else None
            if off is None or ext is None:
                continue
            x = _pct(float(off.get("x") or 0), cx)
            y = _pct(float(off.get("y") or 0), cy)
            w = _pct(float(ext.get("cx") or 0), cx)
            h = _pct(float(ext.get("cy") or 0), cy)
            if w <= 0 or h <= 0 or w > 105 or h > 105:
                continue
            block: dict[str, Any] = {"t": kind, "x": x, "y": y, "w": w, "h": h}
            if kind == "text":
                texts = [t.text.strip() for t in shape.iter(f"{ns_a}t") if t.text and t.text.strip()]
                block["text"] = " ".join(texts)[:60]
            if kind in ("text", "shape"):
                color = _first_color(shape.find(f"{ns_p}spPr") or shape)
                if color:
                    block["color"] = color
            blocks.append(block)
        layouts.append({"page": len(layouts) + 1, "blocks": blocks})
    return layouts


def extract_artifact_structure(path: Path, max_pages: int = 20) -> dict[str, Any]:
    """产物结构解析（预览面板/read_artifact 共用；零新依赖：pptx 即 zip+xml）。"""
    suffix = path.suffix.lower()
    if suffix == ".pptx":
        pages: list[dict[str, Any]] = []
        total = 0
        layout: list[dict[str, Any]] = []
        with zipfile.ZipFile(path) as zf:
            slide_names = [
                n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)
            ]
            total = len(slide_names)
            slide_names.sort(key=lambda n: int(re.search(r"(\d+)", n).group(1)))
            layout = _parse_pptx_layout(zf, slide_names, max_pages)
            for name in slide_names[:max_pages]:
                xml = zf.read(name).decode("utf-8", "ignore")
                texts = [t.strip() for t in re.findall(r"<a:t>([^<]*)</a:t>", xml) if t.strip()]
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
            "layout": layout,
        }
    text = path.read_text(encoding="utf-8", errors="ignore")[:4000]
    return {"filename": path.name, "type": suffix.lstrip("."), "preview": text}
