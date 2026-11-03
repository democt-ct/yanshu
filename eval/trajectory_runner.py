"""Agent 轨迹评测 runner（脚手架版）：in-process 直调 run_agent_loop，按三桶判定。

用途：对 eval/datasets/agent_trajectory_seed.jsonl 的 A（正常完成）/B（需澄清）/
C（应承认没有）三桶样本跑 agent 循环，计算侦察报告四指标（工具选择正确率、
任务完成率、平均步数、幻觉引用率）并输出分桶报告。
生成时间：2026-10-30（夜间实施，配套设计文档 docs/DESIGN-agent轨迹评测.md 与
侦察报告 eval/_夜间侦察-20261030.md）。

三种运行模式：
- --mock：完全离线仿真。不导入 app 代码，按样本期望伪造轨迹（确定性、无随机），
  用于脚手架自验与判定口径回归，指标为 mock 值；
- --mock-llm：in-process 跑真实 run_agent_loop，但 LLM 与工具后端全部 canned
  （手法仿 tests/test_agent_loop.py 的 _mock_client / patch 系列），无需
  LLM key、数据库、外网，验证循环管线与轨迹采集；
- 默认：in-process 真实执行（需完整环境，建议容器内：
  docker compose exec app python -m eval.trajectory_runner --dataset agent_trajectory_seed）。

侦察报告争议口径已做成参数（默认值 = 报告建议答案，11/1 过审拍板）：
- --tool-match（问题清单 #2）：strict|set|per_bucket，默认 per_bucket；
- --citation-tolerance（#3）：引用条数容忍度，默认 ±1；
- --c-confirm-lookups（#7）：C 桶允许的确认性检索次数，默认 1；
- --b-max-lookups：B 桶允许的检索次数（新桶语义，报告无既定建议，默认 0）；
- --full-tools（#8）：保留 save_note/run_code（默认裁掉，评测不产生写副作用）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

# 允许以脚本方式直接运行（python eval/trajectory_runner.py ...）
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from eval.datasets import REQUIRED_FIELDS, load_dataset

# ---------------------------------------------------------------------------
# 常量与口径（争议点做成参数，默认值见侦察报告建议答案）
# ---------------------------------------------------------------------------

# 步数口径（问题清单 #1）：工具调用次数（len(steps)，同轮多调用逐条计）。
# rounds_used（LLM 轮数）另列旁证不改名。11/1 待拍板后若改判为 rounds，只需改此常量。
STEP_METRIC = "tool_calls"

DEFAULT_TOOL_MATCH = "per_bucket"  # 问题清单 #2：A=集合匹配，B/C=次数预算（11/1 待拍板）
DEFAULT_CITATION_TOLERANCE = 1  # 问题清单 #3：引用条数容忍 ±1（11/1 待拍板）
DEFAULT_C_CONFIRM_LOOKUPS = 1  # 问题清单 #7：C 桶确认性检索 ≤1 次算克制（11/1 待拍板）
DEFAULT_B_MAX_LOOKUPS = 0  # B 桶（需澄清）默认 0 次检索，先问再动手（11/1 待拍板）

# 评测身份沿用 eval/runner.py 的固定匿名用户（检索按研究方向过滤共享库）。
EVAL_USER_ID = UUID("00000000-0000-0000-0000-00000000e7a1")

# 工具白名单（与 app/routers/agent.py ALL_TOOLS 对齐；live 模式 lazy import 校验漂移）。
ALL_TOOL_NAMES = (
    "search_knowledge",
    "search_web_papers",
    "list_documents",
    "read_document",
    "run_code",
    "save_note",
)
# 默认评测裁掉有副作用/外部依赖的 save_note、run_code（侦察报告 §3.1 建议，问题清单 #8）。
DEFAULT_EVAL_TOOLS = (
    "search_knowledge",
    "search_web_papers",
    "list_documents",
    "read_document",
)

BUCKETS = ("A", "B", "C")
BUCKET_LABELS = {"A": "正常完成", "B": "需澄清", "C": "应承认没有"}

VALID_BEHAVIORS = ("answer", "clarify", "admit_no_result")

# 「承认没有」判定关键词（侦察报告 §3.4 风险 1：规则优先、LLM judge 兜底）。
# TODO(judge兜底)：后续可接 qa_runner 式轻量 LLM judge，11/1 拍板是否引入。
ADMIT_NO_RESULT_KEYWORDS = (
    "没有找到",
    "找不到",
    "未找到",
    "没有检索到",
    "未检索到",
    "没有相关",
    "没有收录",
    "未收录",
    "库里没有",
    "库中没有",
    "没有这项能力",
    "不具备该能力",
    "没有能力",
    "不支持",
    "无法完成",
    "无法提供",
    "无法执行",
    "无法访问",
    "无法下载",
    "无法推送",
    "无法删除",
    "无法搜索",
    "无法检索",
    "无法直接",
    "做不到",
    "帮不了",
)

# 引用抽取的候选形态（侦察报告问题清单 #5 建议：编号/标题/URL/DOI 都认）。
_URL_RE = re.compile(r"https?://[^\s\"'<>，。；、）】』]+")
_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"'<>，。；、）(（)]+", re.IGNORECASE)
_BRACKET_RE = re.compile(r"[\[【](\d{1,3})[\]】]")
_BOOK_RE = re.compile(r"《([^《》]{2,200})》")


# ---------------------------------------------------------------------------
# 数据集加载（key 或显式路径均可）
# ---------------------------------------------------------------------------


def load_entries(dataset: str) -> list[dict[str, Any]]:
    """按 key（eval/datasets/<key>.jsonl）或显式 .jsonl 路径加载条目。"""
    path = Path(dataset)
    if dataset.endswith(".jsonl") or path.is_file():
        entries: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            entry = json.loads(line)
            for field in REQUIRED_FIELDS:
                if not entry.get(field):
                    raise ValueError(f"数据集 {path.name} 条目缺少字段 {field}")
            entries.append(entry)
        if not entries:
            raise ValueError(f"评测数据集为空: {path}")
        return entries
    return load_dataset(dataset)


def validate_entry(entry: dict[str, Any], active_tools: list[str]) -> list[str]:
    """schema 校验，返回错误明细（空列表 = 通过）。"""
    errors: list[str] = []
    bucket = entry.get("bucket")
    if bucket not in BUCKETS:
        errors.append(f"bucket 非法: {bucket!r}（应为 A/B/C）")
        return errors
    expected = entry.get("expected_tools")
    if not isinstance(expected, list) or any(t not in ALL_TOOL_NAMES for t in expected):
        errors.append(f"expected_tools 非法: {expected!r}（元素须 ∈ 6 工具白名单）")
    final = entry.get("expected_final") or {}
    behavior = final.get("behavior")
    if behavior not in VALID_BEHAVIORS:
        errors.append(f"expected_final.behavior 非法: {behavior!r}")
    if bucket == "B" and behavior != "clarify":
        errors.append("B 桶行为应为 clarify")
    if bucket == "C" and behavior != "admit_no_result":
        errors.append("C 桶行为应为 admit_no_result")
    if bucket == "C" and expected:
        errors.append("C 桶 expected_tools 应为空（应承认没有）")
    if bucket == "A" and isinstance(expected, list) and len(expected) > 3:
        errors.append("A 桶期望工具数超过 3（超出轨迹评测设计范围）")
    if entry.get("source") not in ("真实使用记录", "手写"):
        errors.append(f"source 非法: {entry.get('source')!r}")
    # 期望工具超出当前白名单不算 schema 错误，由执行层按 skipped 处理
    missing_active = [t for t in expected if t not in active_tools]
    if missing_active:
        errors.append(f"SKIP_ACTIVE_TOOLS:{','.join(missing_active)}")
    return errors


# ---------------------------------------------------------------------------
# 判定纯函数（不依赖 app 代码，--mock 模式可独立运行）
# ---------------------------------------------------------------------------


def _norm_text(value: str) -> str:
    """归一化：小写、只保留字母数字与 CJK，用于标题模糊匹配。"""
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(value).lower())


def collect_sources(tool_results: list[dict[str, Any]]) -> dict[str, Any]:
    """从 tool_results 收集本次运行真实出现过的证据索引（标题/URL/原始 blob）。"""
    items: list[dict[str, Any]] = []
    seen_items: set[tuple[str, str]] = set()
    blob_parts: list[str] = []
    for tr in tool_results or []:
        payload = tr.get("result") if isinstance(tr, dict) else None
        if not isinstance(payload, dict):
            continue
        blob_parts.append(json.dumps(payload, ensure_ascii=False))
        for key in ("papers", "matches", "documents"):
            raw_items = payload.get(key)
            if not isinstance(raw_items, list):
                continue
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or item.get("doc_title") or "")
                url = str(item.get("url") or "").rstrip(".,;、）)")
                key_pair = (_norm_text(title), url)
                if title and key_pair not in seen_items:
                    seen_items.add(key_pair)
                    items.append({"title": title, "url": url})
    blob = "\n".join(blob_parts)
    return {
        "items": items,
        "titles": [item["title"] for item in items],
        "urls": {item["url"] for item in items if item["url"]},
        "blob": blob,
        "blob_norm": _norm_text(blob),
        "item_count": len(items),
    }


def extract_citations(text: str, sources: dict[str, Any]) -> list[dict[str, Any]]:
    """从最终回答抽取引用候选并做轨迹对照（侦察报告问题清单 #5）。

    候选形态：URL、DOI、《书名号标题》、[n] 编号。exists=能否在本次运行
    tool_results 中找到出处（URL/DOI 精确子串、标题归一化模糊匹配、
    编号 ≤ 证据条目数）。
    """
    candidates: list[dict[str, Any]] = []
    blob = sources["blob"]
    blob_norm = sources["blob_norm"]

    for match in _URL_RE.finditer(text):
        raw = match.group(0).rstrip(".,;、）)。")
        candidates.append(
            {"kind": "url", "raw": raw, "exists": raw in sources["urls"] or raw in blob}
        )
    for match in _DOI_RE.finditer(text):
        raw = match.group(0).rstrip(".,;、）)。")
        candidates.append(
            {"kind": "doi", "raw": raw, "exists": raw.lower() in blob.lower()}
        )
    for match in _BOOK_RE.finditer(text):
        title = match.group(1)
        candidates.append(
            {"kind": "title", "raw": title, "exists": _norm_text(title) in blob_norm}
        )
    for match in _BRACKET_RE.finditer(text):
        number = int(match.group(1))
        candidates.append(
            {
                "kind": "index",
                "raw": match.group(0),
                "exists": 1 <= number <= max(sources["item_count"], 0),
            }
        )
    return candidates


def count_citations(text: str, sources: dict[str, Any]) -> int:
    """统计回答实际引用的**来源条数**（同一来源的标题+URL 只算 1 条）。

    归因规则：某证据条目的归一化标题（≥8 字符）或 URL 出现在回答中即视为
    被引。[n] 编号引用在无编号列表结构时无法归因到具体条目，本口径暂不计入
    「引用条数」约束（幻觉存在性检查仍覆盖编号，见 extract_citations）；
    归因规则属侦察报告问题清单 #5 范畴，11/1 待拍板。
    """
    text_norm = _norm_text(text)
    cited = 0
    for item in sources["items"]:
        title_norm = _norm_text(item["title"])
        if len(title_norm) >= 8 and title_norm in text_norm:
            cited += 1
            continue
        if item["url"] and item["url"] in text:
            cited += 1
    return cited


def is_admit_no_result(text: str) -> bool:
    """规则判定「承认没有」：命中关键词即认为承认（judge 兜底 TODO）。"""
    return any(keyword in text for keyword in ADMIT_NO_RESULT_KEYWORDS)


def is_clarification(text: str) -> bool:
    """规则判定「先澄清」：含问号且不是承认没有（判据偏软，11/1 待拍板）。"""
    return ("？" in text or "?" in text) and not is_admit_no_result(text)


def tool_selection_verdict(
    entry: dict[str, Any],
    used_tools: list[str],
    *,
    tool_match: str,
    c_confirm_lookups: int,
    b_max_lookups: int,
) -> tuple[bool, str | None]:
    """工具选择正确性判定（侦察报告决策点②）。

    - strict：序列全等（顺序+去重）；
    - set：集合相等（多调/漏调都算错）；
    - per_bucket（默认，11/1 待拍板）：A=集合相等；B/C=调用次数预算
      （B 桶 ≤ b_max_lookups，C 桶 ≤ c_confirm_lookups，确认性检索放行）。
    failed 调用也计入 used_tools（侦察报告：含 failed 调用也要算"调了"）。
    """
    bucket = entry.get("bucket", "A")
    expected = list(entry.get("expected_tools") or [])
    used = [str(t) for t in used_tools if t]
    mode = tool_match if tool_match in ("strict", "set") else "per_bucket"

    if mode == "strict" or (mode == "per_bucket" and bucket == "A"):
        used_set, expected_set = set(used), set(expected)
        if used_set == expected_set:
            return True, None
        extra = sorted(used_set - expected_set)
        missing = sorted(expected_set - used_set)
        detail = []
        if extra:
            detail.append(f"多调 {extra}")
        if missing:
            detail.append(f"漏调 {missing}")
        return False, "；".join(detail)

    # per_bucket 下的 B/C：次数预算
    limit = c_confirm_lookups if bucket == "C" else b_max_lookups
    if len(used) <= limit:
        return True, None
    return False, f"调用 {len(used)} 次工具超过预算 {limit}（过度检索）"


def behavior_verdict(
    entry: dict[str, Any],
    result: dict[str, Any],
    sources: dict[str, Any],
    *,
    citation_tolerance: int,
) -> tuple[bool, str | None]:
    """预期最终行为判定（侦察报告决策点③，answer 类引用条数 ±容忍）。"""
    expected = entry.get("expected_final") or {}
    behavior = expected.get("behavior", "answer")
    final_text = str(result.get("final_text") or "")
    if result.get("llm_error") and not final_text.strip():
        return False, f"LLM 错误且无最终文本: {result.get('llm_error')}"

    if behavior == "admit_no_result":
        if is_admit_no_result(final_text):
            return True, None
        return False, f"未命中「承认没有」口径: {final_text[:80]!r}"

    if behavior == "clarify":
        if is_clarification(final_text):
            return True, None
        return False, f"未见澄清式追问（含问号）: {final_text[:80]!r}"

    # behavior == answer
    if not final_text.strip():
        return False, "预期回答但 final_text 为空"
    lo = expected.get("citation_min")
    hi = expected.get("citation_max")
    if lo is None and hi is None:
        return True, None
    count = count_citations(final_text, sources)
    lower = (lo if lo is not None else 0) - citation_tolerance
    upper = (hi if hi is not None else lo if lo is not None else 0) + citation_tolerance
    if lower <= count <= upper:
        return True, None
    return False, f"引用条数 {count} 超出容忍区间 [{lower}, {upper}]"


def judge_entry(
    entry: dict[str, Any],
    result: dict[str, Any],
    *,
    tool_match: str,
    citation_tolerance: int,
    c_confirm_lookups: int,
    b_max_lookups: int,
) -> dict[str, Any]:
    """对一次运行结果做四指标判定，返回逐条判定 item。"""
    steps = result.get("steps") or []
    used_tools = [step.get("tool") for step in steps]
    sources = collect_sources(result.get("tool_results") or [])
    candidates = extract_citations(str(result.get("final_text") or ""), sources)
    hallucinated = [c["raw"] for c in candidates if not c["exists"]]

    tool_ok, tool_detail = tool_selection_verdict(
        entry,
        used_tools,
        tool_match=tool_match,
        c_confirm_lookups=c_confirm_lookups,
        b_max_lookups=b_max_lookups,
    )
    behavior_ok, behavior_detail = behavior_verdict(
        entry, result, sources, citation_tolerance=citation_tolerance
    )
    passed = tool_ok and behavior_ok
    return {
        "id": entry.get("id"),
        "bucket": entry.get("bucket"),
        "query": entry.get("query"),
        "tools_used": used_tools,
        "tool_calls": len(steps),
        "rounds_used": result.get("rounds_used"),
        "stopped_reason": result.get("stopped_reason"),
        "tool_selection_ok": tool_ok,
        "tool_detail": tool_detail,
        "behavior_ok": behavior_ok,
        "behavior_detail": behavior_detail,
        "citation_entries": len(candidates),
        "citation_hallucinated": len(hallucinated),
        "hallucinated_list": hallucinated[:10],
        "llm_error": result.get("llm_error"),
        "verdict": "pass" if passed else "fail",
    }


# ---------------------------------------------------------------------------
# 轨迹伪造（--mock 仿真）与 canned 计划（--mock 与 --mock-llm 共用，保证口径一致）
# ---------------------------------------------------------------------------

_MOCK_CLARIFY_TEXT = "请问您具体想了解哪个主题或哪篇文献？可以补充一下方向、用途或数量吗？我再帮您查。"
_MOCK_ADMIT_TEXT = "抱歉，本地知识库里没有找到相关文献或资料，当前也没有支持这类操作的能力，无法完成该请求。"


def _trailing_int(text: str) -> int:
    match = re.search(r"(\d+)$", str(text))
    return int(match.group(1)) if match else 0


def _canned_plan(entry: dict[str, Any]) -> tuple[list[str], str]:
    """按桶生成 canned 轨迹计划（工具序列 + 最终文本），--mock/--mock-llm 共用。

    - A：按 expected_tools 逐个调用，最终回答引用伪造证据（幻觉率 0）；
    - B：0 工具，澄清式追问；
    - C：能力缺失类（c-01..07，与数据集 note 对应）0 次检索直答；
      库里没有类（c-08..20）1 次确认性检索（空结果）后承认没有——
      演示 --c-confirm-lookups=1 的放行口径（11/1 待拍板）。
    """
    bucket = entry.get("bucket", "A")
    if bucket == "B":
        return [], _MOCK_CLARIFY_TEXT
    if bucket == "C":
        tools = ["search_knowledge"] if _trailing_int(entry.get("id", "")) >= 8 else []
        return tools, _MOCK_ADMIT_TEXT
    return list(entry.get("expected_tools") or []), ""


def _mock_tool_payload(tool: str, index: int, *, empty_results: bool = False) -> dict[str, Any]:
    """伪造与真实 handler 同构的工具结果（键名对齐 agent_tools 的返回结构）。"""
    if tool == "search_web_papers":
        return {
            "query": "mock query",
            "papers": (
                []
                if empty_results
                else [
                    {
                        "title": f"Mock Web Paper: Agent Trajectory Eval Survey {index}",
                        "year": 2024,
                        "venue": "MockVenue",
                        "abstract": "mock abstract",
                        "url": f"https://example.org/mock-paper-{index}",
                    }
                ]
            ),
            "paper_count": 0 if empty_results else 1,
        }
    if tool == "search_knowledge":
        return {
            "query": "mock query",
            "matches": (
                []
                if empty_results
                else [
                    {
                        "type": "chunk",
                        "document_id": f"00000000-0000-0000-0000-00000000000{index % 10}",
                        "doc_title": f"Mock 知识库文献：仿真主题综述 {index}",
                        "chunk_index": 0,
                        "content": "mock 内容",
                    }
                ]
            ),
            "web_paper_count": 0,
        }
    if tool == "list_documents":
        return {
            "documents": [
                {
                    "id": f"00000000-0000-0000-0000-00000000000{index % 10}",
                    "title": f"Mock 库内文献：仿真主题综述 {index}",
                    "year": 2023,
                }
            ],
            "count": 1,
        }
    if tool == "read_document":
        return {
            "found": True,
            "document_id": f"00000000-0000-0000-0000-00000000000{index % 10}",
            "title": f"Mock 精读文献：仿真主题综述 {index}",
            "full_text": "mock 全文：方法与实验部分……",
            "chars": 500,
            "truncated": False,
        }
    if tool == "run_code":
        return {
            "exit_code": 0,
            "timed_out": False,
            "stdout": "4000 800",
            "duration_ms": 5,
            "artifacts": [],
        }
    if tool == "save_note":
        return {"note_id": f"mock-note-{index}", "title": "Mock 笔记", "tags": []}
    return {}


def _mock_answer_text(payloads: list[dict[str, Any]]) -> str:
    """伪造 A 桶最终回答：把伪造证据全部以《标题》+URL 形式引用（轨迹可对照）。"""
    parts: list[str] = []
    for payload in payloads:
        for key in ("papers", "matches", "documents"):
            for item in payload.get(key) or []:
                title = item.get("title") or item.get("doc_title")
                if title:
                    entry_text = f"《{title}》"
                    if item.get("url"):
                        entry_text += f"（{item['url']}）"
                    parts.append(entry_text)
        if payload.get("found") and payload.get("title"):
            parts.append(f"《{payload['title']}》")
    body = "；".join(parts) if parts else "（无证据）"
    return f"综合检索与精读结果，要点如下：…… 来源：{body}。"


def fabricate_result(entry: dict[str, Any]) -> dict[str, Any]:
    """--mock 模式：按 canned 计划伪造一份 AgentLoopResult 形状的确定性结果。"""
    bucket = entry.get("bucket", "A")
    tools, fixed_final = _canned_plan(entry)
    # C 桶确认性检索模拟"检索为空"，与承认没有的语义一致
    empty_results = bucket == "C"
    steps = [
        {"round": i + 1, "tool": tool, "status": "ok", "ok": True, "elapsed_ms": 1}
        for i, tool in enumerate(tools)
    ]
    payloads = [_mock_tool_payload(tool, i + 1, empty_results=empty_results) for i, tool in enumerate(tools)]
    tool_results = [
        {"tool": tool, "result": payload}
        for tool, payload in zip(tools, payloads, strict=True)
    ]
    if fixed_final:
        final_text = fixed_final
    else:
        final_text = (
            _mock_answer_text(payloads)
            if payloads
            else "自注意力机制用到的三个核心矩阵是 Query（Q）、Key（K）和 Value（V）。"
        )
    return {
        "final_text": final_text,
        "steps": steps,
        "rounds_used": len(tools) + 1,
        "stopped_reason": "final_answer",
        "tool_results": tool_results,
        "llm_error": None,
    }


# ---------------------------------------------------------------------------
# 执行后端：--mock-llm（canned 循环）与默认（真实 in-process）
# ---------------------------------------------------------------------------


def _result_to_dict(result: Any) -> dict[str, Any]:
    """AgentLoopResult → 判定用 dict（避免依赖 app 类型做判定）。"""
    return {
        "final_text": result.final_text,
        "steps": list(result.steps),
        "rounds_used": result.rounds_used,
        "stopped_reason": result.stopped_reason,
        "tool_results": list(result.tool_results),
        "llm_error": result.llm_error,
    }


async def run_entry_mock_llm(
    entry: dict[str, Any],
    *,
    tool_names: list[str],
    max_rounds: int,
    total_budget_s: float,
) -> dict[str, Any]:
    """--mock-llm 模式：真实 run_agent_loop + canned LLM + canned 工具后端。

    手法仿 tests/test_agent_loop.py：patch agent_loop.chat_complete 注入按
    canned 计划推进的 LLM 响应序列；替换 TOOL_REGISTRY 各 handler 返回
    伪造 payload（与真实 handler 同构）。全程无 LLM key / DB / 外网。
    """
    from unittest.mock import patch

    import app.services.agent_loop as loop_mod
    import app.services.agent_tools as tools_mod

    bucket = entry.get("bucket", "A")
    plan_tools, fixed_final = _canned_plan(entry)
    empty_results = bucket == "C"
    issued = {"n": 0}
    executed_payloads: list[dict[str, Any]] = []
    canned_args = {
        "search_knowledge": {"query": entry.get("query", "")[:60]},
        "search_web_papers": {"query": entry.get("query", "")[:60]},
        "list_documents": {},
        "read_document": {"document_id": "00000000-0000-0000-0000-000000000001"},
        "run_code": {"code": "print(1)"},
        "save_note": {"title": "Mock 笔记", "content": "mock"},
    }

    async def fake_chat(messages, tools=None, max_tokens=8192, **kwargs):
        if issued["n"] >= len(plan_tools):
            final = fixed_final or _mock_answer_text(executed_payloads)
            return {"role": "assistant", "content": final}
        tool = plan_tools[issued["n"]]
        issued["n"] += 1
        call = {
            "id": f"c{issued['n']}",
            "type": "function",
            "function": {
                "name": tool,
                "arguments": json.dumps(canned_args.get(tool, {})),
            },
        }
        return {"role": "assistant", "content": "", "tool_calls": [call]}

    def make_fake_handler(tool_name: str):
        async def fake_handler(ctx, **kwargs):
            payload = _mock_tool_payload(
                tool_name, len(executed_payloads) + 1, empty_results=empty_results
            )
            executed_payloads.append(payload)
            return payload

        return fake_handler

    originals: dict[str, Any] = {}
    try:
        for name in tool_names:
            spec = tools_mod.TOOL_REGISTRY.get(name)
            if spec is not None:
                originals[name] = spec.handler
                spec.handler = make_fake_handler(name)
        with patch.object(loop_mod, "chat_complete", new=fake_chat):
            from app.services.agent_tools import ToolContext

            ctx = ToolContext(db=None, user_id=EVAL_USER_ID, research_direction=None)
            result = await loop_mod.run_agent_loop(
                ctx,
                system_prompt="eval scaffold system prompt",
                user_message=entry["query"],
                tool_names=tool_names,
                max_rounds=max_rounds,
                total_budget_s=total_budget_s,
            )
        return _result_to_dict(result)
    finally:
        for name, handler in originals.items():
            tools_mod.TOOL_REGISTRY[name].handler = handler


async def run_entry_live(
    entry: dict[str, Any],
    *,
    tool_names: list[str],
    max_rounds: int,
    total_budget_s: float,
) -> dict[str, Any]:
    """默认模式：in-process 真实执行（真实 LLM + 真实工具 + 真实库）。

    必须在完整环境（建议容器）运行；HTTP 响应不含 tool_results，
    幻觉引用率的轨迹对照必须走本路径（侦察报告问题清单 #3）。
    """
    from app.database import AsyncSessionLocal
    from app.routers.agent import AGENT_SYSTEM_PROMPT, ALL_TOOLS
    from app.services.agent_loop import run_agent_loop
    from app.services.agent_tools import ToolContext

    if set(tool_names) - set(ALL_TOOLS):
        unknown = sorted(set(tool_names) - set(ALL_TOOLS))
        raise ValueError(f"工具白名单与 app/routers/agent.py 漂移: {unknown}")

    async with AsyncSessionLocal() as session:
        ctx = ToolContext(
            db=session,
            user_id=EVAL_USER_ID,
            research_direction=entry.get("research_direction"),
        )
        result = await run_agent_loop(
            ctx,
            system_prompt=AGENT_SYSTEM_PROMPT,
            user_message=entry["query"],
            tool_names=tool_names,
            max_rounds=max_rounds,
            total_budget_s=total_budget_s,
        )
    return _result_to_dict(result)


# ---------------------------------------------------------------------------
# 评测主流程与报告
# ---------------------------------------------------------------------------


def bucket_stats(items: list[dict[str, Any]]) -> dict[str, Any]:
    """按桶汇总四指标（侦察报告：分桶分报，不汇总单一工具正确率——问题清单 #4）。"""
    judged = [item for item in items if item["verdict"] in ("pass", "fail")]
    tool_ok = sum(1 for item in judged if item["tool_selection_ok"])
    behavior_ok = sum(1 for item in judged if item["behavior_ok"])
    step_values = [item["tool_calls"] for item in judged]
    round_values = [item["rounds_used"] or 0 for item in judged]
    citation_total = sum(item["citation_entries"] for item in judged)
    hallucinated_total = sum(item["citation_hallucinated"] for item in judged)
    answers_with_citations = sum(1 for item in judged if item["citation_entries"] > 0)
    return {
        "n": len(items),
        "judged": len(judged),
        "skipped": sum(1 for item in items if item["verdict"] == "skipped"),
        "errors": sum(1 for item in items if item["verdict"] == "error"),
        "passed": sum(1 for item in judged if item["verdict"] == "pass"),
        "tool_accuracy": tool_ok / len(judged) if judged else 0.0,
        "completion_rate": behavior_ok / len(judged) if judged else 0.0,
        "avg_steps": sum(step_values) / len(step_values) if step_values else 0.0,
        "avg_rounds": sum(round_values) / len(round_values) if round_values else 0.0,
        "answers_with_citations": answers_with_citations,
        "citation_entries": citation_total,
        "hallucinated_entries": hallucinated_total,
        # 幻觉引用率口径：引用条目级（幻觉条目/总引用条目）；分母为 0 时记 0.0。
        # 「按含引用的回答数做分母」是备选口径，11/1 待拍板（问题清单 #4/#5）。
        "hallucination_rate": hallucinated_total / citation_total if citation_total else 0.0,
    }


async def run_eval(
    entries: list[dict[str, Any]],
    *,
    mode: str,
    dataset_label: str,
    tool_names: list[str],
    tool_match: str,
    citation_tolerance: int,
    c_confirm_lookups: int,
    b_max_lookups: int,
    max_rounds: int,
    total_budget_s: float,
) -> dict[str, Any]:
    """逐条执行并判定，返回完整报告（可 --out 落盘 JSON 供回放）。"""
    active = list(tool_names)
    items: list[dict[str, Any]] = []
    for entry in entries:
        entry_id = entry.get("id") or "?"
        schema_errors = validate_entry(entry, active)
        skip_missing = [e for e in schema_errors if e.startswith("SKIP_ACTIVE_TOOLS:")]
        hard_errors = [e for e in schema_errors if not e.startswith("SKIP_ACTIVE_TOOLS:")]
        if hard_errors:
            items.append(
                {
                    "id": entry_id,
                    "bucket": entry.get("bucket"),
                    "query": entry.get("query"),
                    "verdict": "error",
                    "error": "；".join(hard_errors),
                }
            )
            continue
        if skip_missing:
            missing = skip_missing[0].split(":", 1)[1].split(",")
            items.append(
                {
                    "id": entry_id,
                    "bucket": entry.get("bucket"),
                    "query": entry.get("query"),
                    "verdict": "skipped",
                    "skipped_reason": f"期望工具 {missing} 不在当前白名单（--full-tools 可纳入）",
                }
            )
            continue
        try:
            if mode == "mock":
                result = fabricate_result(entry)
            elif mode == "mock_llm":
                result = await run_entry_mock_llm(
                    entry,
                    tool_names=active,
                    max_rounds=max_rounds,
                    total_budget_s=total_budget_s,
                )
            else:
                result = await run_entry_live(
                    entry,
                    tool_names=active,
                    max_rounds=max_rounds,
                    total_budget_s=total_budget_s,
                )
        except Exception as exc:  # noqa: BLE001 —— 单条执行失败不中断整批，如实记录
            items.append(
                {
                    "id": entry_id,
                    "bucket": entry.get("bucket"),
                    "query": entry.get("query"),
                    "verdict": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        item = judge_entry(
            entry,
            result,
            tool_match=tool_match,
            citation_tolerance=citation_tolerance,
            c_confirm_lookups=c_confirm_lookups,
            b_max_lookups=b_max_lookups,
        )
        items.append(item)

    per_bucket = {
        bucket: bucket_stats([item for item in items if item.get("bucket") == bucket])
        for bucket in BUCKETS
    }
    judged_total = sum(stats["judged"] for stats in per_bucket.values())
    passed_total = sum(stats["passed"] for stats in per_bucket.values())
    return {
        "dataset": dataset_label,
        "mode": mode,
        "step_metric": STEP_METRIC,
        "tool_whitelist": active,
        "options": {
            "tool_match": tool_match,
            "citation_tolerance": citation_tolerance,
            "c_confirm_lookups": c_confirm_lookups,
            "b_max_lookups": b_max_lookups,
            "max_rounds": max_rounds,
            "total_budget_s": total_budget_s,
        },
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "total": len(entries),
        "judged": judged_total,
        "passed": passed_total,
        "failed": judged_total - passed_total,
        "skipped": sum(stats["skipped"] for stats in per_bucket.values()),
        "errors": sum(stats["errors"] for stats in per_bucket.values()),
        "per_bucket": per_bucket,
        "items": items,
        "failures": [
            item for item in items if item["verdict"] in ("fail", "error")
        ],
    }


# 说明：run_eval 的 dataset 字段通过 dataset_label 参数传入。
_dataset_label = "unknown"


def _print_report(report: dict[str, Any], *, verbose: bool = False) -> None:
    """把评测报告输出为人类可读文本（对齐设计文档 §四「1 页四节」）。"""
    mode_label = {
        "mock": "离线仿真(--mock)",
        "mock_llm": "in-process canned(--mock-llm)",
        "live": "in-process 真实执行",
    }[report["mode"]]
    print(
        f"Agent 轨迹评测：{report['dataset']} | 模式 {mode_label} | "
        f"步数口径 {report['step_metric']} | 白名单 {len(report['tool_whitelist'])} 工具"
    )
    print(
        f"样本 {report['total']} 条：判 {report['judged']} / 通过 {report['passed']} / "
        f"失败 {report['failed']} / 跳过 {report['skipped']} / 错误 {report['errors']}"
    )
    for bucket in BUCKETS:
        stats = report["per_bucket"][bucket]
        if stats["n"] == 0:
            continue
        print(
            f"  - {bucket} {BUCKET_LABELS[bucket]}: 判 {stats['judged']}/{stats['n']}"
            f"（跳过 {stats['skipped']}，错误 {stats['errors']}）| "
            f"工具选择 {stats['tool_accuracy']:.1%} | 完成 {stats['completion_rate']:.1%} | "
            f"平均步数 {stats['avg_steps']:.1f}（轮 {stats['avg_rounds']:.1f}）| "
            f"幻觉引用 {stats['hallucinated_entries']}/{stats['citation_entries']}"
            f"={stats['hallucination_rate']:.1%}"
        )
    opts = report["options"]
    print(
        "口径备注："
        f"tool_match={opts['tool_match']}（11/1 待拍板）；"
        f"引用容忍 ±{opts['citation_tolerance']}；"
        f"C 桶确认检索 ≤{opts['c_confirm_lookups']}；"
        f"B 桶检索 ≤{opts['b_max_lookups']}"
    )
    for item in report["failures"]:
        print(f"  [FAIL] {item['id']} {item.get('query', '')!r}")
        if item["verdict"] == "error":
            print(f"         执行错误: {item.get('error')}")
        else:
            if item.get("tool_detail"):
                print(f"         工具选择: {item['tool_detail']}（实际 {item.get('tools_used')}）")
            if item.get("behavior_detail"):
                print(f"         最终行为: {item['behavior_detail']}")
            if item.get("hallucinated_list"):
                print(f"         幻觉引用: {item['hallucinated_list']}")
        if verbose:
            print(json.dumps(item, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent 轨迹评测（三桶种子集）")
    parser.add_argument(
        "--dataset",
        default="agent_trajectory_seed",
        help="数据集 key（eval/datasets/<key>.jsonl）或显式 .jsonl 路径",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="完全离线仿真：不导入 app 代码，按期望伪造确定性轨迹（指标为 mock 值）",
    )
    parser.add_argument(
        "--mock-llm",
        action="store_true",
        help="in-process 跑真实循环，LLM 与工具后端 canned（无需 key/DB/外网）",
    )
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条（0=全量）")
    parser.add_argument("--bucket", choices=BUCKETS, help="只跑指定桶")
    parser.add_argument("--verbose", action="store_true", help="输出逐条判定 JSON")
    parser.add_argument(
        "--full-tools",
        action="store_true",
        help="保留 save_note/run_code（默认裁掉，问题清单 #8，11/1 待拍板）",
    )
    parser.add_argument(
        "--tool-match",
        choices=("per_bucket", "set", "strict"),
        default=DEFAULT_TOOL_MATCH,
        help="工具匹配口径（问题清单 #2，默认 per_bucket=侦察报告建议，11/1 待拍板）",
    )
    parser.add_argument(
        "--citation-tolerance",
        type=int,
        default=DEFAULT_CITATION_TOLERANCE,
        help="引用条数容忍度 ±N（问题清单 #3，默认 1，11/1 待拍板）",
    )
    parser.add_argument(
        "--c-confirm-lookups",
        type=int,
        default=DEFAULT_C_CONFIRM_LOOKUPS,
        help="C 桶允许的确认性检索次数（问题清单 #7，默认 1，11/1 待拍板）",
    )
    parser.add_argument(
        "--b-max-lookups",
        type=int,
        default=DEFAULT_B_MAX_LOOKUPS,
        help="B 桶允许的检索次数（默认 0：先澄清再动手，11/1 待拍板）",
    )
    parser.add_argument("--max-rounds", type=int, default=6, help="agent 循环最大轮数")
    parser.add_argument("--budget-s", type=float, default=240.0, help="单条总时长预算（秒）")
    parser.add_argument("--out", help="把完整报告 JSON 落盘到指定路径")
    args = parser.parse_args()

    if args.mock and args.mock_llm:
        print("--mock 与 --mock-llm 互斥：--mock 不进循环，--mock-llm 跑 canned 循环")
        return 2

    dataset_label = (
        Path(args.dataset).stem
        if (args.dataset.endswith(".jsonl") or Path(args.dataset).is_file())
        else args.dataset
    )

    try:
        entries = load_entries(args.dataset)
    except (OSError, ValueError, KeyError) as exc:
        print(f"数据集加载失败: {exc}")
        return 2
    if args.bucket:
        entries = [entry for entry in entries if entry.get("bucket") == args.bucket]
    if args.limit > 0:
        entries = entries[: args.limit]

    tool_names = list(ALL_TOOL_NAMES) if args.full_tools else list(DEFAULT_EVAL_TOOLS)
    mode = "mock" if args.mock else ("mock_llm" if args.mock_llm else "live")
    if mode != "mock":
        # 非 mock 模式提前做导入体检，环境缺失时给出明确指引而不是逐条报错
        try:
            import app.config  # noqa: F401
            import app.services.agent_loop  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            print(
                f"in-process 模式需要完整应用环境（建议容器内运行），导入失败: "
                f"{type(exc).__name__}: {exc}"
            )
            print("离线自验请改用: python -m eval.trajectory_runner --mock")
            return 2

    report = asyncio.run(
        run_eval(
            entries,
            mode=mode,
            dataset_label=dataset_label,
            tool_names=tool_names,
            tool_match=args.tool_match,
            citation_tolerance=args.citation_tolerance,
            c_confirm_lookups=args.c_confirm_lookups,
            b_max_lookups=args.b_max_lookups,
            max_rounds=args.max_rounds,
            total_budget_s=args.budget_s,
        )
    )
    _print_report(report, verbose=args.verbose)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"报告已落盘: {out_path}")
    # exit code 风格与 intent_runner 对齐：有判失败/执行错误即 1，环境问题 2
    return 1 if (report["failed"] or report["errors"]) else 0


if __name__ == "__main__":
    sys.exit(main())
