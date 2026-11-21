"""文档真实渲染（2026-11-19）：沙箱 soffice 转图 → app 侧缓存 → 缩略图 URL。

背景：沙箱此前无中文字体/LibreOffice，智能体生成 PPT 后只能做几何检查
（坐标越界/重叠），版式实际效果要用户打开才发现；右侧产物预览也只有文字。
现在渲染成逐页 PNG：模型用 analyze_image"看图"自检，右侧产物格直接显示
真实页面缩略图（ZCode 式）。

缓存：<upload_dir>/sandbox/<user>/<run>/.thumbs/<key>/p<N>.png；
原文件 mtime 参与 key 的元信息，文件更新后自动重渲染。
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

# 渲染后缓存的目录名（隐藏目录，不会被 _collect_artifacts/产物列表收录）
_THUMB_DIR = ".thumbs"
# 沙箱 soffice 首次启动较慢 + 多页转换；超时给足
_RENDER_TIMEOUT_S = 150.0


def render_cache_dir(
    user_id: Any, run_id: str, filename: str, *, mtime: float
) -> Path:
    """缩略图缓存目录：同一产物同一版本复用；文件名/mtime 变化 => 新目录。"""
    digest = hashlib.sha1(f"{filename}|{int(mtime)}".encode()).hexdigest()[:12]
    upload = Path(get_settings().upload_dir)
    return upload / "sandbox" / str(user_id) / run_id / _THUMB_DIR / digest


def cached_thumbs(cache_dir: Path) -> list[Path]:
    """已缓存的页面 PNG（按页码排序）；空列表表示尚未渲染。"""
    if not cache_dir.is_dir():
        return []
    return sorted(
        cache_dir.glob("p*.png"),
        key=lambda p: int(p.stem[1:] or 0),
    )


async def render_document_pages(
    *,
    workspace: str,
    filename: str,
    cache_dir: Path,
    width: int = 1024,
) -> dict[str, Any]:
    """调沙箱 /render 渲染文档并把每页 PNG 落盘缓存。

    返回 {ok, total_pages, pages: [{page, path, width, height}], error?}。
    已有缓存直接复用（不重复调用 soffice）。
    """
    existing = cached_thumbs(cache_dir)
    if existing:
        return {
            "ok": True,
            "total_pages": len(existing),
            "pages": [
                {"page": int(p.stem[1:] or 0), "path": str(p), "width": 0, "height": 0}
                for p in existing
            ],
            "cached": True,
        }

    settings = get_settings()
    payload = {"workspace": workspace, "filename": filename, "width": int(width)}
    try:
        async with httpx.AsyncClient(timeout=_RENDER_TIMEOUT_S) as client:
            resp = await client.post(
                f"{settings.sandbox_url}/render",
                headers={"X-Sandbox-Token": settings.sandbox_token},
                json=payload,
            )
    except httpx.HTTPError as exc:
        logger.warning("render sandbox unreachable error=%s", exc)
        return {"ok": False, "error": "渲染服务不可达（沙箱未启动或网络异常）"}
    if resp.status_code == 404:
        return {"ok": False, "error": "沙箱不支持渲染（镜像未更新到新版）"}
    if resp.status_code != 200:
        return {"ok": False, "error": f"渲染服务返回 HTTP {resp.status_code}"}
    try:
        data = resp.json()
    except ValueError:
        return {"ok": False, "error": "渲染服务响应不可解析"}
    if not data.get("ok"):
        return {"ok": False, "error": str(data.get("error") or "渲染失败")}

    import base64

    cache_dir.mkdir(parents=True, exist_ok=True)
    pages: list[dict[str, Any]] = []
    for item in data.get("pages") or []:
        page_no = int(item.get("page") or 0)
        if page_no <= 0:
            continue
        raw = base64.b64decode(item.get("png_b64") or "")
        if not raw:
            continue
        path = cache_dir / f"p{page_no}.png"
        path.write_bytes(raw)
        pages.append(
            {
                "page": page_no,
                "path": str(path),
                "width": int(item.get("width") or 0),
                "height": int(item.get("height") or 0),
            }
        )
    if not pages:
        return {"ok": False, "error": "渲染结果为空"}
    logger.info(
        "artifact rendered workspace=%s filename=%s pages=%d ms=%s",
        workspace,
        filename,
        len(pages),
        data.get("duration_ms"),
    )
    return {"ok": True, "total_pages": len(pages), "pages": pages, "cached": False}


async def workspace_files(workspace: str) -> dict[str, Any]:
    """沙箱工作区第一层文件列表（右侧「文件」tab）。"""
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{settings.sandbox_url}/workspace/list",
                headers={"X-Sandbox-Token": settings.sandbox_token},
                json={"workspace": workspace},
            )
    except httpx.HTTPError as exc:
        logger.warning("workspace list sandbox unreachable error=%s", exc)
        return {"ok": False, "error": "沙箱不可达", "files": []}
    if resp.status_code != 200:
        return {"ok": False, "error": f"HTTP {resp.status_code}", "files": []}
    try:
        return resp.json()
    except ValueError:
        return {"ok": False, "error": "响应不可解析", "files": []}


async def read_workspace_file(
    workspace: str, name: str, *, max_chars: int = 20000
) -> dict[str, Any]:
    """读取工作区文件内容（文本/图片 base64）；供右侧「文件」tab 预览。"""
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{settings.sandbox_url}/workspace/read",
                headers={"X-Sandbox-Token": settings.sandbox_token},
                json={"workspace": workspace, "name": name, "max_chars": max_chars},
            )
    except httpx.HTTPError as exc:
        logger.warning("workspace read sandbox unreachable error=%s", exc)
        return {"ok": False, "error": "沙箱不可达"}
    if resp.status_code != 200:
        return {"ok": False, "error": f"HTTP {resp.status_code}"}
    try:
        return resp.json()
    except ValueError:
        return {"ok": False, "error": "响应不可解析"}


def workspace_thumb_dir(user_id: Any, conversation_id: Any, name: str, mtime: int) -> Path:
    """工作区文件缩略图缓存目录（与产物 thumbs 分开，但复用渲染服务）。"""
    digest = hashlib.sha1(f"{name}|{int(mtime)}".encode()).hexdigest()[:12]
    upload = Path(get_settings().upload_dir)
    return (
        upload
        / "sandbox"
        / str(user_id)
        / f"conv-{conversation_id}"
        / _THUMB_DIR
        / digest
    )
