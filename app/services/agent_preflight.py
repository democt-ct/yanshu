"""工作模式（Agent）开工前的澄清门（P0-2，2026-11-16）。

背景：真实运行中用户只输入「nh1」三个字符，Agent 没有任何上下文判断，
直接跑了 12 轮/286 秒/11 万 token 的工具检索，最后仍答"无法确定"。
入口先问一句，比跑满预算更省用户时间，也更诚实。

设计原则：
- 只拦"没有历史、没有挂载文献、且信息量极低"的输入（孤立英文/型号 token、
  无上文的指代词）；
- 有历史轮次或已挂载文献一律放行（此时"它/这个/继续"是有指代的）；
- 寒暄、能力询问、正常长度的指令放行——不因"短"就反问，避免误伤"做PPT"这类命令；
- 纯函数、零 IO、确定性，便于单元测试。
"""

from __future__ import annotations

import re

# 寒暄/致谢：直接正常回应，不做澄清
_GREETING_RE = re.compile(
    r"^(你好|您好|嗨|哈喽|hi|hello|hey|在吗|在么|谢谢|感谢|"
    r"早上好|下午好|晚上好|ok|okay|好的|收到)[!！。.~～\s]*$",
    re.IGNORECASE,
)

# 孤立英文 token：nh1 / ORTHOC3 / YOLOv8 / 10.1109 等
_BARE_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._\-/@]{1,23}$")

# 指代词：没有上文时无法确定对象
_PRONOUN_RE = re.compile(
    r"(它|他|她|这个|那个|这些|那些|上述|前面|刚才|该|此|这篇|那篇|上面|文中|图里)"
)

_TRAILING_PUNCT = "?？。.!！~～,，;；:： \t"

# 指代类问题超过该长度时通常自带足够信息（"这篇文章的损失函数为什么用 focal loss"）
_MAX_PRONOUN_QUERY_CHARS = 12

# 「不检索，直接做」类显式指令（2026-11-19）：用户明确说不要检索/联网时，
# 入口收走检索类工具，模型只能直接生成——此前提示词拦不住，实测 8 分钟任务
# 里模型仍在反复检索（用户原话"不需要检索文献，直接用 python-pptx 写脚本生成"）。
# 只认显式否定（不需要/不用/不要/无需/别/先别/不 + 检索/搜索/查资料等，
# 动词后允许"了"这类完成态后缀，"别搜了"也要命中）；
# "直接生成"这类无否定词的说法不拦（"直接做个综述"可能恰恰要检索，误伤更贵）。
_NO_RETRIEVAL_RE = re.compile(
    r"(?:不需要|不用|不要|无需|先别|别|不)"
    r"[要去先再进行]{0,2}"
    r"(?:检索|搜索|搜|查|找|联网|调研)"
    r"了?"
)


def preflight_clarification(
    query: str,
    *,
    has_history: bool,
    has_documents: bool,
) -> str | None:
    """判断工作模式是否应先澄清；返回澄清话术，None 表示可以直接开工。

    Args:
        query: 用户当前输入。
        has_history: 会话里是否已有历史轮次（含记忆卡/近期消息）。
        has_documents: 当前会话是否挂载了文献（conversation.document_ids）。
    """
    text = (query or "").strip()
    if not text or has_history or has_documents:
        return None

    core = text.rstrip(_TRAILING_PUNCT).strip()
    if not core or _GREETING_RE.match(core):
        return None

    # 孤立的英文/型号 token：库里可能是图注里的模块名，但没有上下文无从下手
    if _BARE_TOKEN_RE.match(core):
        return (
            f"你只发了「{core}」，我还不确定它指的是哪篇文献、哪张图里的模块，"
            "还是某个模型/指标名。请补充论文标题或截图，或先把 PDF 拖进输入框再问；"
            f"也可以直接说「在《某论文》的图 N 里，{core} 是什么」。"
        )

    compact = re.sub(r"\s+", "", core)
    if _PRONOUN_RE.search(core) and len(compact) <= _MAX_PRONOUN_QUERY_CHARS:
        return "你提到的指代对象目前没有上文，能说明具体是哪篇文献或哪个方法吗？"

    return None


# 「不检索，直接做」命中后要从本轮工具集收走的检索类工具。
# fetch_web_page / analyze_image 不算检索（用户主动给链接/图片时仍可用）；
# spawn_subagent 的子任务全是检索精读，一并收走。
RETRIEVAL_TOOLS_TO_BLOCK = frozenset(
    {
        "search_knowledge",
        "search_web_papers",
        "read_document",
        "list_documents",
        "spawn_subagent",
    }
)


def no_retrieval_directive(query: str) -> bool:
    """用户是否明确要求本轮不检索（"不需要检索文献，直接生成"类指令）。

    纯函数、零 IO；命中后调用方收走 RETRIEVAL_TOOLS_TO_BLOCK 并在时间线
    亮一行说明，用户看得到、下一轮不延续（工具只在单轮请求内收走）。
    """
    return bool(_NO_RETRIEVAL_RE.search(query or ""))
