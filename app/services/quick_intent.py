"""快速问答的「轻工具」意图识别（纯函数）。

动作类小需求（导出引用 / 存笔记 / 读全文 / 列文献）在快速问答里直接
用受限工具集做掉，不切工作模式、不弹确认；其余问题保持纯 RAG 秒级响应。
判定用正则，命中即走轻工具通道——宁可多做一次轻动作，也不让用户为了
一个"导出引用"切模式。
"""

import re

_ACTION_PATTERNS = re.compile(
    r"导出|引用格式|bibtex|gb/?t\s*7714|参考文献格式|"
    r"存(到|进)?笔记|保存(为|成)?笔记|记(到|进)笔记|"
    r"读(一下|读|一遍)|打开这(篇|份)|看看这(篇|份)|全文|"
    r"列(一下|出|个)|有哪些文献|我的文献|文献列表",
    re.IGNORECASE,
)

# 用户贴了链接：读网页是只读小动作，走轻工具通道（fetch_web_page），
# 不要让快速问答只看链接文字瞎猜。
_URL_PATTERN = re.compile(r"https?://[^\s，。；、）)】]+", re.IGNORECASE)


def needs_quick_tools(query: str) -> bool:
    """问题是否属于「轻工具动作类」（导出/笔记/精读/列文献）。"""
    return bool(_ACTION_PATTERNS.search(query or ""))


def query_has_url(query: str) -> bool:
    """问题里是否带 http(s) 链接（贴链接总结/读网页）。"""
    return bool(_URL_PATTERN.search(query or ""))
