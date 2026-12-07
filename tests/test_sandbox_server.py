"""沙箱执行服务核心逻辑测试：真实子进程执行、超时、产物、限额。

sandbox/server.py 是自包含模块（不依赖 app 包），用 importlib 按路径加载。
"""

import base64
import importlib.util
import json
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


def test_execute_input_file_is_readable_but_not_an_artifact(sandbox_server):
    source = "设备,电压\nA-01,220\n".encode()
    input_file = sandbox_server.SandboxInputFile(
        filename="input.csv",
        content_b64=base64.b64encode(source).decode("ascii"),
    )
    code = (
        "import csv\n"
        "with open('input.csv', encoding='utf-8') as f:\n"
        "    rows = list(csv.reader(f))\n"
        "print(rows[1][0], rows[1][1])"
    )

    result = sandbox_server.execute_code(code, timeout_s=10, input_file=input_file)

    assert result.exit_code == 0
    assert result.stdout.strip() == "A-01 220"
    assert result.artifacts == []


def test_execute_rejects_input_file_path(sandbox_server):
    with pytest.raises(ValueError, match="input.csv"):
        sandbox_server.SandboxInputFile(
            filename="../input.csv",
            content_b64=base64.b64encode(b"a,b\n").decode("ascii"),
        )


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


def _parse_frames(lines):
    return [json.loads(line) for line in lines]


def test_stream_execute_yields_stdout_and_end_frame(sandbox_server):
    """流式执行：stdout 增量帧在前，结束帧最后，内容完整。"""
    code = "print('one', flush=True)\nprint('two', flush=True)"
    frames = _parse_frames(sandbox_server._stream_execute_code(code, 10))

    types = [frame["type"] for frame in frames]
    assert "stdout" in types
    assert types[-1] == "end"
    assert "".join(f["data"] for f in frames if f["type"] == "stdout").split() == [
        "one", "two",
    ]
    end = frames[-1]
    assert end["exit_code"] == 0
    assert end["timed_out"] is False
    assert end["artifacts"] == []


def test_stream_execute_accepts_input_file(sandbox_server):
    input_file = sandbox_server.SandboxInputFile(
        filename="input.csv",
        content_b64=base64.b64encode(b"name,value\na,42\n").decode("ascii"),
    )
    frames = _parse_frames(
        sandbox_server._stream_execute_code(
            "print(open('input.csv').read().splitlines()[1])",
            10,
            input_file=input_file,
        )
    )

    stdout = "".join(f["data"] for f in frames if f["type"] == "stdout")
    assert stdout.strip() == "a,42"
    assert frames[-1]["artifacts"] == []


def test_stream_execute_reports_stderr_and_exit_code(sandbox_server):
    frames = _parse_frames(
        sandbox_server._stream_execute_code("raise ValueError('boom')", 10)
    )

    stderr = "".join(f["data"] for f in frames if f["type"] == "stderr")
    assert "boom" in stderr
    assert frames[-1]["exit_code"] != 0


def test_stream_execute_collects_artifacts(sandbox_server):
    code = "from pathlib import Path\nPath('out.txt').write_text('hello', encoding='utf-8')"
    frames = _parse_frames(sandbox_server._stream_execute_code(code, 10))

    end = frames[-1]
    assert end["exit_code"] == 0
    assert [a["filename"] for a in end["artifacts"]] == ["out.txt"]
    assert end["artifacts"][0]["size_bytes"] == 5


def test_stream_execute_kills_on_timeout(sandbox_server):
    frames = _parse_frames(
        sandbox_server._stream_execute_code(
            "import time\nwhile True:\n    time.sleep(0.1)", 1
        )
    )

    end = frames[-1]
    assert end["timed_out"] is True
    assert end["exit_code"] is None
    assert end["duration_ms"] < 15000  # 没有悬挂


def test_stream_execute_truncates_huge_output(sandbox_server):
    frames = _parse_frames(
        sandbox_server._stream_execute_code("print('x' * 100_000)", 15)
    )

    stdout = "".join(f["data"] for f in frames if f["type"] == "stdout")
    assert len(stdout) <= sandbox_server.MAX_OUTPUT_CHARS + 10


def test_stream_shell_runs_command(sandbox_server):
    frames = _parse_frames(
        sandbox_server._stream_shell("printf 'hello\\n'; echo oops >&2", 10)
    )

    stdout = "".join(f["data"] for f in frames if f["type"] == "stdout")
    stderr = "".join(f["data"] for f in frames if f["type"] == "stderr")
    assert "hello" in stdout
    assert "oops" in stderr
    assert frames[-1]["exit_code"] == 0


# ---------------------------------------------------------------------------
# 2B：持久工作区与过期清理
# ---------------------------------------------------------------------------


def test_persistent_workspace_keeps_files_between_runs(
    sandbox_server, tmp_path, monkeypatch
):
    monkeypatch.setattr(sandbox_server, "PERSIST_ROOT", tmp_path)
    workspace = (
        "11111111-1111-1111-1111-111111111111/"
        "22222222-2222-2222-2222-222222222222"
    )

    first = sandbox_server.execute_code(
        "open('a.txt','w').write('hello')", 10, workspace=workspace
    )
    assert first.exit_code == 0
    assert (tmp_path / workspace / "a.txt").is_file()
    assert [a.filename for a in first.artifacts] == ["a.txt"]

    second = sandbox_server.execute_code(
        "print(open('a.txt').read())", 10, workspace=workspace
    )
    assert second.stdout.strip() == "hello"
    # 本次没改动的旧文件不重复回收（否则每轮都把全部历史产物再发一遍）
    assert second.artifacts == []


def test_invalid_workspace_falls_back_to_one_shot(
    sandbox_server, tmp_path, monkeypatch
):
    monkeypatch.setattr(sandbox_server, "PERSIST_ROOT", tmp_path)

    result = sandbox_server.execute_code("print(1)", 10, workspace="../../etc")

    assert result.exit_code == 0
    assert result.stdout.strip() == "1"


def test_cleanup_removes_files_older_than_retention(
    sandbox_server, tmp_path, monkeypatch
):
    import os
    import time as _time

    monkeypatch.setattr(sandbox_server, "PERSIST_ROOT", tmp_path)
    monkeypatch.setattr(sandbox_server, "WORKSPACE_RETENTION_DAYS", 7)
    workspace = tmp_path / "u" / "c"
    workspace.mkdir(parents=True)
    old_file = workspace / "old.txt"
    new_file = workspace / "new.txt"
    old_file.write_text("x", encoding="utf-8")
    new_file.write_text("y", encoding="utf-8")
    past = _time.time() - 8 * 86400
    os.utime(old_file, (past, past))

    removed = sandbox_server.cleanup_old_workspaces()

    assert removed == 1
    assert not old_file.exists()
    assert new_file.exists()


def test_background_job_runs_and_reports(sandbox_server, tmp_path, monkeypatch):
    import time as _time

    monkeypatch.setattr(sandbox_server, "PERSIST_ROOT", tmp_path)
    monkeypatch.setattr(sandbox_server, "JOBS_ROOT", tmp_path / "jobs")
    workspace = "11111111-1111-1111-1111-111111111111"

    info = sandbox_server._start_background_job(
        "echo hello; sleep 0.3; echo bye", 10, workspace
    )
    job_id = info["job_id"]
    deadline = _time.time() + 10
    data = {}
    while _time.time() < deadline:
        data = sandbox_server.read_job(job_id)
        if data.get("status") == "done":
            break
        _time.sleep(0.1)

    assert data["status"] == "done"
    assert data["exit_code"] == 0
    assert "hello" in data["stdout"]
    assert "bye" in data["stdout"]
