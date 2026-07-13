# 实验室管理系统 — 项目开发实现文档

> **版本：** v0.1
> **最后更新：** 2026-07-01
> **配套文档：** [ARCHITECTURE.md](./ARCHITECTURE.md)、[DEVELOPMENT.md](./DEVELOPMENT.md)

---

## 目录

1. [实现目标与范围](#1-实现目标与范围)
2. [实现阶段总览](#2-实现阶段总览)
3. [第一阶段：项目骨架与基础设施](#3-第一阶段项目骨架与基础设施)
4. [第二阶段：用户认证与权限](#4-第二阶段用户认证与权限)
5. [第三阶段：文献管理与 RAG 问答](#5-第三阶段文献管理与-rag-问答)
6. [第四阶段：联网搜索与收藏](#6-第四阶段联网搜索与收藏)
7. [第五阶段：笔记与教师资料](#7-第五阶段笔记与教师资料)
8. [第六阶段：推荐、优化与部署](#8-第六阶段推荐优化与部署)
9. [测试策略](#9-测试策略)
10. [风险与应对](#10-风险与应对)

---

## 1. 实现目标与范围

### 1.1 总体目标

基于 [ARCHITECTURE.md](./ARCHITECTURE.md) 的规划，完成一个**可本地 Docker 部署、功能闭环、代码可维护**的实验室管理系统 MVP，并预留扩展空间。

### 1.2 v1.0 实现范围

| 模块           | 必须实现 | 备注                             |
| -------------- | -------- | -------------------------------- |
| 用户认证       | ✅       | 注册、登录、JWT Cookie、角色区分 |
| 首页仪表盘     | ✅       | 学生/教师双视图                  |
| 文献上传与管理 | ✅       | PDF/DOCX/TXT 解析、分块、向量化  |
| RAG 问答       | ✅       | SSE 流式回答、引用来源           |
| 联网学术搜索   | ✅       | arXiv + Semantic Scholar         |
| 文献收藏       | ✅       | 一键收藏、取消收藏               |
| 个人笔记       | ✅       | Markdown 编辑、标签筛选          |
| 教师资料管理   | ✅       | 上传、分享、学生下载             |
| 推荐系统       | ⏸️     | v1.1 迭代实现                    |
| admin 后台     | ⏸️     | 预留角色，v1.1 实现              |

### 1.3 交付标准

- 所有核心功能通过浏览器可完整操作。
- 提供 `docker compose up -d` 一键启动。
- 关键业务路径覆盖单元/集成测试。
- 代码通过 `ruff check` 与基础类型检查。
- 文档齐全：`README.md` + `ARCHITECTURE.md` + `DEVELOPMENT.md` + `IMPLEMENTATION.md`。

---

## 2. 实现阶段总览

| 阶段 | 主题                | 预计工时 | 关键产出                                             |
| ---- | ------------------- | -------- | ---------------------------------------------------- |
| 一   | 项目骨架与基础设施  | 4-6 h    | 目录结构、Docker 环境、数据库连接、配置管理          |
| 二   | 用户认证与权限      | 6-8 h    | 用户模型、登录注册、JWT、角色校验、页面模板          |
| 三   | 文献管理与 RAG 问答 | 12-16 h  | 上传解析、Celery 任务、embedding、pgvector、SSE 问答 |
| 四   | 联网搜索与收藏      | 6-8 h    | arXiv/Semantic Scholar API、收藏管理、推荐雏形       |
| 五   | 笔记与教师资料      | 6-8 h    | Markdown 笔记、教师资料上传/分享/下载                |
| 六   | 推荐、优化与部署    | 6-8 h    | 推荐服务、日志、错误处理、性能优化、最终部署         |

**总计：约 40-54 小时**（视实际踩坑情况浮动）。

---

## 3. 第一阶段：项目骨架与基础设施

### 3.1 目标

搭建可运行的最小项目骨架，完成基础设施配置，使 `docker compose up -d` 能成功启动所有服务。

### 3.2 任务清单

| #      | 任务                         | 说明                                      | 关键文件                                       |
| ------ | ---------------------------- | ----------------------------------------- | ---------------------------------------------- |
| 3.2.1  | 创建项目目录结构             | 按 ARCHITECTURE 规划创建目录              | `app/`、`tests/`、`nginx/`、`scripts/` |
| 3.2.2  | 编写`requirements.txt`     | 生产依赖                                  | `requirements.txt`                           |
| 3.2.3  | 编写`requirements-dev.txt` | 开发依赖（含 ruff、pytest、httpx）        | `requirements-dev.txt`                       |
| 3.2.4  | 编写`Dockerfile`           | Python 3.12 镜像、多阶段构建              | `Dockerfile`                                 |
| 3.2.5  | 编写`docker-compose.yml`   | 5 个服务：nginx/app/celery/postgres/redis | `docker-compose.yml`                         |
| 3.2.6  | 编写`.env.example`         | 环境变量模板                              | `.env.example`                               |
| 3.2.7  | 配置 Pydantic Settings       | 统一读取环境变量，区分本地/容器           | `app/config.py`                              |
| 3.2.8  | 配置异步数据库引擎           | SQLAlchemy 2.0 + asyncpg                  | `app/database.py`                            |
| 3.2.9  | 配置 Alembic                 | 初始化迁移环境                            | `alembic.ini`、`alembic/env.py`            |
| 3.2.10 | 配置 Celery                  | Redis 作为 broker/backend                 | `app/tasks/celery_app.py`                    |
| 3.2.11 | 编写`app/main.py`          | FastAPI 入口、生命周期、全局异常处理      | `app/main.py`                                |
| 3.2.12 | 配置日志                     | 统一日志格式                              | `app/main.py`、`app/tasks/celery_app.py`   |
| 3.2.13 | 创建基础模板                 | `base.html`、404/500 错误页             | `app/templates/base.html`                    |
| 3.2.14 | 配置 Nginx                   | 反向代理、静态文件、SSE 支持              | `nginx/nginx.conf`                           |

### 3.3 验收标准

- [ ] `docker compose build` 成功。
- [ ] `docker compose up -d` 后所有服务健康。
- [ ] 访问 `http://localhost` 显示基础页面（无报错）。
- [ ] `alembic upgrade head` 可成功执行（无实际业务表也可）。

---

## 4. 第二阶段：用户认证与权限

### 4.1 目标

实现用户注册、登录、登出、JWT Cookie 认证，以及 student/teacher 角色区分与权限控制。

### 4.2 任务清单

| #      | 任务                  | 说明                                                  | 关键文件                           |
| ------ | --------------------- | ----------------------------------------------------- | ---------------------------------- |
| 4.2.1  | 创建`users` 模型    | 含 email/username/hashed_password/role                | `app/models/user.py`             |
| 4.2.2  | 创建用户 schema       | 注册/登录/用户信息响应                                | `app/schemas/auth.py`            |
| 4.2.3  | 实现 auth_service     | bcrypt 密码哈希、JWT 生成/校验                        | `app/services/auth_service.py`   |
| 4.2.4  | 实现依赖注入          | `get_current_user`、`require_role`                | `app/dependencies.py`            |
| 4.2.5  | 实现认证路由          | `/auth/login`、`/auth/register`、`/auth/logout` | `app/routers/auth.py`            |
| 4.2.6  | 创建登录/注册模板     | HTMX + Bootstrap 表单                                 | `app/templates/auth/*.html`      |
| 4.2.7  | 创建仪表盘路由        | 根据角色重定向到不同视图                              | `app/routers/dashboard.py`       |
| 4.2.8  | 创建学生/教师首页模板 | 占位页面，后续填充数据                                | `app/templates/dashboard/*.html` |
| 4.2.9  | 生成用户表迁移        | `alembic revision --autogenerate`                   | `alembic/versions/`              |
| 4.2.10 | 编写认证测试          | 注册、登录、JWT 校验                                  | `tests/test_auth.py`             |

### 4.3 验收标准

- [ ] 用户可注册、登录、登出。
- [ ] JWT 存储于 HttpOnly Cookie，过期后跳转登录页。
- [ ] 未登录访问受保护路由自动重定向。
- [ ] teacher 路由 student 无法访问，返回 403。

---

## 5. 第三阶段：文献管理与 RAG 问答

### 5.1 目标

实现文献上传、异步解析、向量化存储，以及基于上传文献的 RAG 流式问答。这是系统最核心、最复杂的模块。

### 5.2 任务清单

#### 5.2.1 文献管理

| #       | 任务                                       | 说明                                | 关键文件                              |
| ------- | ------------------------------------------ | ----------------------------------- | ------------------------------------- |
| 5.2.1.1 | 创建`documents`/`document_chunks` 模型 | 含向量字段、状态字段                | `app/models/document.py`            |
| 5.2.1.2 | 创建文献 schema                            | 上传响应、详情响应                  | `app/schemas/document.py`           |
| 5.2.1.3 | 实现文档服务                               | PDF/DOCX/TXT 解析、分块、元数据提取 | `app/services/document_service.py`  |
| 5.2.1.4 | 实现 embedding 服务                        | 调用 OpenAI/兼容 API                | `app/services/embedding_service.py` |
| 5.2.1.5 | 实现文档处理 Celery 任务                   | 异步解析、分块、入库                | `app/tasks/document_tasks.py`       |
| 5.2.1.6 | 实现文献路由                               | 列表、上传、详情、删除、状态轮询    | `app/routers/documents.py`          |
| 5.2.1.7 | 创建文献模板                               | 列表、上传、详情页                  | `app/templates/documents/*.html`    |
| 5.2.1.8 | 生成迁移                                   | document + chunk 表 + 向量索引      | `alembic/versions/`                 |
| 5.2.1.9 | 编写测试                                   | 文件解析、上传路由、状态更新        | `tests/test_documents.py`           |

#### 5.2.2 RAG 问答

| #       | 任务                                    | 说明                               | 关键文件                          |
| ------- | --------------------------------------- | ---------------------------------- | --------------------------------- |
| 5.2.2.1 | 创建`conversations`/`messages` 模型 | 含 citations JSONB                 | `app/models/conversation.py`    |
| 5.2.2.2 | 创建 chat schema                        | 对话、消息                         | `app/schemas/chat.py`           |
| 5.2.2.3 | 实现 RAG 服务                           | 向量检索、prompt 组装、SSE 流式    | `app/services/rag_service.py`   |
| 5.2.2.4 | 实现 LLM 服务                           | 流式调用 chat/completions          | `app/services/llm_service.py`   |
| 5.2.2.5 | 实现 chat 路由                          | 新建对话、加载历史、SSE 问答、删除 | `app/routers/chat.py`           |
| 5.2.2.6 | 创建 chat 模板                          | 对话列表 + 消息区 + 输入框         | `app/templates/chat/index.html` |
| 5.2.2.7 | 生成迁移                                | conversation + message 表          | `alembic/versions/`             |
| 5.2.2.8 | 编写测试                                | RAG 检索、SSE 端点                 | `tests/test_chat.py`            |

### 5.3 验收标准

- [ ] 可上传 PDF/DOCX/TXT，文件保存后 Celery 异步处理。
- [ ] 处理完成后文献状态变为 `ready`，并显示 chunk 数量。
- [ ] 上传失败时状态为 `failed`，显示错误信息。
- [ ] RAG 问答能返回流式回答，并附带引用来源。
- [ ] 可限定基于某几篇文献进行问答。

---

## 6. 第四阶段：联网搜索与收藏

### 6.1 目标

实现 arXiv + Semantic Scholar 联网搜索，并支持一键收藏到个人文献库。

### 6.2 任务清单

| #     | 任务                         | 说明                               | 关键文件                                                            |
| ----- | ---------------------------- | ---------------------------------- | ------------------------------------------------------------------- |
| 6.2.1 | 创建`paper_bookmarks` 模型 | 含 source/paper_id/title 等        | `app/models/bookmark.py`                                          |
| 6.2.2 | 创建搜索 schema              | 搜索请求/响应、收藏请求            | `app/schemas/search.py`                                           |
| 6.2.3 | 实现 search_service          | 并发请求 arXiv 与 Semantic Scholar | `app/services/search_service.py`                                  |
| 6.2.4 | 实现缓存                     | Redis 缓存搜索结果 24h             | `app/services/search_service.py`                                  |
| 6.2.5 | 实现搜索路由                 | 搜索页、API、收藏                  | `app/routers/search.py`                                           |
| 6.2.6 | 实现收藏路由                 | 收藏列表、取消收藏                 | `app/routers/bookmarks.py`                                        |
| 6.2.7 | 创建模板                     | 搜索页、收藏列表                   | `app/templates/search/*.html`、`app/templates/bookmarks/*.html` |
| 6.2.8 | 生成迁移                     | paper_bookmarks 表                 | `alembic/versions/`                                               |
| 6.2.9 | 编写测试                     | 搜索服务、收藏 CRUD                | `tests/test_search.py`、`tests/test_bookmarks.py`               |

### 6.3 验收标准

- [ ] 输入关键词可搜索 arXiv + Semantic Scholar 论文。
- [ ] 搜索结果按日期降序展示，支持一键收藏。
- [ ] 收藏后可在 `/bookmarks` 查看并取消收藏。
- [ ] 接口异常时不中断主流程，记录 warning 日志。

---

## 7. 第五阶段：笔记与教师资料

### 7.1 目标

实现个人 Markdown 笔记管理，以及教师资料上传、分享、学生下载功能。

### 7.2 任务清单

#### 7.2.1 笔记管理

| #       | 任务               | 说明                         | 关键文件                       |
| ------- | ------------------ | ---------------------------- | ------------------------------ |
| 7.2.1.1 | 创建`notes` 模型 | 含 tags 数组                 | `app/models/note.py`         |
| 7.2.1.2 | 创建笔记 schema    | 增删改查                     | `app/schemas/note.py`        |
| 7.2.1.3 | 实现笔记路由       | 列表、新建、编辑、更新、删除 | `app/routers/notes.py`       |
| 7.2.1.4 | 创建笔记模板       | 列表、编辑页（EasyMDE）      | `app/templates/notes/*.html` |
| 7.2.1.5 | 生成迁移           | notes 表                     | `alembic/versions/`          |
| 7.2.1.6 | 编写测试           | 笔记 CRUD                    | `tests/test_notes.py`        |

#### 7.2.2 教师资料

| #       | 任务                   | 说明                       | 关键文件                                                             |
| ------- | ---------------------- | -------------------------- | -------------------------------------------------------------------- |
| 7.2.2.1 | 创建`resources` 模型 | 含 target_students 数组    | `app/models/resource.py`                                           |
| 7.2.2.2 | 创建资源 schema        | 上传/分享/下载             | 内联或`app/schemas/resource.py`                                    |
| 7.2.2.3 | 实现教师路由           | 资料列表、上传、删除、分享 | `app/routers/teacher.py`                                           |
| 7.2.2.4 | 实现学生资源路由       | 资源列表、详情、下载       | `app/routers/resources.py`                                         |
| 7.2.2.5 | 创建模板               | 教师资源页、学生资源页     | `app/templates/teacher/*.html`、`app/templates/resources/*.html` |
| 7.2.2.6 | 生成迁移               | resources 表               | `alembic/versions/`                                                |
| 7.2.2.7 | 编写测试               | 上传、权限、下载           | `tests/test_teacher.py`、`tests/test_resources.py`               |

### 7.3 验收标准

- [ ] 学生可创建、编辑、删除 Markdown 笔记，支持标签筛选。
- [ ] 教师可上传资料并分享给指定学生或全部学生。
- [ ] 学生只能看到分配给自己或全员公开的资料。
- [ ] 资料下载时校验权限，仅允许有权限的学生/教师下载。

---

## 8. 第六阶段：推荐、优化与部署

### 8.1 目标

完善推荐功能、全局错误处理、日志、性能优化，完成最终部署验证。

### 8.2 任务清单

| #      | 任务                        | 说明                            | 关键文件                                   |
| ------ | --------------------------- | ------------------------------- | ------------------------------------------ |
| 8.2.1  | 实现 recommendation_service | 基于上传文献关键词推荐          | `app/services/recommendation_service.py` |
| 8.2.2  | 实现推荐路由                | `/search/recommend` HTMX 片段 | `app/routers/search.py`                  |
| 8.2.3  | 仪表盘数据填充              | 学生/教师首页展示近期数据       | `app/routers/dashboard.py`               |
| 8.2.4  | 全局异常处理完善            | 401/403/404/422/500 统一处理    | `app/main.py`                            |
| 8.2.5  | 日志打点                    | 文档处理、LLM 调用、搜索异常    | 各服务文件                                 |
| 8.2.6  | 性能优化                    | 向量检索索引、N+1 查询排查      | 各服务文件                                 |
| 8.2.7  | 编写 README.md              | 项目介绍、快速开始              | `README.md`                              |
| 8.2.8  | 编写 AGENTS.md              | 给 AI 编码代理的项目约定        | `AGENTS.md`                              |
| 8.2.9  | 编写 Makefile（可选）       | 简化常用命令                    | `Makefile`                               |
| 8.2.10 | 全链路测试                  | 集成测试、Docker 部署验证       | `tests/`                                 |

### 8.3 验收标准

- [ ] 仪表盘能展示用户相关数据概览。
- [ ] 推荐功能基于用户上传文献返回论文推荐。
- [ ] 全局错误处理覆盖主要异常场景。
- [ ] `docker compose up -d` 后系统可完整使用。
- [ ] 核心流程测试通过。

---

## 9. 测试策略

### 9.1 测试分层

| 层级       | 范围                      | 工具                              | 比例目标 |
| ---------- | ------------------------- | --------------------------------- | -------- |
| 单元测试   | services、工具函数        | pytest                            | 40%      |
| 集成测试   | routers + 内存/测试数据库 | pytest + httpx + async SQLAlchemy | 50%      |
| 端到端测试 | 关键用户流程              | 手动 + Playwright（可选）         | 10%      |

### 9.2 测试环境

- 使用 `pytest-asyncio` 支持异步测试。
- 集成测试使用独立的 **测试数据库**（通过 `TEST_DATABASE_URL` 覆盖）。
- 外部 API（LLM、arXiv）使用 `respx`/`responses` 或手动 mock。
- Celery 任务在测试中使用 `task_always_eager=True` 同步执行。

### 9.3 关键测试用例

- 用户注册/登录/角色权限
- 文件上传、解析、向量化流程
- RAG 问答 SSE 流式响应
- 搜索服务异常降级
- 教师资料权限控制

---

## 10. 风险与应对

| 风险                     | 影响               | 应对措施                                         |
| ------------------------ | ------------------ | ------------------------------------------------ |
| LLM/Embedding API 不稳定 | RAG 与文档处理失败 | 增加重试机制、失败状态反馈、降级提示             |
| pgvector 性能不足        | 检索慢             | 控制 chunk 数量、IVFFlat 索引调优、必要时加 HNSW |
| 外部学术 API 限流        | 搜索失败或结果为空 | 缓存结果、错误降级、记录日志不阻塞主流程         |
| 大文件上传超时           | 用户体验差         | 前端显示进度、后端异步处理、限制文件大小         |
| 前端模板维护复杂         | 后期难扩展         | 保持模板简洁，按模块分目录，必要时引入组件片段   |
| 异步任务丢失             | 文档状态卡住       | Celery 结果后端持久化、任务重试、死信队列        |

---

## 附录：里程碑检查表

| 里程碑        | 完成标准                        | 状态 |
| ------------- | ------------------------------- | ---- |
| M1：骨架可用  | Docker 全栈可启动               | ⬜   |
| M2：认证可用  | 可注册/登录/权限控制            | ⬜   |
| M3：RAG 闭环  | 上传 → 解析 → 问答 端到端可用 | ⬜   |
| M4：搜索收藏  | 联网搜索 + 收藏可用             | ⬜   |
| M5：笔记资料  | 笔记 + 教师资料可用             | ⬜   |
| M6：v1.0 发布 | 部署验证 + 测试通过 + 文档齐全  | ⬜   |

---

## 附录：推荐迭代路线

如果希望更快看到可用版本，推荐按以下顺序开发：

1. **M1 骨架**（必须）
2. **M2 认证**（必须）
3. **M3 RAG 核心**（必须，系统核心价值）
4. **M4 搜索收藏**（快速增强）
5. **M5 笔记资料**（完整闭环）
6. **M6 优化发布**

是否需要我现在从 **M1 项目骨架** 开始逐步实现？
