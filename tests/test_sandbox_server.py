"""沙箱执行服务核心逻辑测试：真实子进程执行、超时、产物、限额。

sandbox/server.py 是自包含模块（不依赖 app 包），用 importlib 按路径加载。
"""

import importlib.util
import sys
from pathlib import Path

import pytest

_SERVER_PATH = Path(__file__).resolve().parents[1] / "sandbox" / "server.py"


@pytest.fixture(scope="module")
def sandbox_server():
    spec = importlib.util.spec_from_file_location("sandbox_server_test", _SERVER_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["sandbox_server_test"] = module
    spec.loader.exec_module(module)
    return module


def test_execute_returns_stdout_and_exit_code(sandbox_server):
    result = sandbox_server.execute_code("print(6 * 7)", timeout_s=10)

    assert result.exit_code == 0
    assert result.stdout.strip() == "42"
    assert result.timed_out is False
    assert result.artifacts == []


def test_execute_collects_artifacts_from_workdir(sandbox_server):
    code = (
        "from pathlib import Path\n"
        "Path('out.txt').write_text('hello', encoding='utf-8')\n"
        "print('done')\n"
    )
    result = sandbox_server.execute_code(code, timeout_s=10)

    assert result.exit_code == 0
    assert len(result.artifacts) == 1
    assert result.artifacts[0].filename == "out.txt"
    assert result.artifacts[0].size_bytes == 5


def test_execute_captures_error_stderr(sandbox_server):
    result = sandbox_server.execute_code("raise ValueError('boom')", timeout_s=10)

    assert result.exit_code != 0
    assert "boom" in result.stderr


def test_execute_kills_on_timeout(sandbox_server):
    result = sandbox_server.execute_code(
        "import time\nwhile True:\n    time.sleep(0.1)", timeout_s=2
    )

    assert result.timed_out is True
    assert result.exit_code is None
    assert result.duration_ms < 15000  # 没有悬挂


def test_execute_truncates_huge_output(sandbox_server):
    result = sandbox_server.execute_code(
        "print('x' * 100_000)", timeout_s=15
    )

    assert result.exit_code == 0
    assert len(result.stdout) <= sandbox_server.MAX_OUTPUT_CHARS + 40
    assert "truncated" in result.stdout


def test_execute_env_is_filtered_of_secrets(sandbox_server, monkeypatch):
    # 敏感环境变量（令牌/密钥类）不得泄露进执行环境
    monkeypatch.setenv("SANDBOX_TOKEN", "super-secret-token")
    code = "import os\nprint(os.environ.get('SANDBOX_TOKEN', 'NOT_LEAKED'))"
    result = sandbox_server.execute_code(code, timeout_s=10)

    assert result.exit_code == 0
    assert "NOT_LEAKED" in result.stdout
    assert "super-secret-token" not in result.stdout
