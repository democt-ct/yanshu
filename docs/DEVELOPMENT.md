# 研枢 — 开发文档

> **版本：** v1.0
> **最后更新：** 2026-11-23
> **配套文档：** [ARCHITECTURE.md](./ARCHITECTURE.md)

---

## 目录

1. [开发环境要求](#1-开发环境要求)
2. [快速启动](#2-快速启动)
3. [项目结构约定](#3-项目结构约定)
4. [开发工作流](#4-开发工作流)
5. [数据库与迁移](#5-数据库与迁移)
6. [配置说明](#6-配置说明)
7. [常用命令](#7-常用命令)
8. [调试与排错](#8-调试与排错)
9. [代码规范](#9-代码规范)
10. [提交规范](#10-提交规范)
11. [工程约定](#11-工程约定)

---

## 1. 开发环境要求

| 依赖 | 版本 | 说明 |
| --- | --- | --- |
| Python | 3.12+ | 项目使用 Python 3.12 特性 |
| Docker | 24.x+ | 用于运行 PostgreSQL、Redis、Nginx |
| Docker Compose | 2.x+ | 多服务编排 |
| Git | 任意 | 版本控制 |
| Make（可选） | 任意 | 简化常用命令 |

> **Windows 用户注意**：本项目的 Shell 命令基于 bash。Windows 下建议使用 Git Bash、WSL2 或 VS Code 远程开发。

---

## 2. 快速启动

### 2.1 首次启动（推荐：Docker Compose 全栈）

```bash
# 1. 进入项目目录
cd yanshu

# 2. 复制环境变量模板
cp .env.example .env

# 3. 编辑 .env 填写必填项
#    DB_PASSWORD、LLM_API_KEY、JWT_SECRET、SECRET_KEY

# 4. 启动所有服务
docker compose up -d

# 5. 首次执行数据库迁移
docker compose exec app alembic upgrade head

# 6. 访问 http://localhost
```

### 2.2 本地开发（仅依赖数据库服务）

如果你希望在宿主机直接运行 FastAPI 以方便调试：

```bash
# 1. 启动数据库和 Redis
docker compose up -d postgres redis

# 2. 创建 Python 虚拟环境
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate

# 3. 安装依赖
pip install -r requirements-dev.txt

# 4. 配置环境变量
#    将 .env 中的 DATABASE_URL、REDIS_URL 改为 localhost 地址
#    DATABASE_URL=postgresql+asyncpg://lab:<密码>@localhost:5432/lab_management
#    REDIS_URL=redis://localhost:6379/0

# 5. 执行迁移
alembic upgrade head

# 6. 启动开发服务器
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

---

## 3. 项目结构约定

```
yanshu/
├── alembic/                  # 数据库迁移脚本
│   ├── env.py
│   └── versions/
├── app/                      # 应用主代码
│   ├── main.py               # FastAPI 入口与生命周期
│   ├── config.py             # Pydantic Settings 配置
│   ├── database.py           # 异步数据库连接
│   ├── dependencies.py       # 依赖注入（认证/权限）
│   ├── models/               # SQLAlchemy ORM 模型
│   ├── routers/              # FastAPI 路由（按模块组织）
│   ├── schemas/              # Pydantic 请求/响应模型
│   ├── services/             # 业务逻辑层
│   ├── tasks/                # Celery 异步任务
│   ├── templates/            # Jinja2 模板
│   ├── static/               # 静态资源（CSS/JS/图片）
│   ├── agent_skills/         # 内置学术技能（第三方内容，见该目录 README）
│   └── workflows/            # 内置工作流定义（YAML）
├── docs/                     # 项目文档
│   ├── ARCHITECTURE.md
│   └── DEVELOPMENT.md
├── nginx/                    # Nginx 配置
├── scripts/                  # 工具脚本
├── tests/                    # 测试代码
├── uploads/                  # 上传文件存储（Docker volume 挂载）
├── .env.example              # 环境变量模板
├── alembic.ini               # Alembic 配置
├── docker-compose.yml
├── Dockerfile
├── pyproject.toml            # 项目元数据与工具配置
├── requirements.txt          # 生产依赖
└── requirements-dev.txt      # 开发依赖（含测试工具）
```

### 目录职责说明

- `app/routers/`：每个模块一个文件，只负责 HTTP 层，业务逻辑委托给 `services/`。
- `app/services/`：可独立调用的业务函数，避免在 router 中写复杂逻辑。
- `app/models/`：SQLAlchemy 模型，一个文件对应一个业务实体。
- `app/schemas/`：Pydantic 模型，按模块划分，避免所有 schema 堆在一个文件。
- `app/templates/`：按路由模块分子目录，模板名与路由动作对应。

---

## 4. 开发工作流

### 4.1 新增一个功能模块的标准步骤

以“新增 `/reports` 模块”为例：

1. **定义模型**：在 `app/models/report.py` 创建表结构，并在 `app/models/__init__.py` 导出。
2. **创建 schema**：在 `app/schemas/report.py` 定义请求/响应模型。
3. **实现服务**：在 `app/services/report_service.py` 编写业务逻辑。
4. **添加路由**：在 `app/routers/reports.py` 注册 FastAPI 路由。
5. **注册应用**：在 `app/main.py` 中 `app.include_router(reports.router, prefix="/reports")`。
6. **创建模板**：在 `app/templates/reports/` 下创建 HTML 模板。
7. **生成迁移**：`alembic revision --autogenerate -m "add reports table"`。
8. **执行迁移**：`alembic upgrade head`。
9. **编写测试**：在 `tests/` 下补充单元/集成测试。
10. **更新文档**：如修改 API 或配置，同步更新 `ARCHITECTURE.md` / `DEVELOPMENT.md`。

### 4.2 代码修改后如何验证

```bash
# 1. 格式化
ruff format app tests

# 2. 静态检查
ruff check app tests

# 3. 类型检查（如启用 mypy）
mypy app

# 4. 运行测试
pytest

# 5. 本地启动验证
uvicorn app.main:app --reload
```

---

## 5. 数据库与迁移

### 5.1 使用 Alembic 管理迁移

```bash
# 自动生成迁移脚本（模型变更后执行）
alembic revision --autogenerate -m "描述变更"

# 升级到最新版本
alembic upgrade head

# 回滚一次迁移
alembic downgrade -1

# 查看当前版本
alembic current
```

### 5.2 数据库连接说明

- 使用 `asyncpg` + SQLAlchemy 2.0 异步 ORM。
- 数据库连接池在 `app/database.py` 中统一创建，通过依赖注入 `get_db()` 提供给路由。
- **禁止**在 ORM 模型中写业务逻辑，模型只负责表结构定义。

### 5.3 pgvector 向量索引

向量索引由迁移创建（HNSW，余弦距离），无需手工建索引，也无需在查询前设置 probes：

```sql
-- 见 alembic/versions/f1a2b3c4d5e6_add_vector_indexes.py
CREATE INDEX IF NOT EXISTS ix_document_chunks_embedding_hnsw
    ON document_chunks USING hnsw (embedding vector_cosine_ops);
```

---

## 6. 配置说明

配置统一通过 `pydantic-settings` 在 `app/config.py` 管理，支持环境变量覆盖。

### 6.1 环境变量分类

| 类别 | 关键变量 | 说明 |
| --- | --- | --- |
| 应用 | `APP_NAME`、`SECRET_KEY`、`DEBUG` | 基础配置 |
| 数据库 | `DATABASE_URL` | 异步 PostgreSQL 连接串 |
| 缓存/队列 | `REDIS_URL` | Redis 连接串，供 Celery 与缓存使用 |
| LLM | `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`、`EMBEDDING_MODEL` | 大模型与向量模型 |
| 安全 | `JWT_SECRET`、`JWT_ALGORITHM`、`JWT_EXPIRE_MINUTES` | JWT 认证 |
| 上传 | `UPLOAD_DIR`、`MAX_UPLOAD_SIZE_MB` | 文件存储 |

### 6.1.1 模型档案（多供应商一键切换）

`.env` 里每组 `LLM_PROFILE_<名字>_(LABEL|BASE_URL|API_KEY|MODEL)` 预置一套模型；
未配置时，上面的 `LLM_*` 三件套就是"默认档案"。管理员在 `/settings` 页一键切换
（写 `app_settings` 表的生效指针，写回配置单例，免重启；Web 进程按
`LLM_PROFILE_SYNC_INTERVAL_S` 轮询同步，Celery 任务入口显式同步）。
key 只存在 `.env` 与内存：界面、数据库、接口响应里只有"已配置"标记，不含任何 key 片段。

### 6.2 本地开发与生产差异

| 场景 | DATABASE_URL | REDIS_URL | DEBUG |
| --- | --- | --- | --- |
| Docker Compose | `postgresql+asyncpg://lab:xxx@postgres:5432/lab_management` | `redis://redis:6379/0` | `false` |
| 本地开发 | `postgresql+asyncpg://lab:xxx@localhost:5432/lab_management` | `redis://localhost:6379/0` | `true` |

---

## 7. 常用命令

### 7.1 Docker Compose

```bash
# 启动所有服务（后台）
docker compose up -d

# 查看日志
docker compose logs -f app
docker compose logs -f celery-worker

# 重启服务
# 改了 app/ 下的 Python 代码后必须执行这一步：容器以 uvicorn 启动且未开启热重载
# （热重载会掐断正在运行的智能体任务）；模板与静态资源每次请求读盘，不需要重启。
docker compose restart app

# 停止并删除容器
docker compose down

# 重新构建镜像
docker compose build
```

### 7.2 Celery 任务

```bash
# 启动 Worker（宿主机开发）
celery -A app.tasks.celery_app worker --loglevel=info --concurrency=2

#  Flower 监控（可选）
celery -A app.tasks.celery_app flower
```

### 7.3 数据库备份与恢复

每日备份由 compose 的 `backup` 服务自动跑（启动即备份一次，之后每 24h 一次，
产物在 `./backups/`，保留 14 天）。手动入口：

```bash
# 立刻备份一次
make backup                  # Windows 本机没有 make：bash scripts/backup.sh

# 恢复演练：最新备份 → 临时库 lab_restore_check → 行数对账 → 删除临时库
make restore                 # 或 bash scripts/restore.sh
make restore FILE=backups/lab_backup_20261117T045437Z.dump

# 看备份服务日志
docker compose logs -f backup
```

完整 runbook（含真还原到生产库的步骤、崩溃自愈演练）见
[OPS-运维手册.md](OPS-运维手册.md)。

### 7.4 测试与门禁

```bash
# 一键全量门禁（ruff + 前端 JS 语法 + 全量 pytest）
make check                   # 或 bash scripts/check.sh

# 只跑测试（默认走 Docker；ARGS 透传给 pytest）
make test ARGS="-q tests/test_documents.py"

# 本地虚拟环境
make test-local ARGS="-q"

# 覆盖率报告（pytest-cov 未纳入默认依赖，需先 pip install pytest-cov）
pytest --cov=app --cov-report=html
```

提交前钩子（`make hooks` 安装，等价 `pre-commit install`）：只跑 `ruff check`
和 `git diff --cached --check`，几秒内完成；要跳过用 `git commit --no-verify`。
全量 pytest 不放进钩子（要跑 1.5 分钟），提交前手动 `make check`。

### 7.4.1 浏览器级冒烟测试（gui-test/smoke.py）

单测覆盖不到"用户看得见的行为"（轨迹答完是否还在、是否真流式、侧栏收起、
菜单键盘导航……），这些此前靠人眼回归。冒烟套件把这些固化成一条命令：

```bash
docker compose exec -T app python /app/gui-test/smoke.py
```

- **何时跑**：改了前端（chat.js/模板/CSS）或聊天/Agent 主链路后，提交前跑一次；
  也可以随时手动跑当"全站体检"。
- **覆盖**（8 个场景，约 20 秒）：页面加载无 JS 错误、全站侧栏 260↔64 图标栏、
  对话历史独立收起/展开、斜杠菜单键盘导航与滚动跟随、快速问答轨迹在回答下方、
  Agent 真流式（token 帧计数）+ 轨迹答完仍在、搜索页默认口径、外部结构化源探活。
- **成本**：两个场景走真实 LLM（一次快速问答 + 一次 Agent 一句话），其余零成本。
- **失败处理**：退出码非 0，输出 `[FAIL]` 行指明场景；截图在容器 `/tmp/gui-shots/smoke-*.png`
  （`docker compose cp app:/tmp/gui-shots/...` 拷出）。单场景失败不中断整轮。
- **注意**：`gui-test/` 目录以只读挂载进容器（compose 已配置）；新增场景直接在
  `smoke.py` 的 `SCENARIOS` 里加函数。X-MOL 不在冒烟里（避免消耗用户账号），其
  可用性看 s8 的来源状态与日常使用。


### 7.5 系统评测（eval）

评测集与评测界面（`/eval`）用于量化 RAG 问答质量，特别是 Wiki 知识库的贡献对比：

- 评测集：`eval/datasets/*.jsonl`（种子集）+ `eval/datasets/local/`（本地黄金集，gitignore）。
- 指标：Recall@k / MRR@k / NDCG@k、综合上下文覆盖率、Wiki 使用率、LLM-as-judge
  忠实度/相关性（可选）。
- 运行：登录后访问 `/eval` 触发，任务在 Celery worker 中执行，结果写入 `eval_runs` 表。
- 文档与格式：见 `eval/README.md`。

注意：评测需要数据库有文献分块 / Wiki 页数据；问答评测需要配置 `LLM_API_KEY`。

---

## 8. 调试与排错

### 8.1 服务启动失败

| 现象 | 可能原因 | 排查方法 |
| --- | --- | --- |
| `postgres` 健康检查失败 | 数据库未就绪 | `docker compose logs postgres` |
| `app` 无法连接数据库 | `DATABASE_URL` 错误 | 检查 `.env` 中的主机名与密码 |
| Celery 任务未执行 | Redis 连接失败 / Worker 未启动 | 查看 `celery-worker` 日志 |
| 上传文件 413 | 超过 `MAX_UPLOAD_SIZE_MB` | 检查 Nginx 与 FastAPI 双向限制 |

### 8.2 文档处理任务卡住

1. 检查 Celery Worker 是否运行：
   ```bash
   docker compose ps
   ```
2. 查看任务日志：
   ```bash
   docker compose logs -f celery-worker
   ```
3. 确认 LLM Embedding API 可达：
   ```bash
   curl $LLM_BASE_URL/embeddings -H "Authorization: Bearer $LLM_API_KEY"
   ```

### 8.3 开启 DEBUG 日志

临时提升日志级别排查问题：

```bash
# 在 .env 中设置
DEBUG=true
LOG_LEVEL=DEBUG
```

---

## 9. 代码规范

### 9.1 Python

- 使用 **Ruff** 做静态检查（`ruff check`）；格式化用 `ruff format`，提交门禁只强制检查。
- 异步函数统一使用 `async/await`。
- 数据库操作使用 SQLAlchemy 2.0 风格（`select()`、`session.execute()`）。
- HTTP 异常统一抛 `fastapi.HTTPException`，业务异常在 `services/` 中自定义。
- 函数/变量使用 `snake_case`，类使用 `PascalCase`，常量使用 `UPPER_SNAKE_CASE`。

### 9.2 路由编写规范

```python
from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.schemas.document import DocumentUploadResponse
from app.services import document_service

router = APIRouter(prefix="/documents", tags=["documents"])


@router.post("/upload", response_model=DocumentUploadResponse)
async def upload_document(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """处理文献上传，保存文件并触发异步解析任务。"""
    ...
```

### 9.3 模板与前端

- 模板继承 `base.html`，模块页面放对应子目录。
- HTMX 属性尽量放在外层容器，局部刷新通过 `hx-target` 控制。
- JS 交互优先使用 Alpine.js，避免引入大型前端框架。
- 静态资源使用 `url_for('static', path='...')` 引用。

---

## 10. 提交规范

提交信息格式：

```
<type>(<scope>): <subject>

<body>

<footer>
```

常用 `type`：

| 类型 | 说明 |
| --- | --- |
| `feat` | 新功能 |
| `fix` | Bug 修复 |
| `docs` | 文档更新 |
| `style` | 代码格式调整（不影响功能） |
| `refactor` | 重构 |
| `test` | 测试相关 |
| `chore` | 构建/工具链调整 |

示例：

```
feat(documents): 支持 DOCX 文件上传与解析

- 新增 python-docx 依赖
- document_service 增加 docx 解析分支
- 更新文件类型校验逻辑

Closes #12
```

---

## 11. 工程约定

### 11.1 分层

- Router 只做请求 / 响应、鉴权、参数校验和调用 service；业务规则、外部调用、检索排序、文件处理一律放 `app/services/`。
- 新模块按 models → schemas → services → routers → templates → Alembic migration → tests 的顺序落地；只有确实需要持久化的数据才新增模型和迁移。
- 单个 service / router 超过约 400 行且承担多个职责时按职责拆分（如来源客户端、标准化排序、检索上下文、流式编排各自独立）。

### 11.2 数据库与迁移

- SQLAlchemy 2.0 风格：`select()`、`AsyncSession`，新模型用 `Mapped` / `mapped_column`。
- 字段、索引、约束或向量维度变化必须附带 Alembic 迁移；迁移必须能从空库升级到 head，revision 链不分叉。
- 删除记录前先处理其文件、向量、关联记录和权限边界；操作可重试，不留悬挂资源。

### 11.3 外部调用、Celery 与流式接口

- 外部调用封装在 service 并使用共享 HTTP client：设置超时与有限重试，429 / 5xx 降级；日志不泄露供应商响应与密钥。
- Celery 任务必须幂等：重复投递、重试、worker 重启不应重复写入；任务的异步数据库工作与 Web 请求隔离事件循环和连接；长任务不放进 HTTP 请求。
- SSE 用 `StreamingResponse`（`text/event-stream`），`data: [DONE]` 正常结束、`data: [ERROR]` 表示可展示错误；处理用户停止、客户端断线和上游异常，不把模型 reasoning 字段或内部错误推给前端。
- 缓存与限流优先用 Redis；内存实现只作为单实例降级。

### 11.4 上传与内容安全

- 上传同时校验扩展名、MIME / 文件头、可解析性、大小限制和授权；大文件流式写入；存储名用 UUID。
- 删除操作校验资源所有权、角色与实际路径。
- 认证 Cookie 保持 `HttpOnly` 与明确的 `SameSite`，HTTPS 部署启用 `Secure`；写操作有 Origin 同源校验。
- 生产启动拒绝默认密钥（`change-me`）；配置值和令牌不进日志与模板。

### 11.5 前端

- 页面继承 `base.html`，页面专用样式与脚本放 `extra_head` / `extra_js`。
- HTMX 请求声明 `hx-target` 和 `hx-swap`；静态路径用 `url_for('static', path='...')`，改动 JS / CSS 后升级模板里的 `?v=` 版本号。
- Markdown 用 `marked.js + DOMPurify` 渲染，不把未净化的 HTML 直接插入 DOM。
- 新的异步界面要有 loading、空态、失败态和重复点击保护。

### 11.6 测试与交付

- 优先跑受影响模块的测试；涉及共享核心（聊天编排、检索、鉴权、模型）或交付前再跑全量。
- 外部 API、LLM、浏览器请求一律 mock；SSE、Celery、上传、迁移和删除路径必须有回归测试。
- 功能完成后在 `PROJECT_LOG.md` 记录用户可见变化与验证结果；可复用的技术决策写 `LEARNING.md`。
- 交付前跑 `git diff --check`，只保留与任务相关的改动。

## 附录：推荐阅读

- [ARCHITECTURE.md](./ARCHITECTURE.md) — 系统架构与数据库设计
- [FastAPI 官方文档](https://fastapi.tiangolo.com/)
- [SQLAlchemy 2.0 文档](https://docs.sqlalchemy.org/en/20/)
- [HTMX 文档](https://htmx.org/docs/)
- [Bootstrap 5 文档](https://getbootstrap.com/docs/5.3/getting-started/introduction/)

---

## 服务器自动部署（2026-11-12 修复）

- 服务器 cron 每 5 分钟执行 `/opt/lab-management/deploy/auto_deploy.sh`：
  - 拉取 GitHub main，保留本地 Caddyfile 改动后 `reset`；
  - 用一次性容器跑 `alembic upgrade head`，再 `--force-recreate` app/celery 三服务；
  - 仅依赖/镜像定义变化时才 rebuild（app 约 20 分钟，sandbox 约 3 分钟）；
  - 不触碰 caddy/postgres/redis/searxng；幂等，日志 `/var/log/lab_autodeploy.log`。
- 服务器专属覆盖（禁用 nginx/ollama、启用 caddy）在 `docker-compose.override.yml`（未入仓库，随服务器保留）。
