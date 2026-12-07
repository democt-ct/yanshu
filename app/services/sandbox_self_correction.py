"""沙箱代码执行错因诊断、结构化日志与有界自愈熔断状态机。

核心原则：算归代码、判归模型、改有上限。
- 确定性错因分类（缺包 / 语法错 / 数据格式或列名错 / 超时 / 内存超限 / 运行时错）；
- 稳定错误指纹（去行号与内存地址，确保修改无关行但触发同一错误时照样命中同错拦截）；
- 硬性熔断：不可修复错误（OOM）、连续 2 次同错栈、累计失败达到 max_retries（默认 3）；
- 所有诊断字段与自愈统计直接写入工具结果并记入结构化日志，同步被 AgentLens tool span 采集。
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MAX_RETRIES = 3
DEFAULT_SAME_ERROR_THRESHOLD = 2

_LINE_NO_RE = re.compile(r"line\s+\d+", re.IGNORECASE)
_HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]+")


@dataclass
class SandboxErrorDiagnosis:
    """沙箱执行失败的结构化错因诊断。"""

    category: str  # timeout | oom_resource | missing_dependency | syntax_error | data_schema_error | runtime_error
    fingerprint: str
    stderr_summary: str
    repair_hint: str
    recoverable: bool
    exit_code: int | None = None
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "fingerprint": self.fingerprint,
            "stderr_summary": self.stderr_summary,
            "repair_hint": self.repair_hint,
            "recoverable": self.recoverable,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
        }


def _extract_stderr_summary(stderr: str, error_msg: str = "") -> str:
    """抽取最后异常行与关键上下文（最多 4 行、400 字）。"""
    lines = [ln.rstrip() for ln in (stderr or "").splitlines() if ln.strip()]
    if not lines:
        return (error_msg or "未知沙箱错误").strip()[:400]
    tail = lines[-4:]
    return "\n".join(tail)[:400]


def _normalize_for_fingerprint(text: str) -> str:
    """去除易变行号与十六进制地址，保证同类错误生成一致指纹。"""
    cleaned = _LINE_NO_RE.sub("line <N>", text or "")
    cleaned = _HEX_ADDR_RE.sub("0x<ADDR>", cleaned)
    return " ".join(cleaned.split())[:240]


def diagnose_sandbox_error(
    stderr: str,
    *,
    exit_code: int | None = None,
    timed_out: bool = False,
    error_msg: str = "",
) -> SandboxErrorDiagnosis:
    """基于规则对沙箱报错做确定性错因分类与修复建议生成。"""
    raw = f"{stderr or ''}\n{error_msg or ''}"
    summary = _extract_stderr_summary(stderr, error_msg)
    last_line = summary.splitlines()[-1] if summary else ""

    if timed_out or "TimeoutError" in raw or "超过" in error_msg and "终止" in error_msg:
        category = "timeout"
        recoverable = True
        hint = "代码执行超时：请减少循环规模、改用向量化计算或先对大表采样验证，避免死循环。"
    elif exit_code == 137 or "MemoryError" in raw or "Killed" in raw:
        category = "oom_resource"
        recoverable = False
        hint = "触发沙箱内存/资源上限（OOM/Killed），属于不可自愈资源错误，需缩减数据规模或人工分批处理。"
    elif "ModuleNotFoundError" in raw or "ImportError" in raw:
        category = "missing_dependency"
        recoverable = True
        hint = "沙箱未安装该第三方库（断网环境无法 pip 安装）：禁止重复 import 同一库，请改用 Python 标准库或已装库重写。"
    elif any(k in raw for k in ("SyntaxError", "IndentationError", "TabError")):
        category = "syntax_error"
        recoverable = True
        hint = "脚本存在语法或缩进错误：请根据报错行修正语法与括号匹配后重新执行。"
    elif any(
        k in raw
        for k in ("KeyError", "ValueError", "TypeError", "IndexError", "FileNotFoundError", "ParserError")
    ):
        category = "data_schema_error"
        recoverable = True
        hint = "数据列名、路径或字段类型不匹配：请先检查当前目录文件与数据表头/dtype（df.columns / head），再进行计算。"
    else:
        category = "runtime_error"
        recoverable = True
        hint = "脚本运行时异常：请根据精简 stderr 异常栈检查变量状态与边界条件后定向修复。"

    norm_key = f"{category}:{_normalize_for_fingerprint(last_line or summary)}"
    fingerprint = hashlib.sha1(norm_key.encode("utf-8")).hexdigest()[:12]
    return SandboxErrorDiagnosis(
        category=category,
        fingerprint=fingerprint,
        stderr_summary=summary,
        repair_hint=hint,
        recoverable=recoverable,
        exit_code=exit_code,
        timed_out=timed_out,
    )


@dataclass
class SandboxSelfCorrectionGuard:
    """单次 Agent 任务内的代码/命令自愈状态机与硬性熔断护栏。"""

    max_retries: int = DEFAULT_MAX_RETRIES
    same_error_threshold: int = DEFAULT_SAME_ERROR_THRESHOLD
    attempts: int = 0
    failed_attempts: int = 0
    consecutive_same_error: int = 0
    last_fingerprint: str | None = None
    circuit_broken: bool = False
    breaker_reason: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)

    def apply(self, outcome: dict[str, Any]) -> dict[str, Any]:
        """处理一次 `run_code` 工具返回，写入诊断、自愈统计与熔断状态。"""
        self.attempts += 1
        res = outcome.get("result") if isinstance(outcome.get("result"), dict) else {}
        exit_code = res.get("exit_code")
        timed_out = bool(res.get("timed_out", False))
        stderr = str(res.get("stderr") or "")
        error_msg = str(outcome.get("error") or res.get("error") or "")

        succeeded = (
            bool(outcome.get("ok"))
            and not timed_out
            and not error_msg
            and exit_code in (0, None)
        )

        if succeeded:
            self.consecutive_same_error = 0
            self.last_fingerprint = None
            sc_meta = {
                "attempt": self.attempts,
                "status": "passed",
                "recovered": self.failed_attempts > 0,
                "failed_before_pass": self.failed_attempts,
                "circuit_broken": False,
                "breaker_reason": None,
            }
            self.history.append(dict(sc_meta))
            if isinstance(outcome.get("result"), dict):
                outcome["result"]["self_correction"] = sc_meta
            return outcome

        # 失败路径：诊断 + 结构化日志 + 熔断判定
        self.failed_attempts += 1
        diag = diagnose_sandbox_error(
            stderr,
            exit_code=exit_code,
            timed_out=timed_out,
            error_msg=error_msg,
        )
        if diag.fingerprint == self.last_fingerprint:
            self.consecutive_same_error += 1
        else:
            self.last_fingerprint = diag.fingerprint
            self.consecutive_same_error = 1

        breaker_reason: str | None = None
        if not diag.recoverable:
            breaker_reason = f"non_recoverable:{diag.category}"
        elif self.consecutive_same_error >= self.same_error_threshold:
            breaker_reason = f"same_error_stack:{diag.category}:{diag.fingerprint}"
        elif self.failed_attempts >= self.max_retries:
            breaker_reason = f"max_retries_exceeded:{self.failed_attempts}/{self.max_retries}"

        if breaker_reason:
            self.circuit_broken = True
            self.breaker_reason = breaker_reason

        sc_meta = {
            "attempt": self.attempts,
            "status": "circuit_broken" if self.circuit_broken else "retryable_error",
            "recovered": False,
            "failed_attempts": self.failed_attempts,
            "max_retries": self.max_retries,
            "consecutive_same_error": self.consecutive_same_error,
            "circuit_broken": self.circuit_broken,
            "breaker_reason": self.breaker_reason,
            "error_category": diag.category,
            "error_fingerprint": diag.fingerprint,
        }
        self.history.append(dict(sc_meta))

        logger.warning(
            "sandbox_error_diagnosed attempt=%d failed=%d category=%s fingerprint=%s "
            "same_error=%d circuit_broken=%s breaker_reason=%s",
            self.attempts,
            self.failed_attempts,
            diag.category,
            diag.fingerprint,
            self.consecutive_same_error,
            self.circuit_broken,
            self.breaker_reason or "-",
        )

        # 回填到 outcome 供模型、前端与 AgentLens span 共同消费
        enriched = dict(outcome)
        enriched["ok"] = False
        enriched["diagnosis"] = diag.to_dict()
        enriched["self_correction"] = sc_meta
        if isinstance(enriched.get("result"), dict):
            enriched["result"] = dict(enriched["result"])
            enriched["result"]["diagnosis"] = diag.to_dict()
            enriched["result"]["self_correction"] = sc_meta

        if self.circuit_broken:
            enriched["error"] = (
                f"沙箱代码自愈已触发硬性熔断（{self.breaker_reason}）。"
                f"错因分类：{diag.category}；精简报错：{diag.stderr_summary}。"
                "已禁止继续调用 run_code / run_shell，请立即向用户汇报已执行步骤、报错根因与建议人工介入点，严禁编造计算结果。"
            )
        else:
            remaining = max(0, self.max_retries - self.failed_attempts)
            enriched["error"] = (
                f"沙箱执行失败（第 {self.failed_attempts}/{self.max_retries} 次失败，剩余可修复 {remaining} 次）。"
                f"错因分类：{diag.category}；建议：{diag.repair_hint}\n"
                f"精简 stderr：{diag.stderr_summary}"
            )
        return enriched
