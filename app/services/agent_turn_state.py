"""一次问答回合的状态：预算、台账、证据与停止策略（P0-1）。

背景：`run_agent_loop` 里此前同时存在 7 个彼此独立的计数器——墙钟、token、
轮数、同参重复、单工具总量、同域名抓取、零结果轮数、连续失败——它们散在
不同位置各自 `break` / `continue`，阈值语义还不一致（最明显的一条：被拦下
没执行的调用也计入用量，上限会提前到来）。用户可见的刹车说明同样散在循环
里，同一件事有三种说法。

本模块把"这一轮还能不能搜、要不要停"收敛成唯一事实源：循环只问 TurnState，
不再自己维护计数。分层参照成熟 Agent 框架（turn / step + 可插拔策略），但不照抄它的
插件树——这里就是普通对象 + 纯判定方法，好测、好读。

三条约定：
- 只有**实际执行**的工具调用才计入预算，被拒的调用不烧次数；
- 拒绝必须给出"原因 + 替代动作"，回喂模型时是结构化 JSON；
- 所有用户可见的说明由本模块产出，循环只负责下发。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

# 检索类工具：零结果熔断只对它们生效（读全文/列文献成功即视为有产出）。
DEFAULT_RETRIEVAL_TOOLS = frozenset({"search_knowledge", "search_web_papers"})
# 计入「检索次数池 / 台账」的工具：比熔断范围多一个通用网页搜索——它同样会
# 被反复换词调用，只是零结果熔断的判据（题录质量）不适用于它。
DEFAULT_POOL_TOOLS = DEFAULT_RETRIEVAL_TOOLS | {"search_web"}

# 单工具总量超限时的"下一步该干什么"提示：只写替代动作，不写次数规则
# （次数已经在拒绝原因里，重复表述会让模型把两句话当成两个约束）。
_TOOL_LIMIT_HINTS: dict[str, str] = {
    # 领域中性（2026-12-13）：不再硬引导去调外部文献工具（企业核查模式没有它）
    "search_knowledge": (
        "本地知识库检索已达本轮上限，请改用 read_document 按页精读已定位文档，"
        "或基于已有资料直接作答。"
    ),
    "fetch_web_page": "请停止继续抓取网页，基于已获得的信息直接作答或生成文件。",
}


def _host_of(url: Any) -> str:
    """取 URL 的 host（小写）；非法/空 URL 返回空串，绝不让解析异常穿出。"""
    try:
        return (urlparse(str(url or "")).hostname or "").lower()
    except Exception:  # noqa: BLE001 —— 纯展示/计数用途，解析失败按无域名处理
        return ""


_NORMALIZE_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def normalize_query(text: Any) -> str:
    """检索词的归一化形态：小写、去空白与标点。

    只做**保守**归一化（大小写 / 空格 / 标点），不做同义词或实体集合匹配——
    后者容易把「A 和 B 的对比」误判成重复，宁可漏判也不能拦掉真正不同的检索。
    """
    return _NORMALIZE_RE.sub("", str(text or "").casefold())


def _query_terms(arguments: Mapping[str, Any]) -> list[str]:
    """从工具参数里取全部检索词（queries 数组 + query 单值），保序去空。"""
    raw: list[str] = []
    queries = arguments.get("queries")
    if isinstance(queries, (list, tuple)):
        raw.extend(str(item) for item in queries)
    single = arguments.get("query")
    if single:
        raw.append(str(single))
    terms: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = item.strip()
        key = normalize_query(text)
        if not text or key in seen:
            continue
        seen.add(key)
        terms.append(text)
    return terms


def _clip_line(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class TurnBudget:
    """一次回合的硬约束。全部由调用方从配置/模式预设算好再传进来。

    语义统一为"0 = 不限制"，不再有 None / 负数 / inf 三种写法混用；
    截止时间用 inf 表示不限（与既有 `budget_s` 口径一致）。
    """

    max_steps: int = 100
    deadline_s: float = float("inf")
    # 剩余时间降到该值就收走工具、只许作答（由调用方按总预算缩放后传入）
    force_answer_remaining_s: float = 75.0
    token_cap: int = 0
    # 任务级检索次数池（P0-3）：所有检索类工具共享的总次数；0 = 不限制。
    search_pool: int = 0
    per_tool_limits: Mapping[str, int] = field(default_factory=dict)
    loop_window: int = 6
    loop_threshold: int = 3
    fetch_domain_limit: int = 3
    no_progress_limit: int = 2
    retrieval_tools: frozenset[str] = DEFAULT_RETRIEVAL_TOOLS
    pool_tools: frozenset[str] = DEFAULT_POOL_TOOLS


@dataclass
class ToolAdmission:
    """单个工具调用的准入结论。

    `reason` 回喂模型（结构化失败内容）；`user_notice` / `model_notice` 是
    给人和给模型的说明，只在需要时产出（重复调用只提示第一次）。
    """

    allow: bool
    reason: str | None = None
    user_notice: str | None = None
    model_notice: str | None = None
    disable_tool: bool = False


@dataclass
class StopDecision:
    """一轮的停止/收工具结论。

    `stop=True` 表示不再调用模型（时间用尽）；`force_answer=True` 表示这一轮
    仍作答但不再给工具（预算见底）。`model_notice` 由循环在合适位置注入，
    绝不能插在 assistant(tool_calls) 与 tool 结果之间。
    """

    stop: bool = False
    force_answer: bool = False
    reason: str = "final_answer"
    notice: str | None = None
    model_notice: str | None = None


@dataclass
class EvidenceDelta:
    """一轮工具执行后的证据增量（喂给 TurnState 判断"有没有进展"）。"""

    retrieval_attempted: bool = False
    evidence: int = 0
    other: bool = False


class TurnState:
    """一次回合的全部可变状态：预算时钟、调用台账、证据与停止判定。

    生命周期 = 一次 `run_agent_loop`；不跨请求复用（跨轮续跑用快照）。
    """

    def __init__(
        self,
        budget: TurnBudget,
        *,
        started: float,
        pause_tracker: dict[str, float] | None = None,
    ) -> None:
        self.budget = budget
        self._started = started
        self._pause = pause_tracker if pause_tracker is not None else {}
        # None = 预算未触发；"time" / "token" = 已收工具只许作答
        self.forced: str | None = None
        # 已收回的工具：既从 schema 移除，也在执行层拒绝（此前只有前者）
        self.disabled: set[str] = set()
        # 台账：只记实际执行的调用
        self.tool_counts: dict[str, int] = {}
        self.domain_counts: dict[str, int] = {}
        # 循环检测窗口：记所有尝试（含被拒），否则模型一直重试会绕开检测
        self.recent_sigs: list[str] = []
        # 已提示过的键（重复调用/收工具只提示一次）
        self.notified: set[str] = set()
        self.no_progress_rounds = 0
        self.no_progress_tripped = False
        self.failed_streak = 0
        self.denied = 0
        # 检索台账（P0-3）：归一化关键词 → 首次搜它的工具；以及池用量与证据量
        self.searched: dict[str, str] = {}
        # 每个关键词已经拿到过多少条证据：只有"有结果"的词才算搜过——上次空手
        # 而归的词允许重试（来源可能恢复），否则一次抖动就把这个词永久锁死。
        self.searched_evidence: dict[str, int] = {}
        self.searches_used = 0
        self.evidence_total = 0

    # ------------------------------------------------------------------
    # 时钟
    # ------------------------------------------------------------------

    def elapsed_s(self) -> float:
        """已耗时（扣除用户确认/选择等非执行等待）。"""
        return time.perf_counter() - self._started - float(self._pause.get("total", 0.0))

    def remaining_s(self) -> float:
        return self.budget.deadline_s - self.elapsed_s()

    # ------------------------------------------------------------------
    # 轮次判定
    # ------------------------------------------------------------------

    def begin_round(self) -> StopDecision:
        """模型调用前的判定：时间到就停；快见底就收工具。"""
        if self.elapsed_s() >= self.budget.deadline_s:
            return StopDecision(stop=True, reason="budget_exceeded")
        if (
            self.forced is None
            and self.remaining_s() <= self.budget.force_answer_remaining_s
        ):
            self.forced = "time"
            return StopDecision(
                force_answer=True,
                reason="budget_forced",
                model_notice=(
                    "时间预算即将耗尽，请立即基于已有信息输出最终结果，不要再调用工具。"
                ),
                notice="时间预算即将耗尽，已收起工具，准备基于已有信息作答。",
            )
        return StopDecision()

    def after_llm(self, total_tokens: int) -> StopDecision | None:
        """模型调用后的 token 止损：到量收工具。未到量返回 None。"""
        if self.forced is not None or self.budget.token_cap <= 0:
            return None
        if total_tokens < self.budget.token_cap:
            return None
        self.forced = "token"
        return StopDecision(
            force_answer=True,
            reason="token_budget_forced",
            model_notice=(
                "Token 预算已耗尽，请立即基于已有信息输出最终结果，不要再调用工具。"
            ),
            notice="Token 预算已用完，已收起工具，准备基于已有信息作答。",
        )

    def final_reason(self) -> str:
        """模型自己停止时的 stopped_reason（保持既有字符串，兼容前端与观测）。"""
        if self.forced == "token":
            return "token_budget_forced"
        if self.forced == "time":
            return "budget_forced"
        return "final_answer"

    # ------------------------------------------------------------------
    # 调用准入
    # ------------------------------------------------------------------

    def admit(self, name: str, arguments: dict[str, Any] | None) -> ToolAdmission:
        """执行前的准入判定：能不能调、不能调时给模型什么理由。

        顺序：已收回 → 同参重复 → 同域名抓取 → 单工具总量。
        先判已收回，避免模型无视"工具没了"继续硬发时又被执行。
        """
        args = arguments if isinstance(arguments, dict) else {}
        signature = (
            f"{name}|{json.dumps(args, sort_keys=True, ensure_ascii=False)[:400]}"
        )
        prior = self.recent_sigs[-self.budget.loop_window :].count(signature)
        self.recent_sigs.append(signature)

        if name in self.disabled:
            return self._deny(
                f"{name} 本轮已被收回，不要再次调用；请基于已有信息作答或改用其他工具。"
            )

        if prior >= self.budget.loop_threshold - 1:
            self.disabled.add(name)
            first = self._first_notice(f"repeat:{name}")
            return self._deny(
                f"重复调用已被拦截：{name} 用相同参数已是第 "
                f"{self.budget.loop_threshold} 次。请更换参数/换工具，或直接基于已有资料作答。",
                disable=True,
                user_notice=(
                    f"{name} 被重复调用相同参数，已停止继续检索，"
                    "改用其他策略或直接基于已有信息作答。"
                    if first
                    else None
                ),
                model_notice=(
                    f"检测到 {name} 被重复调用（相同参数第 "
                    f"{self.budget.loop_threshold} 次），该工具已被暂时收走。"
                    "请换一种策略，或直接基于已有资料输出最终结果。"
                    if first
                    else None
                ),
            )

        if name == "fetch_web_page":
            host = _host_of(args.get("url"))
            if host and self.domain_counts.get(host, 0) >= self.budget.fetch_domain_limit:
                self.disabled.add(name)
                return self._deny(
                    f"同一域名 {host} 已抓取 {self.budget.fetch_domain_limit} 次（上限），"
                    "该工具已收回，请基于已有信息作答。",
                    disable=True,
                    user_notice=(
                        f"同一域名已抓取 {self.budget.fetch_domain_limit} 次，"
                        "已停止继续抓取该站点。"
                    ),
                )

        limit = self.budget.per_tool_limits.get(name)
        if limit is not None and self.tool_counts.get(name, 0) >= limit:
            self.disabled.add(name)
            hint = _TOOL_LIMIT_HINTS.get(name, "请基于已有信息直接作答。")
            return self._deny(
                f"本次任务已执行 {limit} 次 {name}（上限 {limit}），该工具已被收回。"
                + hint,
                disable=True,
                user_notice=f"{name} 已执行 {limit} 次达到上限，已停止继续调用。",
            )

        if name in self.budget.pool_tools:
            # 任务级检索池：所有检索工具共享，用完一起收回（P0-3）
            if (
                self.budget.search_pool > 0
                and self.searches_used >= self.budget.search_pool
            ):
                self.disabled.update(self.budget.pool_tools)
                first = self._first_notice("search_pool")
                return self._deny(
                    f"本次任务的检索次数已用完（{self.budget.search_pool} 次），"
                    "检索工具已收回。请基于已有资料作答；证据不足就如实说明。",
                    disable=True,
                    user_notice=(
                        f"检索次数已达本次任务上限（{self.budget.search_pool} 次），"
                        "已停止检索。"
                        if first
                        else None
                    ),
                    model_notice=(
                        f"本任务检索次数已用完（{self.budget.search_pool} 次），"
                        "不要再检索；请基于已有资料输出最终结果。"
                        if first
                        else None
                    ),
                )
            # 台账命中：同一批关键词（仅大小写/空格/标点不同）且上次**拿到了结果**
            # 时不再重新执行；上次零结果的词允许重试（来源可能已恢复）。
            terms = _query_terms(args)
            if terms and all(
                self.searched_evidence.get(normalize_query(term), 0) > 0
                for term in terms
            ):
                return self._deny(
                    "这些关键词已经搜过（结果就在上下文里），不要重复检索；"
                    "请直接基于已有结果作答，或换一个真正不同的角度。",
                    user_notice="这几个关键词刚搜过，已跳过重复检索。",
                )

        return ToolAdmission(allow=True)

    # ------------------------------------------------------------------
    # 记账
    # ------------------------------------------------------------------

    def record(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        ok: bool,
        payload: Any,
        result_count: int | None,
    ) -> EvidenceDelta:
        """登记一次**已执行**的调用，返回本轮证据增量。

        `result_count` 由调用方的展示口径提供（None = 该工具没有"条数"概念）。
        零结果熔断仍按"条目数"判，P0-3 再升级成"可用证据"。
        """
        self.tool_counts[name] = self.tool_counts.get(name, 0) + 1
        if name == "fetch_web_page":
            host = _host_of((arguments or {}).get("url"))
            if host:
                self.domain_counts[host] = self.domain_counts.get(host, 0) + 1

        delta = EvidenceDelta()
        if not ok:
            return delta
        count = int(result_count or 0)
        if name in self.budget.retrieval_tools:
            delta.retrieval_attempted = True
            delta.evidence = count
        else:
            delta.other = True
        if name in self.budget.pool_tools:
            # 台账记账：池用量 + 关键词（归一化后去重，保留首次搜它的工具名）
            self.searches_used += 1
            for term in _query_terms(arguments or {}):
                key = normalize_query(term)
                self.searched.setdefault(key, name)
                if count > 0:
                    self.searched_evidence[key] = (
                        self.searched_evidence.get(key, 0) + count
                    )
            self.evidence_total += count
        else:
            self.evidence_total += 1  # 读全文/列文献/执行成功：算一份产出
        # 子智能体（P2）：把子循环搜过的关键词并进父台账，避免父级重复检索。
        # 不计入父级检索池——子循环已有自己的预算，重复计费会双重惩罚。
        if name == "spawn_subagent" and isinstance(payload, dict):
            for term in payload.get("searched_queries") or []:
                key = normalize_query(term)
                if key:
                    self.searched.setdefault(key, "subagent")
        return delta

    def end_round(self, delta: EvidenceDelta, *, round_ok: bool) -> list[StopDecision]:
        """轮末结算：零结果熔断 + 连续失败提示。返回要注入的说明（可能为空）。"""
        notices: list[StopDecision] = []
        if delta.retrieval_attempted:
            if delta.evidence > 0:
                self.no_progress_rounds = 0
            elif not delta.other:
                self.no_progress_rounds += 1

        if (
            not self.no_progress_tripped
            and self.budget.no_progress_limit > 0
            and self.no_progress_rounds >= self.budget.no_progress_limit
        ):
            self.no_progress_tripped = True
            self.disabled.update(self.budget.retrieval_tools)
            notices.append(
                StopDecision(
                    model_notice=(
                        f"连续 {self.no_progress_rounds} 轮检索无新结果，已停用检索工具"
                        "（search_knowledge / search_web_papers），请基于已有信息直接作答；"
                        "证据不足就如实说明，不要继续换词搜索。"
                    ),
                    notice=(
                        f"连续 {self.no_progress_rounds} 轮检索没有新进展，已停止检索，"
                        "转为基于已有信息作答。"
                    ),
                )
            )

        self.failed_streak = 0 if round_ok else self.failed_streak + 1
        if self.failed_streak >= 2:
            notices.append(
                StopDecision(
                    model_notice=(
                        "检测到工具连续调用失败，请停止重试同类操作：改用其他工具，"
                        "或直接基于已有资料给出结论。"
                    ),
                )
            )
        return notices

    # ------------------------------------------------------------------
    # 观测
    # ------------------------------------------------------------------

    def state_line(self) -> str:
        """给模型看的一行状态（≤200 字）：还能搜几次、已有哪些证据、哪些词搜过。

        每轮在开始前注入（原地替换上一条，不在上下文里叠加）。模型因此知道
        "自己已经做到哪一步"，不需要靠反复搜索来试探——这是 P0-3 的核心。
        没有检索活动时返回空串，不占 token。
        """
        if not self.searches_used and not self.evidence_total:
            return ""
        pieces: list[str] = []
        if self.budget.search_pool > 0:
            pieces.append(f"检索 {self.searches_used}/{self.budget.search_pool} 次")
        else:
            pieces.append(f"已检索 {self.searches_used} 次")
        pieces.append(f"可用证据 {self.evidence_total} 条")
        if self.searched:
            words = "、".join(list(self.searched)[-4:])
            pieces.append(f"已搜过：{words}（别重复搜）")
        if self.budget.deadline_s != float("inf"):
            pieces.append(f"剩余 {max(0, int(self.remaining_s()))}s")
        return _clip_line("本轮状态：" + " · ".join(pieces), 200)

    def snapshot(self) -> dict[str, Any]:
        """落库用快照：本轮实际用了哪些工具、被拒几次、为什么收工具。"""
        return {
            "forced": self.forced,
            "tool_counts": dict(self.tool_counts),
            "domains": dict(self.domain_counts),
            "denied": self.denied,
            "no_progress_rounds": self.no_progress_rounds,
            "disabled": sorted(self.disabled),
            "searches_used": self.searches_used,
            "searched_queries": list(self.searched),
            "evidence_total": self.evidence_total,
        }

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _deny(
        self,
        reason: str,
        *,
        disable: bool = False,
        user_notice: str | None = None,
        model_notice: str | None = None,
    ) -> ToolAdmission:
        self.denied += 1
        return ToolAdmission(
            allow=False,
            reason=reason,
            user_notice=user_notice,
            model_notice=model_notice,
            disable_tool=disable,
        )

    def _first_notice(self, key: str) -> bool:
        """同一个键只提示第一次；后续重复不再刷屏。"""
        if key in self.notified:
            return False
        self.notified.add(key)
        return True
