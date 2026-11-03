"""Workflow → Agent 升级判定（PLAN 阶段 4.1）。

判定是**纯函数**：输入意图计划与原始问题，输出（是否升级、命中信号列表）。
三类升级信号：

1. 开放式：需要模型自己决定"看哪些论文、抽什么字段"（如"这个领域用了哪些数据集"）；
2. 多步串行：需要"检索→精读→再检索→综合"的跨文献任务，固定剧本覆盖不了；
3. 自评不通过：Workflow 跑完自评证据不足 → 升级（PLAN §7-4 待拍板，
   由 `AGENT_ESCALATION_SELF_EVAL_ENABLED` 控制，默认关闭）。

当前接线状态：聊天主链路**尚未**调用本判定（升级执行路径待 §7-4 定案）；
先落地判定器 + 测试锁定，供评测第四桶（该升级未升级）与后续接线复用。
"""

from __future__ import annotations

import os
import re
from typing import Any

# 开放式问题的典型问法：答案散布在多篇文献里，需要模型自主决定阅读范围
_OPEN_ENDED_PATTERNS = re.compile(
    r"(用了哪些|有哪些)(数据集| benchmarks?|指标|方法|模型|技术)"
    r"|(数据集|benchmark)有哪些|综述|对比分析|演进历程|发展脉络|研究现状",
    re.IGNORECASE,
)

# 跨文献串行信号：需要先读多篇再综合
_CROSS_DOC_PATTERNS = re.compile(r"这几(篇|个)|这些文献|两篇|三篇|多篇|分别|都用了|各自的")

# 自评兜底信号开关（§7-4 待拍板；默认关闭 = 不引入行为变化）
_SELF_EVAL_ENABLED = "AGENT_ESCALATION_SELF_EVAL_ENABLED"


def should_escalate_to_agent(
    *,
    query: str,
    plan: Any | None = None,
    document_ids: list[Any] | None = None,
    self_eval_passed: bool | None = None,
    self_eval_enabled: bool | None = None,
) -> tuple[bool, list[str]]:
    """判定一次问答是否应升级为 Agent 循环。

    Returns:
        (是否升级, 命中的信号名列表)。信号名：open_ended / cross_doc / self_eval_failed。
    """
    signals: list[str] = []
    text = (query or "").strip()

    # 信号 1：开放式
    if text and _OPEN_ENDED_PATTERNS.search(text):
        signals.append("open_ended")

    # 信号 2：多步串行——挂载多篇文献且问题指向跨文献综合
    if (document_ids and len(document_ids) >= 2 and text
            and _CROSS_DOC_PATTERNS.search(text)):
        signals.append("cross_doc")

    # 信号 3：自评不通过（默认关闭，待 §7-4 拍板）
    enabled = (
        self_eval_enabled
        if self_eval_enabled is not None
        else os.environ.get(_SELF_EVAL_ENABLED, "").lower() in {"1", "true", "yes"}
    )
    if enabled and self_eval_passed is False:
        signals.append("self_eval_failed")

    return (bool(signals), signals)
