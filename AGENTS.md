# Agent 协作指南

> 本文件用于指导 AI 编码代理参与本项目开发。人类贡献者可忽略。

---

## 项目概述

本项目是一个**高校实验室综合管理系统**，基于 FastAPI + Jinja2/HTMX + PostgreSQL/pgvector + Redis/Celery 构建。

---

## 技术约束

- **Python 版本**：3.12+
- **Web 框架**：FastAPI，使用异步风格（`async/await`）
- **数据库**：SQLAlchemy 2.0 + asyncpg，迁移使用 Alembic
- **模板引擎**：Jinja2，前端交互使用 HTMX + Alpine.js
- **CSS 框架**：Bootstrap 5（CDN 引入）
- **异步任务**：Celery + Redis
- **部署**：Docker Compose

---

## 编码规范

### Python

1. 使用 `ruff` 进行格式化和静态检查。
2. 异步函数必须显式使用 `async/await`。
3. 数据库操作统一使用 SQLAlchemy 2.0 风格（`select()`、`session.execute()`）。
4. 业务逻辑写在 `app/services/`，不要直接写在 router 中。
5. HTTP 异常使用 `fastapi.HTTPException`。
6. 函数/变量使用 `snake_case`，类使用 `PascalCase`。

### 新增模块流程

新增一个功能模块时，按以下顺序创建文件：

1. `app/models/<module>.py` - 定义表结构
2. `app/schemas/<module>.py` - 定义请求/响应模型
3. `app/services/<module>_service.py` - 实现业务逻辑
4. `app/routers/<module>.py` - 注册路由
5. `app/templates/<module>/*.html` - 创建模板
6. `alembic revision --autogenerate -m "add xxx"` - 生成迁移
7. `tests/test_<module>.py` - 编写测试

### 文件操作

- 静态文件路径：使用 `url_for('static', path='...')`
- 上传文件目录：`UPLOAD_DIR`（默认 `./uploads`）
- 环境变量通过 `app.config.get_settings()` 读取

### 前端

1. 页面模板继承 `base.html`，额外样式/脚本放在对应模板的 `extra_head` / `extra_js` 块中。
2. HTMX 请求必须指定 `hx-target` 和 `hx-swap`，交互完成后需要更新的地方用 `hx-trigger` 触发。
3. 修改 `app/static/js/*.js` 后，同步升级引用它的模板中的 `?v=` 版本号，避免浏览器缓存旧代码。
4. AI 聊天等 SSE 流式页面使用 `EventSource`，流结束标志为 `data: [DONE]`，错误用 `data: [ERROR]`。
5. Markdown 渲染统一使用 `marked.js + DOMPurify`，代码高亮使用 `highlight.js`。

### 测试

1. 新增功能必须编写对应测试，放在 `tests/test_<模块>.py`。
2. 外部 API 调用使用 `unittest.mock.patch`  mock，不要依赖真实网络。
3. 数据库相关测试优先使用 `AsyncMock`，避免污染真实数据库。
4. 运行测试：`pytest`；针对模块：`pytest tests/test_<模块>.py -v`。

---

## 常用命令

```bash
# 启动所有服务
docker compose up -d

# 执行数据库迁移
docker compose exec app alembic upgrade head

# 查看日志
docker compose logs -f app

# 运行测试
pytest

# 格式化与检查
ruff format app tests
ruff check app tests
```

---

## 部署与运行规范

- 生产/开发环境统一使用 **Docker Compose** 运行完整服务栈。
- 不要同时运行 Windows 原生 uvicorn 和 Docker 容器，避免 8000 端口冲突。
- 修改 Python 代码后，`lab-app` 容器内的 `--reload` 会自动热重载。
- 修改静态文件（如 `chat.js`）后，必须在引用它的模板中升级 `?v=` 版本号，避免浏览器缓存旧版本。

---

## 注意事项

- 不要修改 `.reasonix/` 目录下的文件。
- 不要提交 `.env` 文件。
- 所有数据库模型变更必须伴随 Alembic 迁移。
- 外部 API 调用（LLM、arXiv、Semantic Scholar、OpenAlex）必须处理异常和重试。
- 修改 ARCHITECTURE.md / DEVELOPMENT.md / IMPLEMENTATION.md 中提及的内容时，同步更新对应文档。
- 历史变更和临时状态记录到 `PROJECT_LOG.md`，不要写入本文件。
- 涉及新技术概念、设计决策、问题排查方案时，同步更新 `docs/LEARNING.md`。不要只修代码不记知识点。

---

## 服务层与 API 规范

1. **业务逻辑必须下沉到 `app/services/`，router 只负责参数校验、调用 service、返回响应。**
2. 外部 API 调用统一封装在 service 中，必须处理：
   - 网络异常（`httpx.ConnectError`、`httpx.TimeoutException`）
   - HTTP 错误码（如 429、500）
   - 响应格式异常（`KeyError`、`JSONDecodeError`）
3. 返回给前端的错误信息应友好，不要泄露堆栈或敏感配置。
4. 流式接口使用 `StreamingResponse`，媒体类型 `text/event-stream`。

---

## 数据库与迁移规范

1. 使用 SQLAlchemy 2.0 异步会话：`AsyncSession`。
2. 模型定义在 `app/models/`，使用 `Mapped` 和 `mapped_column`。
3. 新增/修改模型后必须生成迁移：
   ```bash
   docker compose exec app alembic revision --autogenerate -m "描述"
   docker compose exec app alembic upgrade head
   ```
4. 向量字段使用 `pgvector` 的 `Vector` 类型，维度与 embedding 模型一致。

---

## 错误处理与日志规范

1. 异常使用 `try/except` 捕获后记录日志，不要静默吞掉。
2. 日志使用标准 `logging`，不要滥用 `print`。
3. 全局异常处理器在 `app/main.py` 中，返回统一 JSON 错误格式。
4. 第三方 API 返回 429 时，应实现重试或降级策略。

---

## 学习与参考资料

- 项目变更记录：`PROJECT_LOG.md`
- 技术概念、设计思路、问题排查与解决方案：`docs/LEARNING.md`
- 系统架构说明：`docs/ARCHITECTURE.md`
- 开发规范：`docs/DEVELOPMENT.md`
- 实现计划：`docs/IMPLEMENTATION.md`
