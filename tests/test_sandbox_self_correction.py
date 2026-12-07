"""沙箱错因诊断、结构化日志、有界自愈与同错熔断单测。"""

from app.services.sandbox_self_correction import (
    SandboxSelfCorrectionGuard,
    diagnose_sandbox_error,
)


def test_diagnose_categories_and_stable_fingerprint():
    d1 = diagnose_sandbox_error(
        'Traceback (most recent call last):\n  File "a.py", line 12, in <module>\nKeyError: \'voltage\'',
        exit_code=1,
    )
    d2 = diagnose_sandbox_error(
        'Traceback (most recent call last):\n  File "a.py", line 28, in <module>\nKeyError: \'voltage\'',
        exit_code=1,
    )
    assert d1.category == "data_schema_error"
    assert d1.recoverable is True
    assert d1.fingerprint == d2.fingerprint  # 行号变化不影响同错指纹

    dep = diagnose_sandbox_error("ModuleNotFoundError: No module named 'scipy'", exit_code=1)
    assert dep.category == "missing_dependency"
    assert dep.recoverable is True

    oom = diagnose_sandbox_error("Killed", exit_code=137)
    assert oom.category == "oom_resource"
    assert oom.recoverable is False


def test_guard_recovers_after_one_retry():
    guard = SandboxSelfCorrectionGuard(max_retries=3, same_error_threshold=2)
    fail_out = guard.apply(
        {
            "ok": False,
            "error": "代码执行失败（非零退出码），stderr 见上",
            "result": {"exit_code": 1, "stderr": "KeyError: 'qty'"},
        }
    )
    assert not guard.circuit_broken
    assert fail_out["diagnosis"]["category"] == "data_schema_error"
    assert fail_out["self_correction"]["status"] == "retryable_error"

    ok_out = guard.apply(
        {
            "ok": True,
            "result": {"exit_code": 0, "stdout": "42.5\n"},
        }
    )
    assert ok_out["result"]["self_correction"]["recovered"] is True
    assert ok_out["result"]["self_correction"]["failed_before_pass"] == 1
    assert ok_out["result"]["self_correction"]["attempt"] == 2


def test_guard_same_error_trips_circuit_breaker():
    guard = SandboxSelfCorrectionGuard(max_retries=3, same_error_threshold=2)
    err_payload = {
        "ok": False,
        "result": {"exit_code": 1, "stderr": "ModuleNotFoundError: No module named 'cv2'"},
    }
    guard.apply(dict(err_payload))
    assert not guard.circuit_broken

    second = guard.apply(dict(err_payload))
    assert guard.circuit_broken is True
    assert "same_error_stack:missing_dependency" in (guard.breaker_reason or "")
    assert second["self_correction"]["circuit_broken"] is True
    assert "硬性熔断" in second["error"]


def test_guard_max_retries_and_oom_trips_circuit_breaker():
    guard = SandboxSelfCorrectionGuard(max_retries=3, same_error_threshold=2)
    for err in ("SyntaxError: invalid syntax", "KeyError: 'a'", "ZeroDivisionError: division by zero"):
        out = guard.apply({"ok": False, "result": {"exit_code": 1, "stderr": err}})
    assert guard.circuit_broken is True
    assert "max_retries_exceeded:3/3" in (guard.breaker_reason or "")
    assert out["self_correction"]["circuit_broken"] is True

    oom_guard = SandboxSelfCorrectionGuard(max_retries=3, same_error_threshold=2)
    oom_out = oom_guard.apply({"ok": False, "result": {"exit_code": 137, "stderr": "Killed"}})
    assert oom_guard.circuit_broken is True
    assert "non_recoverable:oom_resource" in (oom_guard.breaker_reason or "")
    assert oom_out["self_correction"]["circuit_broken"] is True
