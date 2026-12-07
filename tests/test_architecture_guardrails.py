"""Executable architecture, migration, security, and frontend guardrails.

Replaces prose rules previously maintained manually in AGENTS.md / DEVELOPMENT.md,
and encodes recurring failure modes observed during blind ablation evaluation.
"""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app"
TEMPLATES_DIR = APP_DIR / "templates"
STATIC_JS_DIR = APP_DIR / "static" / "js"

# Pre-existing templates with hardcoded /static/ paths (frozen baseline; do not grow).
_LEGACY_HARDCODED_STATIC_ALLOWLIST = {
    "app/templates/agents/detail.html",
    "app/templates/base.html",
    "app/templates/chat/chat.html",
    "app/templates/knowledge_graph/index.html",
    "app/templates/library/insights.html",
    "app/templates/workflows/detail.html",
}

# Pre-existing service importing fastapi.HTTPException (frozen baseline; new services must raise domain exceptions).
_LEGACY_SERVICE_HTTP_EXCEPTION_ALLOWLIST = {
    "app/services/rate_limit_service.py",
}


def _iter_app_python_files():
    for path in sorted(APP_DIR.rglob("*.py")):
        if "agent_skills" in path.parts:
            continue
        yield path


def test_alembic_single_head_and_linear_history() -> None:
    """Alembic revision graph must have a single head and no broken parent links."""
    versions_dir = REPO_ROOT / "alembic" / "versions"
    revs: dict[str, str] = {}
    parents: dict[str, list[str]] = {}
    referenced_as_parent: set[str] = set()

    for path in sorted(versions_dir.glob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        m_rev = re.search(r'^revision(?:\s*:\s*[^=]+)?\s*=\s*[\'"]([^\'"]+)[\'"]', text, re.M)
        assert m_rev, f"Missing revision id in {path.name}"
        rev = m_rev.group(1)
        assert rev not in revs, f"Duplicate Alembic revision {rev}: {revs[rev]} vs {path.name}"
        revs[rev] = path.name

        m_down = re.search(r"^down_revision(?:\s*:\s*[^=]+)?\s*=\s*(.+)$", text, re.M)
        down_ids = re.findall(r'[\'"]([0-9a-fA-F_]+)[\'"]', m_down.group(1)) if m_down else []
        parents[rev] = down_ids
        referenced_as_parent.update(down_ids)

    missing_parents = [
        (rev, d) for rev, downs in parents.items() for d in downs if d not in revs
    ]
    assert not missing_parents, f"Broken down_revision references: {missing_parents}"

    heads = [rev for rev in revs if rev not in referenced_as_parent]
    assert len(heads) == 1, f"Alembic history has diverged; expected 1 head, found {heads}"


def test_no_create_all_in_app() -> None:
    """Production schema changes must use Alembic migrations, never create_all()."""
    offenders = [
        p.relative_to(REPO_ROOT).as_posix()
        for p in _iter_app_python_files()
        if "create_all(" in p.read_text(encoding="utf-8", errors="replace")
    ]
    assert not offenders, f"create_all() forbidden in app/: {offenders}"


def test_no_legacy_sqlalchemy_query() -> None:
    """Use SQLAlchemy 2.0 select() style instead of legacy session.query()."""
    offenders = []
    for path in _iter_app_python_files():
        src = path.read_text(encoding="utf-8", errors="replace")
        if re.search(r"\b(?:db|session)\.query\(", src):
            offenders.append(path.relative_to(REPO_ROOT).as_posix())
    assert not offenders, f"Legacy SQLAlchemy .query() found in: {offenders}"


def test_router_endpoints_are_async() -> None:
    """All FastAPI route handlers in app/routers/ must be async def."""
    sync_endpoints = []
    for path in sorted((APP_DIR / "routers").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr in {"get", "post", "put", "patch", "delete"}
                ):
                    rel = path.relative_to(REPO_ROOT).as_posix()
                    sync_endpoints.append(f"{rel}:{node.lineno}:{node.name}")
    assert not sync_endpoints, f"Sync FastAPI router endpoints found: {sync_endpoints}"


def test_services_do_not_import_fastapi_http_exception() -> None:
    """Services must raise domain exceptions instead of coupling to fastapi.HTTPException.

    Converted from recurring ablation failure mode (observed in 2/9 runs).
    """
    violations = []
    for path in sorted((APP_DIR / "services").glob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in _LEGACY_SERVICE_HTTP_EXCEPTION_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("fastapi")
                and any(alias.name == "HTTPException" for alias in node.names)
            ):
                violations.append(f"{rel}:{node.lineno}")
    assert not violations, f"Services importing fastapi.HTTPException: {violations}"


def test_pgvector_uses_settings_dimension() -> None:
    """All pgvector columns in app/models/ must reference settings.embedding_dimension."""
    hardcoded = []
    for path in sorted((APP_DIR / "models").glob("*.py")):
        src = path.read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(r"(?:Async)?Vector\(\s*(\d+)\s*\)", src):
            rel = path.relative_to(REPO_ROOT).as_posix()
            hardcoded.append(f"{rel}: Vector({match.group(1)})")
    assert not hardcoded, f"Hardcoded pgvector dimensions found: {hardcoded}"


def test_httpx_clients_specify_timeout() -> None:
    """Every httpx.AsyncClient / httpx.Client construction in app/ must pass timeout=."""
    missing = []
    for path in _iter_app_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"AsyncClient", "Client"}
            ):
                kws = {kw.arg for kw in node.keywords}
                if "timeout" not in kws:
                    rel = path.relative_to(REPO_ROOT).as_posix()
                    missing.append(f"{rel}:{node.lineno}")
    assert not missing, f"httpx client missing explicit timeout=: {missing}"


def test_auth_cookies_enforce_httponly_and_samesite() -> None:
    """Every set_cookie() call in app/ must explicitly configure httponly and samesite."""
    violations = []
    for path in _iter_app_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "set_cookie"
            ):
                kws = {kw.arg: kw.value for kw in node.keywords}
                rel = path.relative_to(REPO_ROOT).as_posix()
                if "httponly" not in kws or "samesite" not in kws:
                    violations.append(f"{rel}:{node.lineno} missing httponly/samesite")
                elif isinstance(kws["httponly"], ast.Constant) and kws["httponly"].value is not True:
                    violations.append(f"{rel}:{node.lineno} httponly must be True")
    assert not violations, f"Insecure cookie configuration: {violations}"


def test_nginx_and_fastapi_upload_limit_match() -> None:
    """Nginx client_max_body_size must match app/config.py default max_upload_size_mb."""
    nginx_conf = (REPO_ROOT / "nginx" / "nginx.conf").read_text(encoding="utf-8", errors="replace")
    m_nginx = re.search(r"client_max_body_size\s+(\d+)[mM];", nginx_conf)
    assert m_nginx, "client_max_body_size not found in nginx/nginx.conf"
    nginx_mb = int(m_nginx.group(1))

    config_src = (APP_DIR / "config.py").read_text(encoding="utf-8", errors="replace")
    m_cfg = re.search(r"max_upload_size_mb\s*:\s*int\s*=\s*Field\(\s*default=(\d+)", config_src)
    assert m_cfg, "max_upload_size_mb default not found in app/config.py"
    fastapi_mb = int(m_cfg.group(1))

    assert nginx_mb == fastapi_mb, f"Upload limit mismatch: nginx={nginx_mb}M vs FastAPI={fastapi_mb}M"


def test_celery_beat_service_present_when_schedule_defined() -> None:
    """If Celery defines beat_schedule, docker-compose.yml must declare a celery-beat service."""
    celery_src = (APP_DIR / "tasks" / "celery_app.py").read_text(encoding="utf-8", errors="replace")
    if "beat_schedule" not in celery_src:
        pytest.skip("No beat_schedule defined")
    compose_src = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8", errors="replace")
    assert re.search(r"^\s+celery-beat\s*:", compose_src, re.M), (
        "beat_schedule is configured in celery_app.py but celery-beat service is missing in docker-compose.yml"
    )


def test_production_rejects_default_secrets() -> None:
    """Production Settings must reject default 'change-me' secrets and insecure cookies."""
    from app.config import Settings

    insecure = Settings(
        _env_file=None,
        APP_ENV="production",
        SECRET_KEY="change-me",
        JWT_SECRET="change-me",
        COOKIE_SECURE=True,
    )
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        insecure.validate_production_settings()

    insecure_cookie = Settings(
        _env_file=None,
        APP_ENV="production",
        SECRET_KEY="real-prod-secret-key",
        JWT_SECRET="real-prod-jwt-secret",
        COOKIE_SECURE=False,
    )
    with pytest.raises(RuntimeError, match="COOKIE_SECURE"):
        insecure_cookie.validate_production_settings()


def test_marked_parse_paired_with_dompurify() -> None:
    """Every JS or HTML file calling marked.parse must sanitize output with DOMPurify."""
    offenders = []
    for base in (STATIC_JS_DIR, TEMPLATES_DIR):
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if path.suffix not in {".js", ".html"} or "vendor" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "marked.parse" in text and "DOMPurify" not in text:
                offenders.append(path.relative_to(REPO_ROOT).as_posix())
    assert not offenders, f"marked.parse without DOMPurify sanitization: {offenders}"


def test_templates_no_new_hardcoded_static_paths() -> None:
    """Templates must use url_for('static', path=...) instead of hardcoded /static/ URLs."""
    violations = []
    for path in sorted(TEMPLATES_DIR.rglob("*.html")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in _LEGACY_HARDCODED_STATIC_ALLOWLIST:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if re.search(r'(?:src|href)=[\'"]/static/', text):
            violations.append(rel)
    assert not violations, f"New templates with hardcoded /static/ paths: {violations}"


def test_gitignore_protects_sensitive_paths() -> None:
    """Sensitive files, uploads, backups, and private dirs must stay gitignored."""
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8", errors="replace")
    required = {".env", "uploads/*", "backups/", ".reasonix/", ".zcode/"}
    lines = {line.strip() for line in gitignore.splitlines() if line.strip() and not line.strip().startswith("#")}
    missing = sorted(required - lines)
    assert not missing, f"Missing required .gitignore entries: {missing}"
