"""Sandbox 代码执行服务（独立容器内运行，不依赖主应用代码）。

安全模型：
- 网络：容器只挂在 internal 网络上，无出网网关（compose 层面物理断网）；
- 进程：每次执行一个独立工作目录 + 新进程组，超时杀整组；
- 资源：RLIMIT_AS/RLIMIT_CPU/RLIMIT_FSIZE 进程级限额，容器层另有
  mem_limit/cpus/pids_limit 双保险；
- 即弃：工作目录在 tmpfs 上，执行完即删；
- 输出：stdout/stderr 各截 32KB；产物限 5 个文件、单个 2MB、扩展名白名单。
"""

import base64
import os
import resource
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

MAX_CODE_CHARS = 20000
MAX_OUTPUT_CHARS = 32768
MAX_ARTIFACTS = 5
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024
ARTIFACT_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".csv", ".json", ".txt", ".md",
    ".pptx", ".docx", ".xlsx", ".pdf",
}
DEFAULT_TIMEOUT_S = 20
MAX_TIMEOUT_S = 30
# RLIMIT_AS 限的是虚拟地址空间：numpy/matplotlib 导入时 VSZ 即可超过 400MB
# （实测 400MB 会让 import 卡死），放宽到 1GB；容器层 mem_limit=512m 仍是
# 物理内存硬顶，本限额只作为单进程的二道闸。
MEMORY_LIMIT_MB = 1024
CPU_LIMIT_S = 40

WORK_ROOT = Path("/tmp/sandbox")

app = FastAPI(title="lab-sandbox", docs_url=None, redoc_url=None)
EXPECTED_TOKEN = os.environ.get("SANDBOX_TOKEN", "")


class ExecuteRequest(BaseModel):
    code: str = Field(min_length=1, max_length=MAX_CODE_CHARS)
    timeout_s: int = Field(default=DEFAULT_TIMEOUT_S, ge=1, le=MAX_TIMEOUT_S)


class ShellRequest(BaseModel):
    command: str = Field(min_length=1, max_length=MAX_CODE_CHARS)
    timeout_s: int = Field(default=DEFAULT_TIMEOUT_S, ge=1, le=MAX_TIMEOUT_S)


class ArtifactOut(BaseModel):
    filename: str
    size_bytes: int
    content_b64: str


class ExecuteResponse(BaseModel):
    exit_code: int | None
    timed_out: bool
    stdout: str
    stderr: str
    duration_ms: int
    artifacts: list[ArtifactOut]


def _apply_rlimits() -> None:  # 由子进程在启动前执行（preexec_fn）
    memory = MEMORY_LIMIT_MB * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_LIMIT_S, CPU_LIMIT_S))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_ARTIFACT_BYTES, MAX_ARTIFACT_BYTES))


_SENSITIVE_MARKERS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "PASSWD")


def _child_env() -> dict[str, str]:
    """子进程环境：剔除令牌/密钥类变量（python -I 不清除普通环境变量）。"""
    return {
        name: value
        for name, value in os.environ.items()
        if not any(marker in name.upper() for marker in _SENSITIVE_MARKERS)
    }


def _clip(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + "\n...[output truncated]"


def _collect_artifacts(
    workdir: Path, skip_names: set[str] | None = None
) -> list[ArtifactOut]:
    skip = skip_names or {"script.py"}
    artifacts: list[ArtifactOut] = []
    for path in sorted(workdir.iterdir()):
        if path.name in skip or not path.is_file():
            continue
        if path.suffix.lower() not in ARTIFACT_EXTENSIONS:
            continue
        if len(artifacts) >= MAX_ARTIFACTS:
            break
        size = path.stat().st_size
        if size <= 0 or size > MAX_ARTIFACT_BYTES:
            continue
        artifacts.append(
            ArtifactOut(
                filename=path.name,
                size_bytes=size,
                content_b64=base64.b64encode(path.read_bytes()).decode("ascii"),
            )
        )
    return artifacts


def _execute_command(
    argv: list[str], timeout_s: int, *, skip_names: set[str] | None = None
) -> ExecuteResponse:
    """在临时工作目录执行命令并收集输出与产物（python / shell 共用）。"""
    import time

    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="run-", dir=str(WORK_ROOT)))
    skip_names = skip_names or set()

    started = time.perf_counter()
    process = subprocess.Popen(
        argv,
        cwd=str(workdir),
        env=_child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=_apply_rlimits,
        start_new_session=True,
    )
    timed_out = False
    try:
        stdout, stderr = process.communicate(timeout=timeout_s)
        exit_code: int | None = process.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
        stdout, stderr = process.communicate()
        exit_code = None

    duration_ms = int((time.perf_counter() - started) * 1000)
    try:
        artifacts = _collect_artifacts(
            workdir, skip_names=skip_names
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    return ExecuteResponse(
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=_clip(stdout or ""),
        stderr=_clip(stderr or ""),
        duration_ms=duration_ms,
        artifacts=artifacts,
    )


def execute_code(code: str, timeout_s: int) -> ExecuteResponse:
    """执行一段 Python 代码并收集输出与产物（核心逻辑，便于独立测试）。"""
    WORK_ROOT.mkdir(parents=True, exist_ok=True)  # tmpfs 挂载点幂等创建
    workdir = Path(tempfile.mkdtemp(prefix="run-", dir=str(WORK_ROOT)))
    script = workdir / "script.py"
    script.write_text(code, encoding="utf-8")
    try:
        return _execute_command(
            ["python", "-I", str(script)], timeout_s, skip_names={"script.py"}
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)



@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/execute", response_model=ExecuteResponse)
async def execute(
    request: ExecuteRequest,
    x_sandbox_token: str | None = Header(default=None),
) -> ExecuteResponse:
    if not EXPECTED_TOKEN or x_sandbox_token != EXPECTED_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    return execute_code(request.code, request.timeout_s)


@app.post("/shell", response_model=ExecuteResponse)
def shell(
    payload: ShellRequest,
    x_sandbox_token: str = Header(default=""),
) -> ExecuteResponse:
    """在受限沙箱内执行 shell 命令（bash -lc），产物与输出规则同 /execute。"""
    if not EXPECTED_TOKEN or x_sandbox_token != EXPECTED_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    return _execute_command(
        ["bash", "-lc", payload.command], payload.timeout_s
    )
