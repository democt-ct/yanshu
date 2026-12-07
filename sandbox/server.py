"""Sandbox 代码执行服务（独立容器内运行，不依赖主应用代码）。

安全模型：
- 网络：容器只挂在 internal 网络上，无出网网关（compose 层面物理断网）；
- 进程：每次执行一个独立工作目录 + 新进程组，超时杀整组；
- 资源：RLIMIT_AS/RLIMIT_CPU/RLIMIT_FSIZE 进程级限额，容器层另有
  mem_limit/cpus/pids_limit 双保险；
- 即弃：工作目录在 tmpfs 上，执行完即删；
- 输出：stdout/stderr 各截 32KB；产物限 5 个文件、单个 2MB、扩展名白名单。
"""

import asyncio
import base64
import codecs
import contextlib
import json
import os
import queue
import re
import resource
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

MAX_CODE_CHARS = 60000
MAX_INPUT_FILE_BYTES = 50 * 1024 * 1024
MAX_INPUT_FILE_B64_CHARS = 70_000_000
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
# 持久工作区（2B）：挂载卷，按 <user_id>/<conversation_id> 分目录保留文件，
# 让"改上一次的 PPT"不用整文件重写；一次性调用仍用 tmpfs。
PERSIST_ROOT = Path(os.environ.get("SANDBOX_WORKSPACE_DIR", "/workspace"))
WORKSPACE_RETENTION_DAYS = float(os.environ.get("WORKSPACE_RETENTION_DAYS", "7"))
_WORKSPACE_RE = re.compile(r"^[0-9a-fA-F-]{8,40}(/[0-9a-fA-F-]{8,40})?$")

app = FastAPI(title="lab-sandbox", docs_url=None, redoc_url=None)
EXPECTED_TOKEN = os.environ.get("SANDBOX_TOKEN", "")


class SandboxInputFile(BaseModel):
    """主应用已鉴权的表格输入；固定文件名，杜绝路径穿越与任意文件写入。"""

    filename: str = Field(min_length=1, max_length=40)
    content_b64: str = Field(min_length=1, max_length=MAX_INPUT_FILE_B64_CHARS)

    @field_validator("filename")
    @classmethod
    def _validate_filename(cls, value: str) -> str:
        if value not in {"input.csv", "input.xlsx"}:
            raise ValueError("输入文件仅允许 input.csv / input.xlsx")
        return value

    @field_validator("content_b64")
    @classmethod
    def _validate_payload(cls, value: str) -> str:
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError("输入文件不是有效 base64") from exc
        if not raw or len(raw) > MAX_INPUT_FILE_BYTES:
            raise ValueError("输入文件为空或超过 50MB")
        return value


class ExecuteRequest(BaseModel):
    code: str = Field(min_length=1, max_length=MAX_CODE_CHARS)
    timeout_s: int = Field(default=DEFAULT_TIMEOUT_S, ge=1, le=MAX_TIMEOUT_S)
    # 持久工作区标识 <user_id>/<conversation_id>；为空则一次性 tmpfs
    workspace: str | None = Field(default=None, max_length=90)
    input_file: SandboxInputFile | None = None


class ShellRequest(BaseModel):
    command: str = Field(min_length=1, max_length=MAX_CODE_CHARS)
    timeout_s: int = Field(default=DEFAULT_TIMEOUT_S, ge=1, le=MAX_TIMEOUT_S)
    workspace: str | None = Field(default=None, max_length=90)


class ArtifactOut(BaseModel):
    filename: str
    size_bytes: int
    content_b64: str


class RenderRequest(BaseModel):
    """文档真实渲染（2026-11-19）：pptx/docx/pdf → 每页 PNG（base64）。

    workspace 与 filename 定位持久工作区里的第一层文件；中文文件名放行。
    """

    workspace: str = Field(min_length=1, max_length=90)
    filename: str = Field(min_length=1, max_length=200)
    width: int = Field(default=1024, ge=480, le=1920)


class RenderPage(BaseModel):
    page: int
    width: int
    height: int
    png_b64: str


class RenderResponse(BaseModel):
    ok: bool
    total_pages: int = 0
    pages: list[RenderPage] = []
    duration_ms: int = 0
    error: str = ""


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
    workdir: Path,
    skip_names: set[str] | None = None,
    modified_after: float | None = None,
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
        stat = path.stat()
        if modified_after is not None and stat.st_mtime < modified_after:
            continue  # 持久工作区：只回收本次运行改动的文件
        size = stat.st_size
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


def _resolve_workdir(workspace: str | None) -> tuple[Path, bool]:
    """返回 (工作目录, 是否持久)。非法 workspace 退回一次性 tmpfs。"""
    raw = (workspace or "").strip()
    if raw and _WORKSPACE_RE.match(raw):
        path = PERSIST_ROOT / raw
        path.mkdir(parents=True, exist_ok=True)
        return path, True
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="run-", dir=str(WORK_ROOT))), False


# 可渲染的文档类型 → LibreOffice 转换器行为一致（转换后统一走 PDF）
_RENDER_EXTS = {".pptx", ".docx", ".pdf", ".xlsx"}
_RENDER_NAME_BAD = set('/\\:*?"<>|')


def _safe_render_name(filename: str) -> bool:
    name = (filename or "").strip()
    if not name or len(name) > 200:
        return False
    if name in (".", "..") or name.startswith(".") or ".." in name:
        return False
    if any(ch in _RENDER_NAME_BAD or ord(ch) < 32 for ch in name):
        return False
    return Path(name).suffix.lower() in _RENDER_EXTS


def _render_document(
    workspace: str, filename: str, width: int, timeout_s: float = 120.0
) -> RenderResponse:
    """把持久工作区里的文档渲染成逐页 PNG（soffice 转 PDF → pdftoppm 转图）。

    模型"看图"自检与右侧缩略图共用；soffice 用独立 UserInstallation 配置目录，
    避免并发实例抢同一个 profile 锁。失败返回 ok=False + 可读原因。
    """
    started = time.perf_counter()
    workdir, persistent = _resolve_workdir(workspace)
    if not persistent:
        return RenderResponse(ok=False, error="workspace 不合法（需为持久工作区）")
    if not _safe_render_name(filename):
        return RenderResponse(ok=False, error="不支持的文件名或类型（仅 pptx/docx/xlsx/pdf）")
    src = workdir / filename
    if not src.is_file() or src.stat().st_size <= 0:
        return RenderResponse(ok=False, error="文件不存在或为空（先用 run_shell 生成并确认路径）")

    tmpdir = Path(tempfile.mkdtemp(prefix="render-", dir="/tmp/sandbox"))
    try:
        profile = Path(tempfile.mkdtemp(prefix="soffice-prof-", dir="/tmp/sandbox"))
        # -env: 必须是 soffice 的第一个参数（否则被忽略 → 只读配置目录报
        # "no valid pipe path found"）
        soffice_cmd = [
            "soffice",
            f"-env:UserInstallation=file://{profile}",
            "--headless",
            "--norestore",
            "--nolockcheck",
        ]
        if src.suffix.lower() != ".pdf":
            soffice_cmd += [
                "--convert-to",
                "pdf",
                "--outdir",
                str(tmpdir),
                str(src),
            ]
            try:
                conv = subprocess.run(
                    soffice_cmd,
                    cwd=str(tmpdir),
                    capture_output=True,
                    timeout=min(timeout_s, 90.0),
                    env=_render_env(),
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return RenderResponse(ok=False, error="文档转换超时（soffice 渲染过慢）")
            except FileNotFoundError:
                return RenderResponse(ok=False, error="沙箱缺少 LibreOffice（镜像未更新）")
            pdf_path = tmpdir / (src.stem + ".pdf")
            if not pdf_path.is_file():
                detail = (conv.stderr or conv.stdout or b"")[:300].decode("utf-8", "replace")
                return RenderResponse(
                    ok=False, error=f"文档转换失败（{detail.strip() or '未产出 PDF'}）"
                )
        else:
            pdf_path = tmpdir / "input.pdf"
            pdf_path.write_bytes(src.read_bytes())
        try:
            subprocess.run(
                [
                    "pdftoppm",
                    "-png",
                    "-scale-to-x",
                    str(width),
                    "-scale-to-y",
                    "-1",
                    str(pdf_path),
                    str(tmpdir / "page"),
                ],
                capture_output=True,
                timeout=min(timeout_s, 60.0),
                env=_render_env(),
                check=False,
            )
        except FileNotFoundError:
            return RenderResponse(ok=False, error="沙箱缺少 poppler-utils（镜像未更新）")
        pngs = sorted(tmpdir.glob("page-*.png"))
        pages: list[RenderPage] = []
        for idx, png in enumerate(pngs, start=1):
            raw = png.read_bytes()
            dims = _png_size(raw)
            pages.append(
                RenderPage(
                    page=idx,
                    width=dims[0],
                    height=dims[1],
                    png_b64=base64.b64encode(raw).decode("ascii"),
                )
            )
        if not pages:
            return RenderResponse(ok=False, error="渲染结果为空（文档可能没有页面）")
        return RenderResponse(
            ok=True,
            total_pages=len(pages),
            pages=pages,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _render_env() -> dict[str, str]:
    """soffice 渲染子进程环境：只读 rootfs 下 HOME/XDG 必须指向 tmpfs。

    否则 soffice 报 "no valid pipe path found"（无法创建配置/管道目录）。
    """
    base = Path("/tmp/sandbox")
    home = base / "soffice-home"
    env = _child_env()
    for sub in ("soffice-home", ".config", ".cache"):
        (base / sub).mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "HOME": str(home),
            "TMPDIR": str(base),  # 只读 rootfs：临时文件必须落 tmpfs
            "XDG_CONFIG_HOME": str(base / ".config"),
            "XDG_CACHE_HOME": str(base / ".cache"),
            "SAL_USE_VCLPLUGIN": "svp",  # headless 软件渲染
        }
    )
    return env


def _png_size(raw: bytes) -> tuple[int, int]:
    """从 PNG 头读宽高（IHDR 位于固定偏移，零依赖）。"""
    if len(raw) >= 24 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")
    return 0, 0


def list_workspace_files(workspace: str) -> dict:
    """列出持久工作区第一层的文件（右侧「文件」tab / 模型自查用）。"""
    workdir, persistent = _resolve_workdir(workspace)
    if not persistent:
        return {"ok": False, "error": "workspace 不合法", "files": []}
    files = []
    for path in sorted(workdir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not path.is_file() or path.name.startswith("."):
            continue
        stat = path.stat()
        files.append(
            {
                "name": path.name,
                "size_bytes": stat.st_size,
                "mtime": int(stat.st_mtime),
                "ext": path.suffix.lower().lstrip("."),
            }
        )
        if len(files) >= 100:
            break
    return {"ok": True, "files": files}


def cleanup_old_workspaces(now: float | None = None) -> int:
    """删除持久工作区中超过保留天数的文件与空目录（不碰进行中会话）。"""
    if not PERSIST_ROOT.is_dir():
        return 0
    cutoff = (now if now is not None else time.time()) - WORKSPACE_RETENTION_DAYS * 86400
    removed = 0
    for root, _dirs, files in os.walk(PERSIST_ROOT, topdown=False):
        for name in files:
            path = Path(root) / name
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        if Path(root) == PERSIST_ROOT:
            continue
        try:
            if not any(Path(root).iterdir()) and Path(root).stat().st_mtime < cutoff:
                # 空目录且本身足够旧才删，避免删掉刚创建的工作区
                Path(root).rmdir()
        except OSError:
            continue
    return removed


async def _cleanup_loop() -> None:
    while True:
        try:
            removed = await asyncio.to_thread(cleanup_old_workspaces)
            if removed:
                print(f"workspace cleanup removed {removed} files", flush=True)
            await asyncio.to_thread(_cleanup_old_jobs)
        except Exception as exc:  # noqa: BLE001 —— 清理失败不能让服务退出
            print(f"workspace cleanup failed: {exc}", flush=True)
        await asyncio.sleep(6 * 3600)


# ---------------------------------------------------------------------------
# 后台命令（2B）：起一个独立进程写日志文件，agent 可先继续做别的事，
# 之后用 job_id 轮询输出/产物。进程状态在内存 + 状态文件里，容器重启即丢。
# ---------------------------------------------------------------------------

JOBS_ROOT = Path("/tmp/sandbox/jobs")
MAX_BACKGROUND_TIMEOUT_S = 1800
_JOBS: dict[str, subprocess.Popen] = {}
_JOBS_LOCK = threading.Lock()


def _job_dir(job_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", job_id or ""):
        raise ValueError("job_id 不合法")
    return JOBS_ROOT / job_id


def _tail_file(path: Path, limit: int = 8000) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return data[-limit:]


def _start_background_job(
    command: str, timeout_s: int, workspace: str | None
) -> dict[str, str]:
    """启动后台命令，立即返回 job_id；输出写日志文件，完成后写 status.json。"""
    timeout_s = max(1, min(int(timeout_s), MAX_BACKGROUND_TIMEOUT_S))
    workdir, persistent = _resolve_workdir(workspace)
    job_id = uuid.uuid4().hex
    job_dir = _job_dir(job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    out_path = job_dir / "stdout.log"
    err_path = job_dir / "stderr.log"
    started = time.time()
    # 文件句柄由后台线程在进程结束后关闭（生命周期跨线程），不能用 with
    out = open(out_path, "wb")  # noqa: SIM115
    err = open(err_path, "wb")  # noqa: SIM115
    try:
        process = subprocess.Popen(
            ["bash", "-lc", command],
            cwd=str(workdir),
            env=_child_env(),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            preexec_fn=_apply_rlimits,
            start_new_session=True,
        )
    except Exception:
        out.close()
        err.close()
        raise

    def _watch() -> None:
        timed_out = False
        try:
            process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_group(process)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
        finally:
            out.close()
            err.close()
        artifacts = _collect_artifacts(
            workdir, modified_after=started
        ) if persistent else []
        status = {
            "status": "done",
            "exit_code": process.returncode,
            "timed_out": timed_out,
            "started_at": started,
            "duration_ms": int((time.time() - started) * 1000),
            "artifacts": [
                {
                    "filename": art.filename,
                    "size_bytes": art.size_bytes,
                    "content_b64": art.content_b64,
                }
                for art in artifacts
            ],
        }
        with contextlib.suppress(OSError):
            (job_dir / "status.json").write_text(
                json.dumps(status, ensure_ascii=False), encoding="utf-8"
            )
        if not persistent:
            shutil.rmtree(workdir, ignore_errors=True)

    threading.Thread(target=_watch, daemon=True).start()
    with _JOBS_LOCK:
        _JOBS[job_id] = process
    with contextlib.suppress(OSError):
        (job_dir / "meta.json").write_text(
            json.dumps(
                {
                    "command": command,
                    "timeout_s": timeout_s,
                    "workspace": workspace,
                    "started_at": started,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    return {"job_id": job_id, "status": "running"}


def read_job(job_id: str) -> dict:
    """读取后台任务状态：运行中给输出尾部，结束后给退出码/耗时/产物。"""
    try:
        job_dir = _job_dir(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not job_dir.is_dir():
        raise HTTPException(status_code=404, detail="job not found")
    status_path = job_dir / "status.json"
    data: dict = {}
    if status_path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            data = json.loads(status_path.read_text(encoding="utf-8"))
    return {
        "job_id": job_id,
        "status": data.get("status", "running"),
        "stdout": _tail_file(job_dir / "stdout.log"),
        "stderr": _tail_file(job_dir / "stderr.log"),
        **data,
    }


def cancel_job(job_id: str) -> dict:
    try:
        job_dir = _job_dir(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not job_dir.is_dir():
        raise HTTPException(status_code=404, detail="job not found")
    with _JOBS_LOCK:
        process = _JOBS.get(job_id)
    if process is not None and process.poll() is None:
        _kill_process_group(process)
    return {"job_id": job_id, "status": "cancelled"}


def _cleanup_old_jobs() -> int:
    """后台任务日志保留 1 天。"""
    if not JOBS_ROOT.is_dir():
        return 0
    cutoff = time.time() - 86400
    removed = 0
    for job_dir in JOBS_ROOT.iterdir():
        if not job_dir.is_dir():
            continue
        try:
            if job_dir.stat().st_mtime < cutoff:
                shutil.rmtree(job_dir, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def _execute_command(
    argv: list[str],
    timeout_s: int,
    *,
    skip_names: set[str] | None = None,
    workdir: Path | None = None,
    persistent: bool = False,
    modified_after: float | None = None,
) -> ExecuteResponse:
    """在工作目录执行命令并收集输出与产物（python / shell 共用）。

    workdir 为空时用一次性 tmpfs；传入持久工作区时保留文件，供下次增量修改。
    """
    import time

    if workdir is None:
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
            workdir, skip_names=skip_names, modified_after=modified_after
        )
    finally:
        if not persistent:
            shutil.rmtree(workdir, ignore_errors=True)

    return ExecuteResponse(
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=_clip(stdout or ""),
        stderr=_clip(stderr or ""),
        duration_ms=duration_ms,
        artifacts=artifacts,
    )


def _materialize_input_file(
    workdir: Path, input_file: SandboxInputFile | None
) -> set[str]:
    """把已校验表格写入工作目录，并返回产物收集时应排除的文件名。"""
    if input_file is None:
        return set()
    path = workdir / input_file.filename
    path.write_bytes(base64.b64decode(input_file.content_b64, validate=True))
    return {input_file.filename}


def execute_code(
    code: str,
    timeout_s: int,
    workspace: str | None = None,
    input_file: SandboxInputFile | None = None,
) -> ExecuteResponse:
    """执行一段 Python 代码并收集输出与产物（核心逻辑，便于独立测试）。"""
    workdir, persistent = _resolve_workdir(workspace)
    input_names = _materialize_input_file(workdir, input_file)
    script = workdir / "script.py"
    script.write_text(code, encoding="utf-8")
    try:
        return _execute_command(
            ["python", "-I", str(script)],
            timeout_s,
            skip_names={"script.py", *input_names},
            workdir=workdir,
            persistent=persistent,
            modified_after=time.time() if persistent else None,
        )
    finally:
        if not persistent:
            shutil.rmtree(workdir, ignore_errors=True)



STREAM_READ_BYTES = 4096


def _ndjson(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False) + "\n"


def _kill_process_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()


def _pump_output(pipe, name: str, sink: queue.Queue) -> None:
    """把子进程输出按块推入队列；有数据就推，不等换行（进度条也能实时看到）。"""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    try:
        while True:
            chunk = os.read(pipe.fileno(), STREAM_READ_BYTES)
            if not chunk:
                tail = decoder.decode(b"", final=True)
                if tail:
                    sink.put((name, tail))
                return
            text = decoder.decode(chunk)
            if text:
                sink.put((name, text))
    except OSError:
        # 进程被杀后管道可能读到错误：当作输出结束
        return
    finally:
        sink.put((name, None))


def _stream_command(
    argv: list[str],
    timeout_s: int,
    workdir: Path,
    *,
    skip_names: set[str] | None = None,
    persistent: bool = False,
    modified_after: float | None = None,
) -> Iterator[str]:
    """执行命令并以 NDJSON 帧流式产出：stdout/stderr 增量 + 结束帧。

    安全模型与 _execute_command 完全一致（限额/超时杀组/产物白名单），区别
    只在输出边产生边下发，而不是等进程结束一次性返回。
    """
    started = time.perf_counter()
    process = subprocess.Popen(
        argv,
        cwd=str(workdir),
        env=_child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        preexec_fn=_apply_rlimits,
        start_new_session=True,
    )
    sink: queue.Queue = queue.Queue()
    readers = [
        threading.Thread(
            target=_pump_output, args=(process.stdout, "stdout", sink), daemon=True
        ),
        threading.Thread(
            target=_pump_output, args=(process.stderr, "stderr", sink), daemon=True
        ),
    ]
    for reader in readers:
        reader.start()

    sent = {"stdout": 0, "stderr": 0}
    open_streams = len(readers)
    timed_out = False
    deadline = started + timeout_s

    def _frames(name: str, text: str) -> Iterator[str]:
        room = MAX_OUTPUT_CHARS - sent[name]
        if room <= 0:
            return
        piece = text[:room]
        sent[name] += len(piece)
        yield _ndjson({"type": name, "data": piece})

    try:
        while open_streams > 0:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                timed_out = True
                _kill_process_group(process)
                break
            try:
                name, text = sink.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if text is None:
                open_streams -= 1
                continue
            yield from _frames(name, text)
        # 超时或一侧先 EOF：把另一侧已缓冲的输出排空（限时，防止挂住）
        drain_deadline = time.perf_counter() + 1.0
        while time.perf_counter() < drain_deadline:
            try:
                name, text = sink.get(timeout=0.1)
            except queue.Empty:
                break
            if text is None:
                continue
            yield from _frames(name, text)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill_process_group(process)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
    finally:
        for reader in readers:
            reader.join(timeout=1)
        for pipe in (process.stdout, process.stderr):
            with contextlib.suppress(OSError):
                pipe.close()

    duration_ms = int((time.perf_counter() - started) * 1000)
    artifacts = _collect_artifacts(
        workdir, skip_names=skip_names, modified_after=modified_after
    )
    yield _ndjson(
        {
            "type": "end",
            "exit_code": None if timed_out else process.returncode,
            "timed_out": timed_out,
            "duration_ms": duration_ms,
            "artifacts": [
                {
                    "filename": art.filename,
                    "size_bytes": art.size_bytes,
                    "content_b64": art.content_b64,
                }
                for art in artifacts
            ],
        }
    )


def _stream_execute_code(
    code: str,
    timeout_s: int,
    workspace: str | None = None,
    input_file: SandboxInputFile | None = None,
) -> Iterator[str]:
    """流式执行 Python 代码（持久工作区保留文件，一次性工作区执行完即删）。"""
    workdir, persistent = _resolve_workdir(workspace)
    input_names = _materialize_input_file(workdir, input_file)
    script = workdir / "script.py"
    script.write_text(code, encoding="utf-8")
    try:
        yield from _stream_command(
            ["python", "-I", str(script)],
            timeout_s,
            workdir,
            skip_names={"script.py", *input_names},
            persistent=persistent,
            modified_after=time.time() if persistent else None,
        )
    finally:
        if not persistent:
            shutil.rmtree(workdir, ignore_errors=True)


def _stream_shell(
    command: str, timeout_s: int, workspace: str | None = None
) -> Iterator[str]:
    """流式执行 shell 命令（bash -lc）；持久工作区同上。"""
    workdir, persistent = _resolve_workdir(workspace)
    try:
        yield from _stream_command(
            ["bash", "-lc", command],
            timeout_s,
            workdir,
            persistent=persistent,
            modified_after=time.time() if persistent else None,
        )
    finally:
        if not persistent:
            shutil.rmtree(workdir, ignore_errors=True)


@app.on_event("startup")
async def _start_workspace_cleanup() -> None:
    """启动即清理一次，之后每 6 小时清理超过保留期的持久工作区文件。"""
    asyncio.create_task(_cleanup_loop())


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
    return execute_code(request.code, request.timeout_s, request.workspace, request.input_file)


@app.post("/shell", response_model=ExecuteResponse)
def shell(
    payload: ShellRequest,
    x_sandbox_token: str = Header(default=""),
) -> ExecuteResponse:
    """在受限沙箱内执行 shell 命令（bash -lc），产物与输出规则同 /execute。"""
    if not EXPECTED_TOKEN or x_sandbox_token != EXPECTED_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    workdir, persistent = _resolve_workdir(payload.workspace)
    try:
        return _execute_command(
            ["bash", "-lc", payload.command],
            payload.timeout_s,
            workdir=workdir,
            persistent=persistent,
            modified_after=time.time() if persistent else None,
        )
    finally:
        if not persistent:
            shutil.rmtree(workdir, ignore_errors=True)


def _stream_headers() -> dict[str, str]:
    # 禁用各级缓冲：nginx 与浏览器都要看到"边跑边出"
    return {
        "Cache-Control": "no-store",
        "X-Accel-Buffering": "no",
    }


@app.post("/execute/stream")
def execute_stream(
    request: ExecuteRequest,
    x_sandbox_token: str | None = Header(default=None),
) -> StreamingResponse:
    """流式执行 Python 代码：NDJSON，stdout/stderr 增量 + 结束帧。"""
    if not EXPECTED_TOKEN or x_sandbox_token != EXPECTED_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    return StreamingResponse(
        _stream_execute_code(
            request.code, request.timeout_s, request.workspace, request.input_file
        ),
        media_type="application/x-ndjson",
        headers=_stream_headers(),
    )


@app.post("/shell/stream")
def shell_stream(
    payload: ShellRequest,
    x_sandbox_token: str = Header(default=""),
) -> StreamingResponse:
    """流式执行 shell 命令：NDJSON，stdout/stderr 增量 + 结束帧。"""
    if not EXPECTED_TOKEN or x_sandbox_token != EXPECTED_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    return StreamingResponse(
        _stream_shell(payload.command, payload.timeout_s, payload.workspace),
        media_type="application/x-ndjson",
        headers=_stream_headers(),
    )


@app.post("/render", response_model=RenderResponse)
async def render_document(
    payload: RenderRequest,
    x_sandbox_token: str = Header(default=""),
) -> RenderResponse:
    """文档真实渲染（2026-11-19）：pptx/docx/xlsx/pdf → 逐页 PNG（base64）。

    模型生成 PPT 后可"看到"真实页面做版式自检；右侧产物预览同源。
    """
    if not EXPECTED_TOKEN or x_sandbox_token != EXPECTED_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    return await asyncio.to_thread(
        _render_document, payload.workspace, payload.filename, payload.width
    )


class WorkspaceListRequest(BaseModel):
    workspace: str = Field(min_length=1, max_length=90)


@app.post("/workspace/list")
async def workspace_list(
    payload: WorkspaceListRequest,
    x_sandbox_token: str = Header(default=""),
) -> dict:
    """列出持久工作区第一层文件（右侧「文件」tab）。"""
    if not EXPECTED_TOKEN or x_sandbox_token != EXPECTED_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    return await asyncio.to_thread(list_workspace_files, payload.workspace)


class WorkspaceReadRequest(BaseModel):
    workspace: str = Field(min_length=1, max_length=90)
    name: str = Field(min_length=1, max_length=200)
    max_chars: int = Field(default=20000, ge=1000, le=60000)


# 文本预览白名单：其余类型只给二进制（图片走 base64）
_TEXT_PREVIEW_EXTS = {
    ".txt", ".md", ".py", ".json", ".csv", ".log", ".html", ".css", ".js",
    ".yaml", ".yml", ".toml", ".xml", ".tex", ".bib",
}
_IMAGE_PREVIEW_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def _read_workspace_file(workspace: str, name: str, max_chars: int) -> dict:
    """读持久工作区第一层文件：文本返回内容、图片返回 base64、其他只给元信息。"""
    workdir, persistent = _resolve_workdir(workspace)
    if not persistent:
        return {"ok": False, "error": "workspace 不合法"}
    if not _safe_render_name(name) and Path(name).suffix.lower() not in (
        _TEXT_PREVIEW_EXTS | _IMAGE_PREVIEW_EXTS
    ):
        return {"ok": False, "error": "文件名不合法"}
    path = workdir / name
    if not path.is_file():
        return {"ok": False, "error": "文件不存在"}
    stat = path.stat()
    if stat.st_size <= 0:
        return {"ok": False, "error": "文件为空"}
    suffix = path.suffix.lower()
    if suffix in _IMAGE_PREVIEW_EXTS and stat.st_size <= MAX_ARTIFACT_BYTES:
        return {
            "ok": True,
            "name": name,
            "size_bytes": stat.st_size,
            "kind": "image",
            "b64": base64.b64encode(path.read_bytes()).decode("ascii"),
        }
    if suffix in _TEXT_PREVIEW_EXTS or suffix in {".ppt", ".doc", ".xls"}:
        text = path.read_text(encoding="utf-8", errors="replace")
        truncated = len(text) > max_chars
        return {
            "ok": True,
            "name": name,
            "size_bytes": stat.st_size,
            "kind": "text",
            "text": text[:max_chars],
            "truncated": truncated,
        }
    return {
        "ok": True,
        "name": name,
        "size_bytes": stat.st_size,
        "kind": "binary",
        "error": "该类型不支持内嵌预览",
    }


@app.post("/workspace/read")
async def workspace_read(
    payload: WorkspaceReadRequest,
    x_sandbox_token: str = Header(default=""),
) -> dict:
    """读取工作区文件内容（右侧「文件」tab 预览）。"""
    if not EXPECTED_TOKEN or x_sandbox_token != EXPECTED_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    return await asyncio.to_thread(
        _read_workspace_file, payload.workspace, payload.name, payload.max_chars
    )


class BackgroundRequest(BaseModel):
    command: str = Field(min_length=1, max_length=MAX_CODE_CHARS)
    timeout_s: int = Field(default=300, ge=1, le=MAX_BACKGROUND_TIMEOUT_S)
    workspace: str | None = Field(default=None, max_length=90)


@app.post("/shell/background")
def shell_background(
    payload: BackgroundRequest,
    x_sandbox_token: str = Header(default=""),
) -> dict:
    """启动后台命令：立即返回 job_id，输出与产物稍后用 /jobs/{id} 读取。"""
    if not EXPECTED_TOKEN or x_sandbox_token != EXPECTED_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    return _start_background_job(payload.command, payload.timeout_s, payload.workspace)


@app.get("/jobs/{job_id}")
def job_status(job_id: str, x_sandbox_token: str = Header(default="")) -> dict:
    """读取后台任务：运行中返回输出尾部，结束后返回退出码/产物。"""
    if not EXPECTED_TOKEN or x_sandbox_token != EXPECTED_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    return read_job(job_id)


@app.delete("/jobs/{job_id}")
def job_cancel(job_id: str, x_sandbox_token: str = Header(default="")) -> dict:
    """取消后台任务（杀掉整个进程组）。"""
    if not EXPECTED_TOKEN or x_sandbox_token != EXPECTED_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    return cancel_job(job_id)
