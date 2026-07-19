# 实验室管理系统 — AI 协作与交付规范

> 本文件是参与本仓库的 AI 编码代理的执行契约。它描述如何安全地修改、验证和交付当前项目；不是变更日志。

---

## 1. 项目事实与边界

- **目标**：高校实验室知识管理系统，覆盖文献上传与解析、RAG 问答、学术搜索、推荐、Wiki、笔记、收藏和教师资料管理。
- **后端**：Python 3.12+、FastAPI（异步）、SQLAlchemy 2.0 + asyncpg、Alembic。
- **前端**：Jinja2、HTMX、Alpine.js、Bootstrap 5；聊天和洞察使用 SSE。
- **基础设施**：PostgreSQL 16 + pgvector、Redis、Celery、Docker Compose、Nginx、SearXNG。
- **运行边界**：默认以 Docker Compose 运行完整服务栈。需要本机调试时，只能启动数据库/Redis 等依赖，且不得同时运行 Docker 中的 `app` 与本机 uvicorn，避免端口和环境混用。
- **禁止触碰**：`.reasonix/`；不得提交 `.env`、真实密钥、Cookie、数据库备份、上传文件或临时安装目录。

当前功能和近期决策以 `PROJECT_LOG.md` 为准；架构以 `docs/ARCHITECTURE.md` 为准；可复用的技术决策与排障结论记录在 `docs/LEARNING.md`。

---

## 2. 开始工作前

1. 先阅读本文件及与任务直接相关的代码、测试、迁移和文档；不要只按文件名推断行为。
2. 先执行 `git status --short`。工作区已有改动默认属于用户：不得覆盖、格式化或回退无关文件。
3. 确认改动类型：业务功能、数据库、外部 API、Celery、SSE、上传、模板/静态资源或部署。一个任务可覆盖多类，每类都要满足对应验收项。
4. 变更范围扩大、需求不明确或会改变数据/权限语义时，先说明影响并请求方向；不要以“顺手重构”为由扩大改动。

---

## 3. 代码组织与实现规则

### 后端分层

- Router 只负责请求/响应、鉴权、参数校验和调用 service；业务规则、外部调用、检索/排序、文件处理均放在 `app/services/`。
- 新模块通常按此顺序组织：`models` → `schemas` → `services` → `routers` → `templates` → Alembic migration → `tests`。只有确实需要持久化的数据才新增模型和迁移。
- 业务函数使用 `snake_case`，类使用 `PascalCase`；保持类型标注和简短 docstring。
- FastAPI 路径使用 `async def`；Celery task 可以是同步入口，但其异步数据库工作必须隔离事件循环和连接，不能复用 Web 请求的 session/engine。
- 超过约 400 行且承担多个职责的 service/router，应优先按职责拆分，而不是继续堆叠：例如来源客户端、标准化/排序、检索上下文、流式编排应分别独立。

### 数据库与迁移

- 使用 SQLAlchemy 2.0 风格：`select()`、`AsyncSession`、`Mapped` 与 `mapped_column`（新模型）。
- 模型字段、索引、约束或 pgvector 维度变化必须附带 Alembic migration；不要依赖 `create_all()` 修复生产结构。
- 迁移必须可从空库升级到 head；检查 revision 链没有分叉。pgvector 维度变更要同时检查所有使用该 embedding 的表与索引。
- 删除记录前先处理其文件、向量、关联记录和权限边界；操作应可重试，不能留下悬挂资源。

### 外部 API、搜索与推荐

- 外部调用统一封装在 service，并使用共享 HTTP client；设置连接/读取超时、有限重试和 429/5xx 降级。
- 对 `httpx.ConnectError`、`httpx.TimeoutException`、HTTP 错误与响应格式错误进行日志记录和用户友好处理，不泄露供应商响应、密钥或堆栈。
- 多来源搜索必须保留来源状态、标准化、去重与排序依据；缓存 key 必须包含会影响结果的查询、方向、过滤条件和用户边界。
- 新增或调整推荐/检索规则时，补充确定性单测，覆盖“严格匹配、无结果、限流、来源失败和跨方向隔离”。

### Celery 与长任务

- 任务必须幂等：重复投递、重试和 worker 重启不应重复写入 chunks/Wiki 或破坏文档状态。
- 明确状态机、进度、最终失败状态和面向用户的错误文案；任务异常应记录带 `document_id`/任务标识的日志。
- 需要周期执行的任务，除 `beat_schedule` 外还必须确认部署中存在并启用 `celery-beat`（或等价调度器）。
- 不在 HTTP 请求内执行解析、embedding、批量 Wiki 生成等长任务。

### SSE、会话与缓存

- SSE 使用 `StreamingResponse`，媒体类型 `text/event-stream`；前端以 `data: [DONE]` 表示正常结束、`data: [ERROR]` 表示可展示错误。
- 流式请求必须处理：用户主动停止、客户端断线、上游异常和持久化边界。不要把模型的 reasoning 字段或内部错误推送给前端。
- 修改 SSE 协议、缓存 key、限流或会话压缩时，补充回归测试，特别是多用户/多方向隔离与停止后消息落库行为。
- 缓存和限流优先使用 Redis；内存 fallback 只能作为单实例降级，不可被当作多副本一致性机制。

### 文件上传与内容安全

- 上传同时校验扩展名、MIME/文件头、可解析性、大小限制和授权；大文件使用分块/流式写入，避免一次性读入内存。
- Nginx、FastAPI 和业务配额的大小限制必须一致，并在 UI 中提示。
- 使用 UUID 存储名，不信任原始文件名和路径；所有删除操作验证资源所有权、角色与实际路径。
- 认证 Cookie 保持 `HttpOnly`、明确 `SameSite`；HTTPS 部署应启用 `Secure`。任何由 Cookie 鉴权的敏感写操作应评估 CSRF 防护。
- 生产启动时禁止使用 `change-me` 等默认 JWT/应用密钥；不得在日志、异常或模板中输出配置值和令牌。

---

## 4. 前端规则

- 页面继承 `base.html`；页面专用样式/脚本放入 `extra_head` / `extra_js`，避免把页面逻辑继续塞入基础模板。
- HTMX 请求必须声明 `hx-target` 和 `hx-swap`；完成后需刷新的区域使用明确的 `hx-trigger`。
- 静态路径使用 `url_for('static', path='...')`。改动 `app/static/js/*.js` 或 CSS 后，同步升级引用模板的 `?v=` 版本号。
- Markdown 统一用 `marked.js + DOMPurify` 渲染；代码使用 `highlight.js`。禁止把未净化的用户/模型 HTML 直接插入 DOM。
- 新的异步界面需要包含 loading、空态、失败态和重复点击保护；不要只实现成功路径。

---

## 5. 测试与验证

### 最低验证

在与项目依赖一致的环境中运行：

```powershell
# Docker 是完整服务栈的首选验证环境
docker compose up -d
docker compose exec app python -m ruff check app tests
docker compose exec app python -m pytest -q

# 本地虚拟环境（仅在不运行 Docker app 时）
.\.venv\Scripts\python.exe -m ruff check app tests
.\.venv\Scripts\python.exe -m pytest tests/test_<module>.py -q
```

- 优先运行受影响模块的测试；涉及共享检索、聊天、模型或配置时再运行完整测试集。
- 外部 API、LLM 和浏览器请求一律 mock，不依赖真实网络或真实密钥。
- 数据库单测优先使用 `AsyncMock`；涉及 ORM 查询、迁移、权限或索引时，补充真实 PostgreSQL 的集成测试。
- 新增功能至少覆盖成功路径、权限/隔离、错误/超时和边界输入。SSE、Celery、上传、迁移和删除路径必须有回归测试。
- 若本机依赖、Docker 守护进程或环境权限使验证无法执行，明确报告命令、阻塞原因和未验证范围；不能将“未运行”表述为通过。

### 部署与可运维性

- 应用健康检查至少区分 live 与 ready；ready 应覆盖数据库和 Redis 可用性。
- 新服务或周期任务需同步更新 `docker-compose.yml`、`.env.example`、`README.md` 和 `docs/ARCHITECTURE.md`。
- 不把 PostgreSQL/Redis 管理端口暴露视为生产默认配置；生产配置应通过环境覆盖、网络隔离和备份恢复演练处理。
- 日志要包含足以关联请求、用户（非敏感 ID）、任务和外部来源的上下文；避免 `print`。

---

## 6. 文档与交付

- 功能完成后，在 `PROJECT_LOG.md` 记录用户可见变化、关键修复和验证结果；不要把过程性碎片写入本文件。
- 只有新增可复用的技术概念、设计取舍或排障方案时更新 `docs/LEARNING.md`。
- 模型、路由、基础设施、数据流、权限或部署策略变化时更新 `docs/ARCHITECTURE.md`；开发/验证流程变化时更新 `docs/DEVELOPMENT.md`；首次运行方式、服务或环境变量变化时更新 `README.md` 与 `.env.example`。
- 交付前检查 `git diff --check`，只保留与任务相关的改动，不修改或删除用户已有的无关改动。
- 最终说明应包含：改了什么、验证命令及结果、未验证项/风险、迁移或部署后续操作。不要声称未执行的检查已经通过。
