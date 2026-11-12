"""工具确认的请求级决定记忆。

同一聊天请求内，run_code 首次询问用户得到决定后记下来：已允许 → 后续调用
自动放行；已拒绝/超时 → 后续自动跳过。避免模型每次重试都重新弹确认卡、
每次干等超时。状态随请求生命周期登记/清理。
"""

from __future__ import annotations


class ToolGate:
    def __init__(self) -> None:
        # run_code 请求级决定："allowed"/"denied"
        self._run_code_decisions: dict[str, str] = {}

    def register(self, request_id: str) -> None:
        self._run_code_decisions.pop(request_id, None)

    def unregister(self, request_id: str) -> None:
        self._run_code_decisions.pop(request_id, None)

    # 防御性上限：请求结束后不保证有人清理，超量时丢弃最旧条目（仅小字符串，代价极低）
    _MAX_ENTRIES = 1000

    def set_run_code_decision(self, request_id: str, decision: str) -> None:
        if decision not in ("allowed", "denied"):
            return
        self._run_code_decisions[request_id] = decision
        while len(self._run_code_decisions) > self._MAX_ENTRIES:
            oldest = next(iter(self._run_code_decisions))
            self._run_code_decisions.pop(oldest, None)

    def get_run_code_decision(self, request_id: str) -> str | None:
        return self._run_code_decisions.get(request_id)


_gate = ToolGate()


def get_tool_gate() -> ToolGate:
    return _gate
