"""工具结果定型（1A）：把各工具返回值压成统一的展示结构。

为什么放在后端：实时工具卡与历史轨迹必须看到同一份数据；前端只按
``type`` 套模板，不再各自猜 JSON 结构。结构保持小（每条最多 8 项、文本
最多 1200 字），因为它会随消息 ``meta.trace`` 落库。

家族（8 + 1）：
    list      检索/清单（search_knowledge / search_web_papers / list_documents）
    document  精读（read_document）
    web       网页（fetch_web_page）
    image     看图（analyze_image）
    exec      执行（run_code / run_shell）
    saved     保存确认（save_note / save_to_library / move_documents / export_citation）
    artifact  产物结构（read_artifact）
    meta      元信息（ask_user / load_skill / read_skill_file / load_tools）
    subagent  子智能体（spawn_subagent）
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

TEXT_LIMIT = 1200
ITEM_LIMIT = 8

_SOURCE_LABELS = {
    "openalex": "OpenAlex",
    "semantic_scholar": "Semantic Scholar",
    "crossref": "Crossref",
    "searx": "SearXNG",
    "xmol": "X-MOL",
}

# 有这些键说明工具确实产出了内容；只有 error 时按失败渲染。
_DATA_KEYS = (
    "papers",
    "matches",
    "documents",
    "content",
    "full_text",
    "stdout",
    "description",
    "pages",
    "bibtex",
    "files",
    "loaded",
    "saved",
    "moved",
    "note_id",
    "summary",
)


def _clip(value: Any, limit: int = TEXT_LIMIT) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _pick(payload: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _items(payload: dict[str, Any], key: str) -> list[Any]:
    value = payload.get(key)
    return value if isinstance(value, list) else []


def source_status_note(payload: dict[str, Any]) -> str:
    """检索来源失败/登录态失效压成一行：用户能看到"为什么结果少"。"""
    expired = payload.get("auth_expired") or []
    if isinstance(expired, list) and expired:
        names = [_SOURCE_LABELS.get(str(item), str(item)) for item in expired[:3]]
        return "来源登录态失效：" + "、".join(names) + "（需重新绑定）"
    unavailable = payload.get("unavailable_sources") or []
    if not isinstance(unavailable, list) or not unavailable:
        return ""
    parts: list[str] = []
    for item in unavailable[:4]:
        if isinstance(item, dict):
            source = _SOURCE_LABELS.get(
                str(item.get("id") or ""), str(item.get("id") or "来源")
            )
            parts.append(f"{source}（{item.get('status') or '不可用'}）")
        else:
            parts.append(str(item))
    return "来源不可用：" + "、".join(parts) if parts else ""


def _item(
    title: str,
    meta: str = "",
    detail: str = "",
    url: str = "",
    badge: str = "",
    document_id: str = "",
) -> dict[str, str]:
    row = {"title": _clip(title, 200)}
    if meta:
        row["meta"] = _clip(meta, 120)
    if detail:
        row["detail"] = _clip(detail, 300)
    if url:
        row["url"] = str(url)[:500]
    if badge:
        row["badge"] = _clip(badge, 20)
    if document_id:
        row["document_id"] = str(document_id)[:64]
    return row


def _error_render(payload: dict[str, Any], ok: bool) -> dict[str, Any] | None:
    error = _pick(payload, "error", "message")
    if not ok or payload.get("ok") is False:
        return {
            "type": "error",
            "title": "执行失败",
            "text": _clip(error or "工具执行失败", 600),
        }
    if error and not any(key in payload for key in _DATA_KEYS):
        return {"type": "error", "title": "执行失败", "text": _clip(error, 600)}
    return None


def _render_list(tool: str, payload: dict[str, Any]) -> dict[str, Any]:
    if tool == "search_web_papers":
        rows = [
            _item(
                _pick(paper, "title") or "(无标题)",
                meta=" · ".join(
                    str(part)
                    for part in (
                        paper.get("year") or "",
                        paper.get("venue") or "",
                        f"中科院{paper.get('cas_zone')}区"
                        if paper.get("cas_zone")
                        else "",
                        f"IF {paper.get('impact_factor')}"
                        if paper.get("impact_factor")
                        else "",
                    )
                    if part
                ),
                detail=_pick(paper, "abstract"),
                url=_pick(paper, "url", "doi"),
            )
            for paper in _items(payload, "papers")[:ITEM_LIMIT]
            if isinstance(paper, dict)
        ]
        title = f"论文检索 · {len(_items(payload, 'papers'))} 篇"
    elif tool == "search_knowledge":
        rows = []
        for match in _items(payload, "matches")[:ITEM_LIMIT]:
            if not isinstance(match, dict):
                continue
            meta_bits = []
            if match.get("chunk_index") is not None:
                meta_bits.append(f"第 {match.get('chunk_index')} 段")
            if match.get("score") is not None:
                with contextlib.suppress(TypeError, ValueError):
                    meta_bits.append(f"相关度 {float(match['score']):.2f}")
            rows.append(
                _item(
                    _pick(match, "doc_title", "title") or "(未命名文献)",
                    meta=" · ".join(meta_bits),
                    detail=_pick(match, "content", "text"),
                    document_id=str(match.get("document_id") or ""),
                )
            )
        title = f"本地检索 · {len(_items(payload, 'matches'))} 条"
    elif tool == "search_web":
        rows = [
            _item(
                _pick(row, "title") or "(无标题)",
                meta="",
                detail=_pick(row, "snippet"),
                url=_pick(row, "url"),
            )
            for row in _items(payload, "results")[:ITEM_LIMIT]
            if isinstance(row, dict)
        ]
        title = f"网页搜索 · {len(_items(payload, 'results'))} 条"
    else:  # list_documents
        rows = []
        for doc in _items(payload, "documents")[:ITEM_LIMIT]:
            if not isinstance(doc, dict):
                continue
            meta_bits = [
                str(part)
                for part in (
                    doc.get("file_type") or "",
                    doc.get("year") or "",
                )
                if part
            ]
            rows.append(
                _item(
                    _pick(doc, "title", "filename") or "(未命名文献)",
                    meta=" · ".join(meta_bits),
                    badge="本轮附件" if doc.get("attached") else "",
                    document_id=str(doc.get("id") or ""),
                )
            )
        title = f"文献清单 · {len(_items(payload, 'documents'))} 篇"
    render: dict[str, Any] = {"type": "list", "title": title, "items": rows}
    note = source_status_note(payload)
    if note:
        render["note"] = note
    if not rows:
        render["empty"] = "结果为空（0 条）"
    return render


def _render_document(payload: dict[str, Any]) -> dict[str, Any]:
    if not payload.get("found"):
        return {
            "type": "error",
            "title": "精读未找到",
            "text": _clip(_pick(payload, "error") or "文献不存在或尚未解析", 400),
        }
    chars = payload.get("chars")
    meta = f"{chars} 字" if chars else ""
    if payload.get("truncated"):
        meta = (meta + " · 已截断").strip(" ·")
    return {
        "type": "document",
        "title": _pick(payload, "title") or "文献全文",
        "meta": meta,
        "text": _clip(payload.get("full_text")),
        "document_id": str(payload.get("document_id") or ""),
    }


def _render_web(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "web",
        "title": _pick(payload, "title") or _pick(payload, "final_url", "url"),
        "url": _pick(payload, "final_url", "url"),
        "meta": f"HTTP {payload.get('status')}" if payload.get("status") else "",
        "text": _clip(payload.get("content")),
        "note": "正文已截断" if payload.get("truncated") else "",
    }


def _render_image(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "image",
        "title": "图片理解",
        "meta": _pick(payload, "model"),
        "text": _clip(
            _pick(payload, "description", "content", "text")
            or _pick(payload, "error")
        ),
    }


def _render_exec(tool: str, payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("background"):
        return {
            "type": "exec",
            "title": "后台执行中",
            "meta": f"job {str(payload.get('job_id') or '')[:8]}",
            "terminal": "",
            "note": str(payload.get("note") or "用 job_status 查看结果"),
        }
    exit_code = payload.get("exit_code")
    timed_out = bool(payload.get("timed_out"))
    if timed_out:
        title = "执行超时"
    elif exit_code not in (0, None):
        title = "执行失败"
    else:
        title = "执行完成"
    output = "\n".join(
        part for part in (str(payload.get("stdout") or "").rstrip(),
                          str(payload.get("stderr") or "").rstrip()) if part
    )
    render: dict[str, Any] = {
        "type": "exec",
        "title": title,
        "exit_code": exit_code,
        "terminal": _clip(output, 4000),
        "artifacts": [
            {
                "filename": str(art.get("filename") or ""),
                "url": str(art.get("url") or ""),
                "size_bytes": int(art.get("size_bytes") or 0),
            }
            for art in _items(payload, "artifacts")[:5]
            if isinstance(art, dict) and art.get("filename")
        ],
    }
    if payload.get("duration_ms") is not None:
        render["meta"] = f"{int(payload['duration_ms'])}ms"
    if payload.get("error"):
        render["note"] = _clip(payload.get("error"), 300)
    return render


def _render_job(payload: dict[str, Any]) -> dict[str, Any]:
    if str(payload.get("status") or "") == "done":
        render = _render_exec("run_shell", payload)
        render["title"] = "后台任务完成" if render["title"] == "执行完成" else render["title"]
        return render
    return {
        "type": "exec",
        "title": "后台任务运行中",
        "meta": f"job {str(payload.get('job_id') or '')[:8]}",
        "terminal": _clip(payload.get("stdout"), 4000),
        "note": str(payload.get("note") or "稍后再查，或等待"),
    }


def _render_saved(tool: str, payload: dict[str, Any]) -> dict[str, Any]:
    if tool == "export_citation":
        text = (
            f"BibTeX\n{_pick(payload, 'bibtex')}\n\n"
            f"GB/T 7714\n{_pick(payload, 'gbt7714')}"
        )
        return {"type": "saved", "title": "引用格式", "text": _clip(text, 1600)}
    if tool == "save_note":
        tags = payload.get("tags") or []
        return {
            "type": "saved",
            "title": "已保存笔记",
            "text": f"《{_pick(payload, 'title') or '未命名笔记'}》"
            + (f" · 标签：{'、'.join(str(t) for t in tags[:5])}" if tags else ""),
        }
    if tool == "save_to_library":
        return {
            "type": "saved",
            "title": "已入库",
            "text": _pick(payload, "message") or "已存入个人文献库",
        }
    return {  # move_documents
        "type": "saved",
        "title": "已归类",
        "text": f"{payload.get('moved') or 0} 篇 → {_pick(payload, 'library') or '未分类'}",
    }


def _render_artifact(payload: dict[str, Any]) -> dict[str, Any]:
    if not payload.get("found"):
        return {
            "type": "error",
            "title": "产物不存在",
            "text": _clip(_pick(payload, "error") or "产物文件不存在", 400),
        }
    pages = _items(payload, "pages")
    items = [
        _item(
            f"第 {page.get('page')} 页 · {_pick(page, 'title') or '(空页)'}",
            detail="；".join(str(t) for t in (page.get("texts") or [])[:3]),
        )
        for page in pages[:ITEM_LIMIT]
        if isinstance(page, dict)
    ]
    render: dict[str, Any] = {
        "type": "artifact",
        "title": _pick(payload, "filename") or "产物结构",
        "artifact_url": _pick(payload, "url"),
        "meta": " · ".join(
            str(part)
            for part in (
                _pick(payload, "type"),
                f"{payload.get('total_pages')} 页"
                if payload.get("total_pages")
                else "",
            )
            if part
        ),
        "items": items,
    }
    if not items:
        render["text"] = _clip(payload.get("preview") or "没有可展示的结构")
    return render


def _render_meta(tool: str, payload: dict[str, Any]) -> dict[str, Any]:
    if tool == "load_tools":
        loaded = [str(name) for name in (payload.get("loaded") or [])]
        return {
            "type": "meta",
            "title": "加载工具",
            "text": "已加载：" + ("、".join(loaded) if loaded else "无")
            + ("；未识别：" + "、".join(map(str, payload.get("unknown") or []))
               if payload.get("unknown") else ""),
        }
    if tool == "load_skill":
        return {
            "type": "meta",
            "title": f"加载技能：{_pick(payload, 'skill') or ''}",
            "text": _clip(payload.get("content"), 600),
        }
    if tool == "read_skill_file":
        files = [str(item.get("path")) for item in payload.get("files") or []
                 if isinstance(item, dict)]
        return {
            "type": "meta",
            "title": "技能文件",
            "text": "、".join(files[:8]) or "（无文件）",
        }
    return {  # ask_user 等交互工具
        "type": "meta",
        "title": "用户回复",
        "text": _clip(
            payload.get("answer")
            or payload.get("choice")
            or _pick(payload, "question")
            or json.dumps(payload, ensure_ascii=False)
        ),
    }


def _render_artifacts_list(payload: dict[str, Any]) -> dict[str, Any]:
    rows = [
        _item(
            item.get("filename") or "(未命名产物)",
            meta=" · ".join(
                str(part)
                for part in (
                    item.get("type") or "",
                    f"{item.get('size_bytes')} B" if item.get("size_bytes") else "",
                    str(item.get("created_at") or "")[:10],
                )
                if part
            ),
            url=item.get("url") or "",
        )
        for item in _items(payload, "artifacts")[:ITEM_LIMIT]
        if isinstance(item, dict)
    ]
    render: dict[str, Any] = {
        "type": "list",
        "title": f"历史产物 · {payload.get('count', len(rows))} 个",
        "items": rows,
    }
    if payload.get("note"):
        render["note"] = str(payload["note"])
    if not rows:
        render["empty"] = "还没有生成过产物"
    return render


def _render_subagent(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "subagent",
        "title": _pick(payload, "title") or "子任务",
        "meta": " · ".join(
            str(part)
            for part in (
                f"{payload.get('rounds')} 轮" if payload.get("rounds") else "",
                f"{payload.get('used_tokens')} tokens"
                if payload.get("used_tokens")
                else "",
            )
            if part
        ),
        "text": _clip(payload.get("summary")),
        "artifacts": [
            {
                "filename": str(art.get("filename") or ""),
                "url": str(art.get("url") or ""),
                "size_bytes": int(art.get("size_bytes") or 0),
            }
            for art in _items(payload, "artifacts")[:5]
            if isinstance(art, dict) and art.get("filename")
        ],
    }


def _render_render_preview(payload: dict[str, Any]) -> dict[str, Any]:
    """render_preview：文档真实渲染的逐页缩略图（工具卡里直接看页面）。"""
    if not payload.get("ok", True):
        return {
            "type": "error",
            "title": "渲染预览失败",
            "text": _clip(payload.get("error") or "渲染失败"),
        }
    pages = [p for p in _items(payload, "pages") if isinstance(p, dict)]
    return {
        "type": "gallery",
        "title": f"页面渲染 · {payload.get('total_pages') or len(pages)} 页",
        "items": [
            {
                "title": f"第 {int(p.get('page') or 0)} 页",
                "image_url": str(p.get("url") or ""),
            }
            for p in pages[:20]
        ],
    }


_BUILDERS = {
    "search_knowledge": lambda payload: _render_list("search_knowledge", payload),
    "search_web_papers": lambda payload: _render_list("search_web_papers", payload),
    "search_web": lambda payload: _render_list("search_web", payload),
    "list_documents": lambda payload: _render_list("list_documents", payload),
    "read_document": _render_document,
    "fetch_web_page": _render_web,
    "analyze_image": _render_image,
    "run_code": lambda payload: _render_exec("run_code", payload),
    "run_shell": lambda payload: _render_exec("run_shell", payload),
    "save_note": lambda payload: _render_saved("save_note", payload),
    "save_to_library": lambda payload: _render_saved("save_to_library", payload),
    "move_documents": lambda payload: _render_saved("move_documents", payload),
    "export_citation": lambda payload: _render_saved("export_citation", payload),
    "read_artifact": _render_artifact,
    "list_artifacts": _render_artifacts_list,
    "render_preview": _render_render_preview,
    "manage_custom_tool": lambda payload: _render_meta("manage_custom_tool", payload),
    "job_status": _render_job,
    "load_tools": lambda payload: _render_meta("load_tools", payload),
    "load_skill": lambda payload: _render_meta("load_skill", payload),
    "read_skill_file": lambda payload: _render_meta("read_skill_file", payload),
    "ask_user": lambda payload: _render_meta("ask_user", payload),
    "search_conversation_history": lambda payload: _render_meta(
        "search_conversation_history", payload
    ),
    "spawn_subagent": _render_subagent,
}


def build_tool_render(
    tool_name: str, payload: Any, *, ok: bool = True
) -> dict[str, Any]:
    """把工具结果转成前端可渲染的定型结构（未知工具退化为纯文本）。"""
    data = payload if isinstance(payload, dict) else {}
    error = _error_render(data, ok)
    if error is not None:
        return error
    builder = _BUILDERS.get(tool_name)
    if builder is not None:
        return builder(data)
    return {
        "type": "meta",
        "title": tool_name or "执行结果",
        "text": _clip(json.dumps(data, ensure_ascii=False), 800),
    }
