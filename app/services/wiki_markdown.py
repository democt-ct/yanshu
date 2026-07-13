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


def render_markdown_html(content: str) -> str:
    """将 Markdown 渲染为 HTML（简单实现，后续可替换为 markdown 库）。"""
    import html

    escaped = html.escape(content)
    # 代码块
    escaped = re.sub(
        r"```(.*?)```",
        lambda m: f"<pre><code>{m.group(1).strip()}</code></pre>",
        escaped,
        flags=re.S,
    )
    # 标题
    for level in range(6, 0, -1):
        escaped = re.sub(
            rf"^({'#' * level}) (.+)$",
            rf"<h{level}>\2</h{level}>",
            escaped,
            flags=re.M,
        )

    # Wiki 双向链接：[[标题]] 或 [[标题|显示文本]]
    def _wiki_link_repl(match: re.Match) -> str:
        target = match.group(1).strip()
        display = (match.group(2) or target).strip()
        target_slug = slugify(target)
        return f'<a href="/wiki/pages/{target_slug}">{display}</a>'

    escaped = LINK_PATTERN.sub(_wiki_link_repl, escaped)

    # 列表项
    escaped = re.sub(r"^- (.+)$", r"<li>\1</li>", escaped, flags=re.M)
    # 段落
    paragraphs = escaped.split("\n\n")
    wrapped = []
    for p in paragraphs:
        p = p.strip()
        if p and not p.startswith("<"):
            p = f"<p>{p}</p>"
        wrapped.append(p)
    return "\n\n".join(wrapped)


def now_iso() -> str:
    """返回当前 UTC 时间 ISO 格式。"""
    return datetime.now(UTC).strftime("%Y-%m-%d")
