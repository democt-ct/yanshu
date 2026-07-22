"""Wiki Markdown 处理工具。"""

import re
from datetime import UTC, datetime

LINK_PATTERN = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")


def extract_wiki_links(content: str) -> list[str]:
    """从 Markdown 内容中提取 [[双向链接]] 指向的页面标题。"""
    return [match[0].strip() for match in LINK_PATTERN.findall(content)]


def slugify(text: str) -> str:
    """生成 URL 友好的 slug。"""
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[-\s]+", "-", text)
    return text[:200]


_FRONTMATTER_RE = re.compile(r"^---\s*\n.*?\n---\s*\n", re.DOTALL)

_BASIC_INFO_SECTION_RE = re.compile(r"^## 基本信息\s*\n.*?(?=^## |\Z)", re.DOTALL | re.MULTILINE)


def strip_wiki_frontmatter(content: str) -> str:
    """剥离 Wiki 页的 YAML frontmatter 与元数据型"基本信息"节，只保留正文知识部分。

    进 prompt 或向量化前调用，避免 source_path、日期等噪声被编码进向量或注入上下文。
    "基本信息"节仅当其内容是来源类型/原文位置等元数据罗列时才移除。
    """
    stripped = _FRONTMATTER_RE.sub("", content, count=1)
    match = _BASIC_INFO_SECTION_RE.search(stripped)
    if match and ("原文位置" in match.group(0) or "来源类型" in match.group(0)):
        stripped = stripped[: match.start()] + stripped[match.end() :]
    return stripped.strip()


def render_markdown_html(content: str) -> str:
    """将 Markdown 渲染为 HTML，使用 python-markdown 库。

    先剥离 YAML frontmatter，再将 [[Wiki双向链接]] 转换为标准 Markdown 链接，
    最后交由 markdown 库处理。
    支持粗体、斜体、行内代码、有序/无序列表、代码块、表格等完整 Markdown 语法。
    """
    import markdown as _markdown

    # 剥离 YAML frontmatter（--- 包裹的开头块），否则会被渲染成 <hr> + 裸文本
    stripped = _FRONTMATTER_RE.sub("", content, count=1)

    # 将 [[目标]] 或 [[目标|显示文本]] 转换为标准 Markdown 链接
    def _wiki_link_repl(match: re.Match) -> str:
        target = match.group(1).strip()
        display = (match.group(2) or target).strip()
        target_slug = slugify(target)
        return f"[{display}](/wiki/pages/{target_slug})"

    processed = LINK_PATTERN.sub(_wiki_link_repl, stripped)

    return _markdown.markdown(
        processed,
        extensions=["fenced_code", "tables", "sane_lists"],
    )


def now_iso() -> str:
    """返回当前 UTC 时间 ISO 格式。"""
    return datetime.now(UTC).strftime("%Y-%m-%d")
