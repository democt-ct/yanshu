"""Workflow 注册表：把"遇到某类问题时的固定流程"声明成可触发的条目。

一个 workflow = 触发词 + 流程提示词（注入系统提示）+ 菜单展示信息。
触发方式两种（同一份注册表）：
- 斜杠命令：/精读 …（菜单选中后插入命令）
- 自然语言：消息命中 triggers 关键词自动走该流程（快速问答命中会自动转工作模式）

新增流程只在这里加一条定义，无需改路由/前端逻辑。
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class WorkflowSpec:
    key: str            # 稳定标识（日志/观测用）
    name: str           # 展示名，如"精读卡"
    command: str        # 斜杠命令词（不带 /），如"精读"
    triggers: tuple[str, ...]  # 自然语言触发词
    description: str    # 菜单副标题
    prompt: str         # 注入系统提示的流程提示词
    tool_names: tuple[str, ...] | None = None  # 命中时限制可用工具（None=不限制）


DEEP_READ_CARD = WorkflowSpec(
    key="deep_read_card",
    name="精读卡",
    command="精读",
    triggers=("精读卡", "精读这篇", "精读一下", "帮我精读", "读一下这篇", "帮我读这篇"),
    description="结构化精读一篇文献：问题/方法/数据/结论/局限/可复用点",
    prompt=(
        "【工作流：精读卡】对指定文献做结构化精读，回答必须使用以下固定小节（Markdown 二级标题）：\n"
        "## 研究问题\n## 方法\n## 数据与实验\n## 主要结论\n## 局限\n## 可复用点\n"
        "执行要求：\n"
        "1) 先定位文献：用户若附带文献用它；否则用 list_documents / search_knowledge "
        "按标题或主题找到最匹配的一篇，并在开头一行写明文献标题与来源。\n"
        "2) 只用 list_documents / read_document（全文最多读一次）；不要联网检索、不要用 search_knowledge、不要加载技能；若库里没有匹配文献，直接说明并结束，不要反复搜索。\n"
        "3) 每节 3-5 条要点，保留原文的方法名与关键数值；原文没写的写“原文未提及”，不要编造。\n"
        "4) 最后一句话总评（是否值得复现/借鉴）。\n"
        "5) 不要复述工具调用过程，不要使用 emoji。"
        "6) 若全文不可读，退而用 search_knowledge 按文献标题检索其片段，基于片段输出并在小节标题后标注（基于片段）；确实没有片段就直说，不要编造。\n"
    ),
    tool_names=("list_documents", "read_document", "search_knowledge", "save_note"),
)

_WORKFLOWS: dict[str, WorkflowSpec] = {
    "deep_read_card": DEEP_READ_CARD,
}

# 斜杠命令词 → workflow
_COMMAND_INDEX: dict[str, WorkflowSpec] = {
    wf.command: wf for wf in _WORKFLOWS.values()
}


def resolve_workflow(token: str | None) -> WorkflowSpec | None:
    """按斜杠命令词精确匹配（用于 /精读 形式）。"""
    if not token:
        return None
    return _COMMAND_INDEX.get(token.strip())


def match_workflow(query: str | None) -> WorkflowSpec | None:
    """自然语言触发：命中任一 trigger 即返回对应 workflow（含 /命令 形式）。"""
    text = (query or "").strip()
    if not text:
        return None
    # 斜杠形式：/精读 xxx 或 /精读
    slash = re.match(r"^/([^\s]+)", text)
    if slash:
        wf = resolve_workflow(slash.group(1))
        if wf is not None:
            return wf
    for wf in _WORKFLOWS.values():
        if any(trigger in text for trigger in wf.triggers):
            return wf
    return None


def strip_workflow_prefix(query: str, wf: WorkflowSpec) -> str:
    """去掉消息开头的 /命令，留下真正的任务文本；空则原样返回。"""
    text = (query or "").strip()
    prefix = f"/{wf.command}"
    if text.startswith(prefix):
        rest = text[len(prefix):].strip()
        return rest or text
    return text


def workflow_catalog() -> list[dict[str, str]]:
    """斜杠菜单数据源（与技能目录同构）。"""
    return [
        {
            "name": wf.command,
            "label": wf.description,
            "kind": "workflow",
            "key": wf.key,
        }
        for wf in _WORKFLOWS.values()
    ]
