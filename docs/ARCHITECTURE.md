# 实验室管理系统 — 项目架构文档

> **版本：** v0.2
> **技术栈：** FastAPI + Jinja2 + HTMX · Bootstrap 5 + Alpine.js + EasyMDE · PostgreSQL + pgvector · Redis + Celery · Docker
> **最后更新：** 2026-07-01

---

## 目录

1. [项目概述](#1-项目概述)
2. [系统架构图](#2-系统架构图)
3. [项目目录结构](#3-项目目录结构)
4. [数据库设计](#4-数据库设计)
5. [API 路由设计](#5-api-路由设计)
6. [核心服务说明](#6-核心服务说明)
7. [部署架构](#7-部署架构)
8. [关键设计决策](#8-关键设计决策)
9. [错误处理与日志](#9-错误处理与日志)

---

## 1. 项目概述

### 1.3 研究型问答与 Agent（管线收敛后）

> 原"文献研究 Agent"独立管线（`/research-agent` 页面 + `research_agent_service` + `research_runs` 表）已于 2026-10-24 退役删除：页面此前已 302 到 `/chat`，后端服务与 API 同步移除，`research_runs` 表保留历史数据不再写入。检索证据分层（全文/Wiki/摘要/元数据）与证据充足度评估的设计由现存管线继承。

"研究"能力现在由两条管线承担，不再有第三套并行实现：

- **深度研究（chat 内置剧本）**：`deep_research_service` 五阶段——规划（LLM 产 3 个互补查询）→ 并行检索（本地 + 学术源，时间范围由参数控制）→ **文献筛选（PLAN 阶段 5.2：年份/期刊级别硬过滤 + 批量 LLM 判摘要，一次调用判全部候选，返回前 N 篇与匹配理由；LLM 不可用时按年份回退）** → 证据压缩（筛选命中的论文带筛选依据进入上下文与引用）→ 流式撰写（数据集调研模式额外要求输出数据集清单表格）。深度参数（篇数 3–20/时间范围/仅顶刊/主题综述|数据集调研）由前端深度模式参数面板经 `paper_limit`/`deep_range`/`deep_top_venues`/`deep_screen_mode` 查询参数传入；失败各阶段均有回退。
- **报告导出（PLAN 阶段 5.3）**：`GET /chat/conversations/{cid}/messages/{mid}/export?format=md|docx` 把深度研究回答导出为可下载文件（`report_export_service.markdown_to_docx`，python-docx 转换；**产物不入文献库**，仅本人可导出）。
- **通用 Agent 循环**：`agent_loop` + `agent_tools`，白名单工具、步数预算、全轨迹审计（`result.steps`），供轨迹评测与后续扩展。

### 1.1 目标

构建一个面向高校实验室的综合管理系统，提供以下核心能力：

- **文献 RAG 问答：** 学生上传英文论文 PDF/DOCX，系统自动解析元数据（标题/作者）、向量化，支持基于文献内容的智能问答
- **联网文献搜索与推荐：** 对接 arXiv、Semantic Scholar 等学术 API，支持网页自动化、关键词搜索与智能推荐
- **个人知识管理：** 笔记系统、文献收藏、标签分类
- **教师资料管理：** 资料收集、分类、向学生推送分享

### 1.2 用户角色

| 角色              | 权限范围                                                     |
| ----------------- | ------------------------------------------------------------ |
| **student** | 文献上传/RAG问答/联网搜索/笔记管理/收藏管理/查看教师分享资料 |
| **teacher** | 资料上传与管理/学生列表查看/向学生推送资料（含所有学生权限） |
| **admin**   | 系统管理（预留，v1 不实现）                                  |

---

## 2. 系统架构图

```
                         ┌──────────────────────┐
                         │      用户浏览器        │
                         └──────────┬───────────┘
                                    │ HTTP
                         ┌──────────▼───────────┐
                         │   Nginx (反向代理)    │
                         │   - 静态文件          │
                         │   - / → FastAPI       │
                         │   - SSE 流式代理      │
                         └──┬───────┬───────┬───┘
                            │       │       │
              ┌─────────────▼──┐ ┌──▼─────┐ ┌▼─────────────┐
              │    FastAPI     │ │ Celery │ │    LLM API    │
              │  (Web + API)   │ │ Worker │ │ (OpenAI/兼容)  │
              │                │ │        │ │               │
              │ - 页面渲染      │ │- 文档   │ │- embedding   │
              │ - JWT 认证     │ │  解析  │ │- chat/complet │
              │ - 业务逻辑      │ │- 分块   │ │               │
              │ - SSE 流式     │ │- 向量化 │ └───────────────┘
              └──┬──────┬──────┘ └──┬─────┘
                 │      │          │
        ┌────────▼──┐ ┌─▼─────┐ ┌──▼──────┐
        │ PostgreSQL│ │ Redis │ │ 本地文件  │
        │ +pgvector │ │       │ │ 存储     │
        │           │ │- 会话  │ │ (uploads)│
        │- 业务数据  │ │- 缓存  │ │         │
        │- 向量存储  │ │- 队列  │ │         │
        └───────────┘ └───────┘ └─────────┘
```

### 2.1 数据流

```
文档上传流程:
  User → POST /documents/upload → 文件保存 → Celery Task
    → PyMuPDF/python-docx 解析文本 + 提取PDF元数据（标题/作者）
    → 文本分块 (512 tokens, 128 overlap)
    → 调用 embedding API 生成向量
    → 存入 document_chunks (pgvector)
    → 更新 documents.status = 'ready'

RAG 问答流程:
  User → GET /chat/conversations/{id}/stream?query=...&request_id=... (SSE)
    → 调用 embedding API 对 query 生成向量
    → pgvector 余弦相似度检索 top_k=5 相关 chunks
    → 拼接 system prompt + chunks + query
    → 调用 LLM chat/completions API (stream=True)
    → SSE 逐 token 推送 + 引用来源
    → POST /chat/conversations/{id}/stop?request_id=... 可主动停止生成

联网搜索流程:
  User → GET /search → 输入关键词
    → GET /search/api?q=keyword
    → 并发请求 arXiv API + Semantic Scholar API
    → 合并去重 → 返回统一格式论文列表
    → 用户可一键收藏
```

---

## 3. 项目目录结构

```
lab-management/
│
├── docker-compose.yml              # 多服务编排
├── Dockerfile                      # FastAPI 应用镜像
├── .env.example                    # 环境变量模板
├── .gitignore
├── requirements.txt                # Python 依赖
├── alembic.ini                     # Alembic 配置
│
├── scripts/
│   ├── backup.sh                   # 单次备份（custom 格式 + sha256 + 保留期清理）
│   ├── backup_loop.sh              # 备份守护（启动即备份，之后每 24h）
│   ├── restore.sh                  # 恢复演练（临时库 + 行数对账）
│   ├── check.sh                    # 一键门禁：ruff + JS 语法 + pytest
│   ├── lint.sh / pytest.sh         # 复用 app 容器的 ruff / pytest 入口
│   └── check_js.sh                 # node --check 前端 JS
│
├── nginx/
│   └── nginx.conf                  # 反向代理配置
│
├── alembic/
│   ├── env.py
│   └── versions/                   # 迁移版本文件
│
├── uploads/                        # 上传文件存储（Docker volume）
│
├── docs/
│   └── ARCHITECTURE.md             # 本文档
│
└── app/
    ├── __init__.py
    ├── main.py                     # FastAPI 应用入口 + 生命周期
    ├── config.py                   # 配置（pydantic-settings）
    ├── database.py                 # AsyncEngine + session 工厂
    ├── dependencies.py             # 依赖注入（认证、角色检查）
    │
    ├── models/
    │   ├── __init__.py
    │   ├── base.py                 # SQLAlchemy declarative base
    │   ├── user.py                 # User
    │   ├── document.py             # Document + DocumentChunk
    │   ├── conversation.py         # Conversation + Message
    │   ├── note.py                 # Note
    │   ├── bookmark.py             # PaperBookmark
    │   └── resource.py             # Resource（教师资料）
    │
    ├── schemas/
    │   ├── __init__.py
    │   ├── auth.py                 # 认证请求/响应 schema
    │   ├── document.py
    │   ├── chat.py
    │   ├── note.py
    │   └── search.py
    │
    ├── routers/
    │   ├── __init__.py
    │   ├── auth.py                 # /auth/*
    │   ├── dashboard.py            # /dashboard
    │   ├── documents.py            # /documents/*
    │   ├── chat.py                 # /chat/*
    │   ├── search.py               # /search/*
    │   ├── notes.py                # /notes/*
    │   ├── bookmarks.py            # /bookmarks/*
    │   └── teacher.py              # /teacher/*
    │
    ├── services/
    │   ├── __init__.py
    │   ├── auth_service.py         # 密码哈希、JWT
    │   ├── document_service.py     # 文档解析与分块
    │   ├── embedding_service.py    # embedding API 调用
    │   ├── rag_service.py          # RAG 检索 + LLM 问答
    │   ├── search_service.py       # arXiv + Semantic Scholar
    │   └── recommendation_service.py
    │
    ├── tasks/
    │   ├── __init__.py
    │   ├── celery_app.py           # Celery 实例
    │   └── document_tasks.py       # 文档处理异步任务
    │
    ├── templates/
    │   ├── base.html               # 基础布局
    │   ├── auth/
    │   │   ├── login.html
    │   │   └── register.html
    │   ├── dashboard/
    │   │   ├── student.html
    │   │   └── teacher.html
    │   ├── documents/
    │   │   ├── list.html
    │   │   └── upload.html
    │   ├── chat/
    │   │   └── index.html
    │   ├── search/
    │   │   └── index.html
    │   ├── notes/
    │   │   ├── list.html
    │   │   └── edit.html
    │   └── teacher/
    │       ├── resources.html
    │       └── students.html
    │
    └── static/
        ├── css/
        │   └── style.css
        └── js/
            └── app.js
```

---

## 4. 数据库设计

### 4.1 ER 概览

```
users ──1:N── documents ──1:N── document_chunks
  │
  ├──1:N── conversations ──1:N── messages
  ├──1:N── notes
  ├──1:N── paper_bookmarks
  └──1:N── resources (teacher_id)
```

### 4.2 表结构

#### users

| 列名            | 类型         | 约束                                             | 说明     |
| --------------- | ------------ | ------------------------------------------------ | -------- |
| id              | UUID         | PK, DEFAULT gen_random_uuid()                    |          |
| email           | VARCHAR(255) | UNIQUE, NOT NULL                                 | 登录邮箱 |
| username        | VARCHAR(100) | UNIQUE, NOT NULL                                 | 显示名   |
| hashed_password | VARCHAR(255) | NOT NULL                                         | bcrypt   |
| role            | VARCHAR(20)  | NOT NULL, CHECK IN ('student','teacher','admin') |          |
| avatar_url      | VARCHAR(500) |                                                  | 头像     |
| is_active       | BOOLEAN      | DEFAULT TRUE                                     |          |
| created_at      | TIMESTAMPTZ  | DEFAULT NOW()                                    |          |
| updated_at      | TIMESTAMPTZ  | DEFAULT NOW()                                    |          |

#### documents

| 列名          | 类型          | 约束                                                                      | 说明                              |
| ------------- | ------------- | ------------------------------------------------------------------------- | --------------------------------- |
| id            | UUID          | PK                                                                        |                                   |
| user_id       | UUID          | FK → users, NOT NULL                                                     | 上传者                            |
| filename      | VARCHAR(500)  | NOT NULL                                                                  | 原始文件名                        |
| file_path     | VARCHAR(1000) | NOT NULL                                                                  | 存储路径                          |
| file_type     | VARCHAR(50)   | CHECK IN ('pdf','docx','txt')                                             |                                   |
| file_size     | INTEGER       |                                                                           | 字节数                            |
| title         | VARCHAR(500)  |                                                                           | 文献标题（自动从 PDF 元数据提取） |
| authors       | TEXT          |                                                                           | 作者（自动从 PDF 元数据提取）     |
| status        | VARCHAR(20)   | DEFAULT 'uploading', CHECK IN ('uploading','processing','ready','failed') |                                   |
| chunk_count   | INTEGER       | DEFAULT 0                                                                 |                                   |
| error_message | TEXT          |                                                                           | 处理失败时的错误信息              |
| visibility    | VARCHAR(20)   | DEFAULT 'personal'（应用层）, CHECK IN ('shared','personal')              | 个人库默认；shared 仅历史兼容     |
| review_status | VARCHAR(20)   | NULL 或 IN ('auto_approved','pending','rejected','confirmed')             | 历史审核字段；个人文档为 NULL     |
| review_reason | TEXT          |                                                                           | 审核理由（含建议的正确方向）      |
| reviewed_at   | TIMESTAMPTZ   |                                                                           | 审核/确认时间                     |
| created_at    | TIMESTAMPTZ   | DEFAULT NOW()                                                             |                                   |

> **注：** 上传 PDF 时 PyMuPDF 自动从 `doc.metadata` 提取 title/author。如提取失败，用户可手动填写。

> **可见性与归属（2026-11-16）：** 纯个人知识库。所有文献默认 `visibility='personal'`，
> 列表、详情、原文件、检索与知识卡片一律按 `user_id` / 文档 owner 放行；方向共享池与
> 方向审核已停用（字段保留历史兼容，不再有新写入）。个人库支持
> PDF/DOCX/TXT/PNG/JPG/网页 HTML：图片经视觉模型生成文字描述、网页经 trafilatura
> 提取正文后走同一切分/embedding 流水线。
> 分享不做“同领域实时可见”，改为**知识包**：导出本人文献原文 + analysis 页为 zip；
> 导入方以自己的 `user_id` 重新入库并重新解析，知识卡片按 `user_id` 归属。
>
> **知识卡片模式（2026-11-16）：** 自动生成 source/entity/topic/index/log 已退役；
> 只保留用户主动保存的 `analysis` 卡片，问答检索也只读 analysis。旧页保留数据但不展示/不检索。

#### document_chunks

| 列名        | 类型         | 约束                              | 说明                                          |
| ----------- | ------------ | --------------------------------- | --------------------------------------------- |
| id          | UUID         | PK                                |                                               |
| document_id | UUID         | FK → documents ON DELETE CASCADE |                                               |
| chunk_index | INTEGER      | NOT NULL                          | 分块序号                                      |
| content     | TEXT         | NOT NULL                          | 文本内容                                      |
| embedding   | vector(1536) |                                   | OpenAI text-embedding-3-small，英文文献效果好 |
| metadata    | JSONB        | DEFAULT '{}'                      | {page, title, ...}                            |
| created_at  | TIMESTAMPTZ  | DEFAULT NOW()                     |                                               |

> **索引：** document_chunks 上创建 IVFFlat 向量索引用于余弦相似度检索，建议 lists=100（数据量增长后可调整）：
>
> ```sql
> CREATE INDEX ON document_chunks USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);
> -- 查询时需先 SET ivfflat.probes = 10; 以平衡精度与速度
> ```

#### conversations

| 列名         | 类型         | 约束             | 说明               |
| ------------ | ------------ | ---------------- | ------------------ |
| id           | UUID         | PK               |                    |
| user_id      | UUID         | FK → users      |                    |
| title        | VARCHAR(500) | DEFAULT '新对话' |                    |
| document_ids | UUID[]       | DEFAULT '{}'     | 限定检索的文献范围 |
| created_at   | TIMESTAMPTZ  | DEFAULT NOW()    |                    |
| updated_at   | TIMESTAMPTZ  | DEFAULT NOW()    |                    |

#### messages

| 列名            | 类型        | 约束                                  | 说明                                           |
| --------------- | ----------- | ------------------------------------- | ---------------------------------------------- |
| id              | UUID        | PK                                    |                                                |
| conversation_id | UUID        | FK → conversations ON DELETE CASCADE |                                                |
| role            | VARCHAR(20) | CHECK IN ('user','assistant')         |                                                |
| content         | TEXT        | NOT NULL                              |                                                |
| citations       | JSONB       | DEFAULT '[]'                          | [{chunk_id, doc_title, page, content_snippet}] |
| created_at      | TIMESTAMPTZ | DEFAULT NOW()                         |                                                |

#### notes

| 列名       | 类型          | 约束          | 说明     |
| ---------- | ------------- | ------------- | -------- |
| id         | UUID          | PK            |          |
| user_id    | UUID          | FK → users   |          |
| title      | VARCHAR(500)  | NOT NULL      |          |
| content    | TEXT          |               | Markdown |
| tags       | VARCHAR(50)[] | DEFAULT '{}'  |          |
| created_at | TIMESTAMPTZ   | DEFAULT NOW() |          |
| updated_at | TIMESTAMPTZ   | DEFAULT NOW() |          |

#### paper_bookmarks

| 列名           | 类型          | 约束                                  | 说明                            |
| -------------- | ------------- | ------------------------------------- | ------------------------------- |
| id             | UUID          | PK                                    |                                 |
| user_id        | UUID          | FK → users                           |                                 |
| paper_id       | VARCHAR(200)  | NOT NULL                              | arXiv ID 或 Semantic Scholar ID |
| source         | VARCHAR(50)   | CHECK IN ('arxiv','semantic_scholar') |                                 |
| title          | VARCHAR(1000) | NOT NULL                              |                                 |
| authors        | TEXT          |                                       |                                 |
| abstract       | TEXT          |                                       |                                 |
| url            | VARCHAR(2000) |                                       |                                 |
| published_date | DATE          |                                       |                                 |
| user_notes     | TEXT          |                                       | 用户备注                        |
| is_read        | BOOLEAN       | DEFAULT FALSE                         |                                 |
| created_at     | TIMESTAMPTZ   | DEFAULT NOW()                         |                                 |

#### resources（教师资料）

| 列名            | 类型          | 约束          | 说明                  |
| --------------- | ------------- | ------------- | --------------------- |
| id              | UUID          | PK            |                       |
| teacher_id      | UUID          | FK → users   | 上传教师              |
| title           | VARCHAR(500)  | NOT NULL      |                       |
| description     | TEXT          |               |                       |
| file_path       | VARCHAR(1000) | NOT NULL      |                       |
| file_type       | VARCHAR(50)   |               |                       |
| target_students | UUID[]        | DEFAULT '{}'  | 空数组 = 全部学生可见 |
| created_at      | TIMESTAMPTZ   | DEFAULT NOW() |                       |

#### user_external_auth（外部来源登录态，批次 6a-2）

| 列名              | 类型         | 约束                               | 说明                                   |
| ----------------- | ------------ | ---------------------------------- | -------------------------------------- |
| id                | UUID         | PK                                 |                                        |
| user_id           | UUID         | FK → users, UNIQUE(user_id,source) | 绑定用户                               |
| source            | VARCHAR(32)  | NOT NULL                           | 来源标识（当前 `xmol`）                |
| storage_state_enc | TEXT         | NOT NULL                           | Playwright storage_state 的 Fernet 密文 |
| status            | VARCHAR(20)  | DEFAULT 'active'                   | active / expired（检索失效检测标记）    |
| bound_at          | TIMESTAMPTZ  |                                    | 最近一次绑定时间                       |
| created_at        | TIMESTAMPTZ  | DEFAULT NOW()                      |                                        |
| updated_at        | TIMESTAMPTZ  | DEFAULT NOW()                      |                                        |

> 加密密钥由 `SECRET_KEY` 经 HKDF-SHA256 派生，不单独配置；解绑即删行。
> 检索时按 user_id 解密并注入浏览器上下文，结果缓存按用户隔离；带登录态仍被要求登录则标为 expired。

---

## 5. API 路由设计

### 5.1 认证 `/auth`

登录/注册均需图形验证码（纯 SVG 生成，Redis 一次性存储 5 分钟，降级进程内字典）；登录按 IP+邮箱限流 10 次/5 分钟、注册 5 次/小时。详见 `app/services/captcha_service.py`。

| 方法 | 路径               | 响应     | 说明                  |
| ---- | ------------------ | -------- | --------------------- |
| GET  | `/auth/login`    | HTML     | 登录页面              |
| POST | `/auth/login`    | Redirect | 登录，设置 JWT Cookie |
| GET  | `/auth/register` | HTML     | 注册页面              |
| POST | `/auth/register` | Redirect | 注册，自动登录        |
| GET  | `/auth/logout`   | Redirect | 清除 Cookie           |

> **Token 过期处理：** JWT 存储于 HttpOnly Cookie，过期时间由 `JWT_EXPIRE_MINUTES` 控制（默认 1440 分钟 = 24 小时）。Token 过期后所有受保护路由通过 `dependencies.py` 的 `get_current_user` 依赖返回 302 重定向至 `/auth/login`，前端无需额外处理。v1 不实现 Refresh Token，过期即重新登录。

### 5.2 首页 `/dashboard`

| 方法 | 路径                   | 响应     | 说明                                                         |
| ---- | ---------------------- | -------- | ------------------------------------------------------------ |
| GET  | `/dashboard`         | Redirect | student → /dashboard/student, teacher → /dashboard/teacher |
| GET  | `/dashboard/student` | HTML     | 学生首页：近期笔记/文献/推荐                                 |
| GET  | `/dashboard/teacher` | HTML     | 教师首页：资料概览/学生概览                                  |

### 5.3 文献管理 `/documents`

| 方法   | 路径                       | 响应             | 说明                             |
| ------ | -------------------------- | ---------------- | -------------------------------- |
| GET    | `/documents`             | HTML             | 本人文献列表                     |
| GET    | `/documents/upload`      | HTML             | 上传页面                         |
| POST   | `/documents/upload`      | HTML (HTMX)      | 上传文件，触发异步处理，显示状态 |
| POST   | `/documents/import-url`  | Redirect         | 导入网页到个人库（抓取+解析+向量化） |
| GET    | `/documents/export`      | ZIP              | 导出本人全部文献为知识包         |
| GET    | `/documents/export/{id}` | ZIP              | 导出单篇文献为知识包             |
| GET    | `/documents/import`      | HTML             | 知识包导入页                     |
| POST   | `/documents/import`      | Redirect         | 导入知识包（重新解析，只进本人库） |
| GET    | `/documents/{id}`        | HTML             | 文献详情 + 分块预览              |
| GET    | `/documents/{id}/file`   | File             | 原始文件（图片预览/下载，按权限） |
| DELETE | `/documents/{id}`        | HTML (HTMX)      | 删除文献及相关分块               |
| GET    | `/documents/{id}/status` | HTML (HTMX 片段) | HTMX 轮询处理状态                |

### 5.4 RAG 问答 `/chat`

| 方法   | 路径                                | 响应                    | 说明                          |
| ------ | ----------------------------------- | ----------------------- | ----------------------------- |
| GET    | `/chat`                           | HTML                    | 问答页面（对话列表 + 对话区） |
| POST   | `/chat/conversations`             | HTML (HTMX)             | 新建对话                                      |
| GET    | `/chat/conversations/{id}`        | HTML (HTMX)             | 加载历史消息                                  |
| GET    | `/chat/conversations/{id}/stream` | SSE (text/event-stream) | 发送问题，流式返回回答 + 引用（?query & request_id & mode） |
| POST   | `/chat/conversations/{id}/stop`   | 204 No Content          | 按 request_id 停止正在进行的生成              |
| DELETE | `/chat/conversations/{id}`        | HTML (HTMX)             | 删除对话                                      |
| POST   | `/chat/webauth/session`           | JSON                    | 创建 X-MOL 远程登录会话（截图流，TTL 300s）   |
| WS     | `/chat/webauth/{session_id}`      | JSON 帧                 | 推 JPEG 帧 + 收输入；登录成功后加密存库并推 `login_ok` |
| GET    | `/chat/webauth/xmol/status`       | JSON                    | 查询绑定状态（bound/status/bound_at，不含凭证） |
| DELETE | `/chat/webauth/xmol`              | JSON                    | 解绑并关闭进行中的远程登录会话                |

**两种问答模式**（`mode` Query 参数，默认 `chat`）：

- `chat` 快速问答：意图分析 → 检索 → 流式回答（秒级）。
- `deep` 深度研究：跳过意图分类，走 `app/services/deep_research_service.py`
  四阶段流水线——① 规划（1 次 LLM 产出 3 个英文检索查询，失败回退原句）
  → ② 并行检索（本地 `retrieve_context` + 最多 3 路 `search_academic`，
  `asyncio.gather` 并发、联网限 2、单路失败隔离、整体 30s 超时）
  → ③ 证据压缩（按文档/URL 去重、每文档 ≤2 chunks、≤16 篇摘要、24k 字符、
  引用编号对齐）→ ④ 流式撰写（`_stream_llm_with_retry`，带
  `reasoning_effort` 与 8192 输出上限）。进度通过 `[RESEARCH]` 事件
  （phase=planning/retrieving/retrieved/writing）实时下发。
- 落库：`conversations.mode` 标记会话类型（历史列表图标区分）；
  `messages.meta` 保存规划查询、阶段耗时、证据统计与来源状态
  （刷新后消息下方「研究过程」可展开）。
- 失败处理：规划失败回退原句；单路检索失败标注来源继续；撰写失败/空响应
  降级为证据清单；无证据给明确失败文案；客户端断开时已生成内容尽力落库。
- 独立 `/research-agent` 管线已整体退役删除（详见 1.3），研究能力由深度研究剧本与 Agent 循环承担。

问答观测：每次 RAG 问答写入 `qa_runs`，回答旁的观测弹窗通过 `GET /qa-runs/{run_id}/json` 或
`GET /qa-runs/by-request/{request_id}/json` 拉取完整运行记录；两个 JSON 接口均校验 `user_id`，
非本人或不存在一律 404。列表与指标聚合页 `/qa-runs`、`/qa-runs/metrics` 保留为深层链接，
不再作为侧边栏入口。字段与序列化见 `app/services/qa_run_service.serialize_qa_run`。

### 5.10 系统评测 `/eval`

评测子系统用于量化 RAG 问答质量与 Wiki 知识库的贡献对比：

| 方法 | 路径 | 说明 |
| ---- | ---- | ---- |
| GET | `/eval` | 评测首页：评测集概览 + 触发表单 + 运行记录 |
| POST | `/eval/runs` | 创建评测运行（HTMX 表单），投递 Celery 任务 |
| GET | `/eval/runs/htmx` | 运行记录列表片段（有活动任务时前端轮询） |
| GET | `/eval/runs/{id}` | 运行详情：Wiki 使用对比指标表 + 逐题明细 |
| GET | `/eval/runs/{id}/json` | 完整评测报告 JSON（导出/简历口径核对） |

评测数据集位于 `eval/datasets/`（JSONL），指标与 runner 位于 `eval/` 包；
运行记录持久化在 `eval_runs` 表（迁移 `d1e2f3a4b5c6`）。详见 `eval/README.md`。

### 5.5 联网文献搜索 `/search`

| 方法 | 路径                  | 响应        | 说明                    |
| ---- | --------------------- | ----------- | ----------------------- |
| GET  | `/search`           | HTML        | 搜索页面                |
| GET  | `/search/api`       | HTML (HTMX) | `?q=keyword` 搜索论文 |
| POST | `/search/bookmark`  | HTML (HTMX) | 收藏论文                |
| GET  | `/search/recommend` | HTML (HTMX) | 基于上传文献的智能推荐  |

### 5.6 文献收藏 `/bookmarks`

| 方法   | 路径                | 响应        | 说明     |
| ------ | ------------------- | ----------- | -------- |
| GET    | `/bookmarks`      | HTML        | 收藏列表 |
| DELETE | `/bookmarks/{id}` | HTML (HTMX) | 取消收藏 |

### 5.7 个人笔记 `/notes`

| 方法   | 路径            | 响应        | 说明                        |
| ------ | --------------- | ----------- | --------------------------- |
| GET    | `/notes`      | HTML        | 笔记列表（标签筛选 + 搜索） |
| GET    | `/notes/new`  | HTML        | 新建笔记页面                |
| POST   | `/notes`      | Redirect    | 创建笔记                    |
| GET    | `/notes/{id}` | HTML        | 编辑页面                    |
| PUT    | `/notes/{id}` | Redirect    | 更新笔记                    |
| DELETE | `/notes/{id}` | HTML (HTMX) | 删除笔记                    |

### 5.8 学生查看教师资料 `/resources`

> 学生角色专用，仅能查看分配给自己或全员公开的资料。

| 方法 | 路径                         | 响应         | 说明                                                  |
| ---- | ---------------------------- | ------------ | ----------------------------------------------------- |
| GET  | `/resources`               | HTML         | 资料列表（展示 target_students 包含自己或为空的资料） |
| GET  | `/resources/{id}`          | HTML         | 资料详情 + 文件下载链接                               |
| GET  | `/resources/{id}/download` | FileResponse | 文件下载（校验权限后返回文件流）                      |

### 5.9 教师功能 `/teacher`

| 方法   | 路径                              | 响应        | 说明           |
| ------ | --------------------------------- | ----------- | -------------- |
| GET    | `/teacher/resources`            | HTML        | 资料列表       |
| GET    | `/teacher/resources/upload`     | HTML        | 上传页面       |
| POST   | `/teacher/resources/upload`     | Redirect    | 上传资料       |
| DELETE | `/teacher/resources/{id}`       | HTML (HTMX) | 删除资料       |
| GET    | `/teacher/students`             | HTML        | 学生列表       |
| POST   | `/teacher/resources/{id}/share` | HTML (HTMX) | 分享资料给学生 |

### 5.11 Agent 执行层 `/agent`

| 方法 | 路径 | 响应 | 说明 |
| ---- | ---- | ---- | ---- |
| POST | `/agent/run` | JSON | 执行一次 agent 循环（鉴权；轮数/时间预算可调） |
| GET  | `/agent/artifacts/{user_id}/{run_id}/{filename}` | File | 沙箱产物下载（仅本人） |

`/agent/run` 是评测 Runner 与后续聊天入口共用的执行层：登录用户的身份构造
`ToolContext`（工具只能以本人身份访问数据，模型参数无法注入身份），独立
数据库会话执行；工具白名单 6 个（search_knowledge / search_web_papers /
list_documents / read_document / run_code / save_note）；失败矩阵与预算见
`agent_loop.py` 模块注释（双预算刹车、连续失败熔断、强制总结轮、工具错误
回喂改道）。响应含 `answer / stopped_reason / rounds_used / steps`（完整
执行轨迹，轨迹评测的判分输入）。

聊天页工作模式（2026-11-16 P0 加固）：
- **墙钟预算**：交互式入口用 `AGENT_CHAT_BUDGET_S`（默认 120s），评测 /
  `/agent/run` 仍用 `AGENT_TOTAL_BUDGET_S`（默认 300s）；为总结作答预留
  `min(AGENT_SUMMARY_RESERVE_S, 预算*35%)`（300→75s、120→42s）。
- **零结果熔断**：连续 `AGENT_NO_PROGRESS_LIMIT`（默认 2）轮检索结果全为 0
  且无其它证据产出时，收走 search_knowledge/search_web_papers 并提示模型
  基于已有信息作答，避免"换词瞎搜 5 分钟"。
- **开工前澄清**：无历史、无挂载文献时，孤立英文/型号 token（如「nh1」）或
  无上下文指代词先发 `[CLARIFY]` 请用户补充来源，不再直接开跑。
- **停止**：停止信号在同一进程内同时置位本地 asyncio.Event 与 Redis 标记
  （此前 Redis 模式只写 Redis，Agent 侧同步 `is_set()` 永远读不到，停止按钮
  实际无效）；SSE 收尾统一 `unregister`，不再泄漏内存事件。
- **同轮并行**：一轮里模型给出多个 tool_call 时，`asyncio.gather` 并发执行；
  每个工具用独立 `AsyncSession`（共享会话并发会报 provisioning 错误），结果
  仍按调用顺序回喂。
- **命令输出流式**（2026-11-19）：`run_code`/`run_shell` 优先调沙箱
  `/execute/stream`、`/shell/stream`（NDJSON：stdout/stderr 增量 + 结束帧），
  工具层边收边回调 `ToolContext.output`；`agent_loop` 写入步骤
  `output_tail`（0.4s 节流、尾部 2k 字），聊天 SSE 的 `meta.output_tail` 供
  前端工具卡渲染终端区。老沙箱 404 时自动退回一次性接口并在结束时补推输出。
- **子智能体**（2026-11-19）：`spawn_subagent` 工具派出只读子任务；每个子智能体
  独立数据库会话、独立轮次/时间/Token 预算（8 轮/90s/40k，全任务合计 150k），
  同轮多次调用并行。子智能体工具集不含写库、沙箱执行与 `spawn_subagent`
  （不可递归），避免并发写冲突与绕过用户确认；父卡通过 `step.children` 展示
  子任务状态。
- **工具结果定型**（2026-11-19，1A）：`services/tool_render.py` 把工具返回值压成
  `{type, title, items/text/terminal, meta, note}` 结构，8 个家族覆盖全部白名单
  工具与子智能体；步骤带 `step.render`，聊天 SSE 透传 `meta.render`，历史轨迹
  （`_compact_trace_steps` 取每步最后一条终态帧）用 `data-tool-render` 交给同一
  个前端渲染函数，实时与历史展示一致；无 render 的旧消息走文本回退路径。
- **快速问答提速与长度**（2026-11-19，1B）：`ModePreset.reasoning_effort` 决定
  生成档位（chat/chat_tools = low，最低可用档；缺省回落 `RAG_REASONING_EFFORT`）；
  实测 MiniMax 拒绝 none（requires adaptive thinking），因此不强行关思考。
  意图分类请求同样用 low，网关 400/404/422 时去参重试。生成端按
  `dialogue_act` + 分析器 `answer_depth` 注入长度规则（寒暄一两句、other 简短、
  领域问题 brief/normal/detailed）。
- **轻工具入口**（2026-11-19，1C）：含 URL 或纯图片附件的请求绕过"未绑定文献需
  澄清"，直接走 chat_tools 预设（`fetch_web_page` / `analyze_image` 在白名单内）。
- **产物登记**（2026-11-19，2A）：`artifacts` 表记录用户/会话/消息/请求与文件路径；
  `run_code`/`run_shell` 落盘时登记，助手消息落库后按 `request_id` 回填 `message_id`；
  `list_artifacts` 默认本会话、`scope=all` 跨会话；删会话按登记表清理文件。
- **持久工作区与后台命令**（2026-11-19，2B）：`run_code`/`run_shell` 带
  `workspace=<user>/<conversation>` 走沙箱持久卷；`run_shell(background=true)` +
  `job_status(job_id, wait_s)` 支持长命令异步执行与结果回收。
- **右侧阅读**（2026-11-19，2C）：右栏三格（参考资料/产物/阅读），阅读态加宽且
  可拖动；工具轨迹带 document_id/产物锚点，点击复用 `/documents/{id}/chunks`
  在右侧打开正文，聊天不跳转。
- **执行路由**（2026-11-19，2D）：意图模型输出 `route`
  （rag/quick_tools/suggest_agent/full_document），聊天编排据此选择问答流水线、
  轻工具或升级建议；无 LLM 时规则层用 quick_intent 正则兜底。

---

## 6. 核心服务说明

### 6.1 document_service — 文档解析与分块

```
输入: file_path, file_type
流程:
  1. 根据 file_type 选择解析器:
     - PDF  → PyMuPDF (fitz)
         → 提取纯文本 + 页码信息
         → 读取 doc.metadata 获取 title / author
     - DOCX → python-docx → 提取段落文本
     - TXT  → 直接读取 UTF-8
  2. 按段落 + token 数分块:
     - chunk_size = 512 tokens (~1200 英文字符)
     - overlap = 128 tokens
     - 每个 chunk 记录来源页码
  3. 批量调用 embedding_service 生成 1536 维向量
  4. 批量 INSERT INTO document_chunks
  5. 更新 documents.title, documents.authors（从 PDF 元数据提取）
  6. 开启 pgvector IVFFlat 索引（首次创建时）
输出: documents.status = 'ready', documents.chunk_count 更新

校验策略（在 router 层拒绝，不进入 Celery）:
  - 文件格式: 只允许 .pdf / .docx / .txt（检查 Content-Type + 后缀名双重校验）
  - 文件大小: > MAX_UPLOAD_SIZE_MB 时立即返回 HTTP 413
  - 文件名: 使用 uuid4 重命名后存储，原始文件名仅记录在 documents.filename
```

### 6.2 embedding_service — 向量生成

```
输入: List[str] (文本块列表)
调用: 按 EMBEDDING_PROVIDER 分发（dashscope 原生接口 / OpenAI 兼容接口）
  - 默认 OpenAI 兼容：POST {EMBEDDING_BASE_URL}/embeddings，model: {EMBEDDING_MODEL}
  - 本地测试可指向 Ollama（docker compose 内 http://ollama:11434/v1，bge-m3）
  - 维度 EMBEDDING_DIMENSION 需与迁移中的 vector(1024) 列一致（当前 1024）
输出: List[List[float]]
```

> Rerank 精排默认独立配置 `RAG_RERANK_BASE_URL` / `RAG_RERANK_API_KEY`
> （如 SiliconFlow `/v1/rerank`）；未配置时回退 embedding 接入配置。
> embedding 切到本地模型后，精排必须显式指向仍能提供 rerank 的外部服务。
>
> 失败治理（2026-11-16）：401/402/403 视为硬失败，立即进入
> `RAG_RERANK_HARD_COOLDOWN_S`（默认 600s）冷却；超时/网络/429/5xx 连续 3 次失败
> 进入 `RAG_RERANK_TRANSIENT_COOLDOWN_S`（默认 60s）冷却。冷却期内不再发起外部
> 请求，直接走本地兜底重排（`RAG_LOCAL_RERANK_ENABLED`：仅对含英文缩写/型号/数字的
> 查询按词面命中加权，纯自然语言保持原序）。失败/冷却会写
> `retrieval_status["rerank_degraded"]=True`，最终落 `qa_runs.retrieval_degraded`
> 并在回答前给用户"精排降级说明"。运行状态可用 `GET /health/ai` 查看
> （`state/consecutive_failures/last_error/cooldown_remaining_s`，不含密钥）。

### 6.3 rag_service — RAG 检索与问答（意图分层分流）

#### 意图分析与策略（intent_service，规则 → LLM → 策略校验）

```
Layer 1（~0ms 规则层）: 高精度关键词/正则，覆盖寒暄、精读、推荐、文献检索、综述、
                        写作、时效/事实核验等确定场景；只建立硬约束，不处理所有自然语言
Layer 2（LLM 原子分析）: 灰色地带输出 QueryAnalysis JSON：resolved_query、question_type、
                        needs_local_docs/wiki/academic_search/general_web/full_document/
                        citations/clarification、answer_depth、confidence、reasons；
                        输入含方向、联网开关、最近历史；Redis key 含方向与历史摘要哈希
Layer 3（策略校验）:     生成 RetrievalPlan；联网关闭、未绑定全文、casual 冲突、低置信度
                        技术问题等由后端代码覆盖/补默认值，不直接信任 LLM 开关；
                        需澄清时主 SSE 在检索前发 [CLARIFY] 事件并正常 RUN+DONE 收尾
执行:                     chat_stream_with_history 直接消费 RetrievalPlan 的 resolved_query、
                        use_wiki、use_*、use_full_document、show_citations 字段；
                        需澄清时前端渲染琥珀色澄清气泡（chat-clarify），话术落库；
                        灰区推荐（规则未命中但判定为 recommendation）在主链路内走
                        推荐流并补写 qa_runs；experiment_detail 类型放宽单篇片段
                        上限（max_chunks_per_doc 3→8，实测 recall/MRR/NDCG 全面提升），
                        混合关键词经对照确认为净负贡献，维持默认关闭
兼容:                     全部问答路径（主链路/旧 /chat/stream/文献库洞察）均经
                        analyze_query → RetrievalPlan，无剩余 classify_intent 调用方；
                        plan 映射回 IntentDecision 供 qa_runs 旧字段与生成层使用；
                        生成侧按 question_type 注入回答结构指引（ANSWER_PROFILE_GUIDANCE）；
                        qa_runs 支持用户反馈（POST /qa-runs/{id}/feedback，
                        迁移 d5e6f7a8b9c0），指标页含反馈数与好评率
```

#### 主链路（chat_stream_with_history，SSE）

```
输入: query, conversation_id, document_ids(挂载文献), include_web, rewrite_query
流程:
  1. 保存用户消息、加载历史（>10 条时 LLM 压缩为摘要 + 最近 8 条）
  2. 投机并行：意图 LLM 分类进行期间，预先启动查询 embedding 任务
     （文献类路径必然需要；判为 knowledge/casual/精读则取消）
  3. 分类结果决定检索路径；追问含指代信号（"那它的缺点呢"）时，
     检索 query 拼入最近两条用户消息（_build_contextual_retrieval_query），
     生成侧仍用原始问题
  4. retrieve_context：向量检索（预计算向量）+ 可选混合关键词（RRF）+ rerank 精排
     （bge-reranker-v2-m3，候选 15 → top 6）+ 知识卡片（analysis，预算优先）+ 可选联网论文；
     网页快照来源带 weak_source 标记降权；精排失败/冷却时按本地词面兜底排序，
     并在 `retrieval_status` 标记 `rerank_degraded`
  5. 按意图子模式选 prompt（SYSTEM/DEEP_READING/SURVEY/WRITING），
     回答长度按问题复杂度自适应（简单 ≤300 字，复杂可到 2000 字），
     max_tokens=RAG_MAX_TOKENS(4096)，reasoning_effort 可配（默认 medium）
  6. SSE 逐 token 推送；生成后校验（有检索上下文时核对答案与资料一致性，
     问题列表作为校验提示追加）；[CITATIONS]/[RUN]/[DONE] 事件收尾
  7. 回答落库；knowledge 类且无历史的问答写入 Redis 缓存（TTL 2h）
输出: SSE stream (text/event-stream)
```

问答观测：每次 RAG 问答写入 `qa_runs`（状态 completed/stopped/failed/retrieval_failed/
cached，检索与首 token 耗时，上下文标题，校验结论，错误信息，`retrieval_degraded`
降级标记），断连/中止场景取消安全落库；用户停止时部分回答落库并带「（生成已停止）」
标记。详见 5.4 的观测接口与 `app/services/qa_run_service.serialize_qa_run`。
2026-11-16 补齐质量数据：`prompt_tokens/completion_tokens` 由流式 usage 或 Agent
循环用量写入（此前恒为空）；Agent 路径补写 `first_token_ms` 与按工具结果去重回算的
`chunks_count/wiki_count/web_papers_count/context_titles`；`retrieval_degraded` 同时
覆盖 embedding 与 rerank 两类降级，用户看到的降级说明按来源区分。
`GET /health/ai` 提供 LLM/embedding 模型与精排健康快照（只读诊断，不含密钥）。

流水线时间线（PLAN 阶段 1）：每次问答/深度研究另写 `pipeline_runs`（1 条）+
`pipeline_steps`（每节点 1 条：intent/embed/retrieve/llm_generate/llm_validate/persist，
深度研究为 plan/retrieve/write），由 `PipelineRecorder` 在 SSE 流的 finally 统一落库
（写库失败不影响回答）。聊天页回答下方默认收起的「执行过程」面板与观测页
`/qa-runs/pipeline`（**仅本人可见**，与 qa_runs 列表同一隐私口径）读取这些数据；
`source_statuses[].elapsed_ms` 提供源级耗时。保留期 `PIPELINE_RETENTION_DAYS=30`，
由 Celery 每日任务 `purge_pipeline_history` 清理。

检索降级：embedding 故障时路由层传入 `query_vectors=None`，`retrieve_context`
内部降级为关键词检索（关键词分块作为一等候选注入融合，可选 rerank 精排；
Wiki 走内置关键词兜底），降级状态经 `retrieval_status` 出参带出——回答正文
前置"检索降级说明"块（随消息持久化），并写入 qa_runs 的 `retrieval_degraded`。
精排故障走同一套出参约定（`rerank_degraded`）：回答前置"精排降级说明"
（按 embedding/rerank/两者选择话术），`retrieval_status` 同时带
`rerank_cooldown` 供观测定位。

### 6.4 search_service — 学术搜索（多源 + 节流 + 换源）

```
输入: query, limit, only_top_venues, time_range(2y/5y/all), browser_source(x_mol/baidu_xueshu/google_scholar_mirror|none), fresh
流程:
  1. 查询规划: 中文主题经 LLM 翻译为英文学术短语（失败回退词表），缓存复用
  2. 结构化来源并发（统一页预算 10s，慢源隔离不互相拖垮）:
     - OpenAlex 多排序策略（relevance/cited_by/recent，策略内 Semaphore=2）
     - Semantic Scholar / Crossref / DBLP
     - PubMed（仅医学方向，走官方 E-utilities）
  3. 浏览器补充源（browser_source，与结构化来源并行）:
     - 免登录公开页抓取（Playwright 无头 + 基础指纹伪装）
     - 结果 Redis 缓存（成功 1h / 空结果 60s / 被拦冷却 5min）
     - 被反爬/验证码拦截如实上报 blocked / login_required，不伪装 0 结果
     - 网页快照旁路已移除（PLAN 阶段 2.3）：不再自动抓 title+snippet 快照，
       `_search_public_academic_source` 保留供手动入口复用
  4. 防限流三层: 来源级跨请求节流（source_throttle: 并发上限+启动间隔，
     S2 无 key 时串行+3s）→ 429 尊重 Retry-After 冷却 → 失败软冷却。
     重试为固定短退避（SEARCH_RETRY_BASE_WAIT=1.5s，最多 2 次尝试，
     不再指数退避；PLAN 阶段 2.1）
  5. 合并去重（DOI/标题归一）→ 年份过滤 → 严格相关性打分 → 顶刊偏好（可回退）
  6. 观测: source_statuses（每源状态+elapsed_ms）+ source_contribution（每源进入最终结果篇数）
输出: { papers, total, query_used, external_links, source_statuses,
        source_contribution, degraded, browser_source, ... }
```

缓存：两级 key（PLAN 阶段 2.2）。一级词形 key（归一化词元）零成本命中同措辞
重复提问；二级语义 key（LLM 从原始问句抽取的实体词集合排序拼接，顺序无关）
让"YOLOv8 有哪些改进"与"讲讲 YOLOv8 和 YOLOv5 的区别"命中同一份缓存；
抓取成功后两级 key 同时写入，hit/miss 均有日志（`search_cache hit/miss`）。
缓存 key 包含查询词、方向、过滤条件与用户边界；降级结果只写短 TTL 缓存，
来源恢复后能尽快重取。相关配置见 `.env.example` 的 `SEARCH_THROTTLE_*`、
`SEARCH_MAX_RETRIES`、`SEARCH_RETRY_BASE_WAIT`、`SEARCH_ACADEMIC_BUDGET_SECONDS`、
`SEMANTIC_SCHOLAR_THROTTLE_INTERVAL_MS`、`GOOGLE_SCHOLAR_MIRROR_URL`、
`ACADEMIC_BROWSER_*`。

### 6.5 recommendation_service — 文献推荐

```
输入: user_id
流程:
  1. 查询用户已上传文献的 title 字段
  2. 提取高频关键词（简单词频 + 停用词过滤）
  3. 取 top-3 关键词依次调用 search_service
  4. 汇总结果，过滤已收藏论文
输出: { recommendations: [{paper_id, title, ...}, ...] }
```

### 6.6 wiki_service — Wiki 生成与质量门控

```
消化入口: ingest_document(db, document, text)
  1. 开关与长度检查（WIKI_GENERATION_ENABLED / WIKI_MIN_TEXT_LENGTH）
  2. analyze_document:
     - 文本 > WIKI_MAPREDUCE_MIN_CHARS(8000) → map-reduce 分层分析：
       按段落分批（WIKI_MAP_BATCH_CHARS=6000，上限 12 批，并发 3），
       map 每批抽取事实卡片（facts/entities/逐字 quotes），
       reduce 综合为结构化 JSON（summary/entities/topics/key_points/quotes）；
       单批失败只丢该批，全败/reduce 失败回退单次调用，401 回退伪模式
     - 短文献直接单次调用（前 8000 字符）
  3. validate_analysis 可溯源门控：quotes 去空白后必须是原文子串、
     entities 名称必须出现在原文、key_points 丢弃空串与伪模式占位；
     只丢字段不中断流水线
  4. score_analysis 质量评分门控（WIKI_REVIEW_GATE_ENABLED，阈值 0.6）：
     LLM 按忠实性+相关性整体评分，低于阈值 → 本次产出的素材/实体/主题页
     状态落 needs_review（不进 RAG 检索，列表带「待复核」徽章），
     教师/管理员经 POST /wiki/pages/{slug}/approve 复核转正；
     LLM 不可用/评分失败一律 fail-open 放行
  5. 页面生成：素材摘要页按 document_id 复用（防跨天重建重复）、
     实体/主题页基于分析产出实质内容（evidence/出处/key_points），
     存量旧模板空壳页（is_placeholder_wiki_content 识别）在再次命中时整体重建；
     列表对空壳打「占位」徽章
  6. 生成 embedding、重建双向链接、更新索引/日志页（恒为 completed）
重建: POST /wiki/rebuild/{document_id} 投递 Celery regenerate_wiki（长任务不占 HTTP）；
      批量重建: python -m app.management.rebuild_wiki_all [--dry-run] [--limit N]（含源文件预检）
```

---

## 7. 部署架构

### 7.1 整体结构

```
┌──────────────────────────────────────────────┐
│              宿主机 (开发机/服务器)              │
│                                              │
│  ┌────────────────────────────────────────┐  │
│  │          Docker Compose 网络            │  │
│  │                                        │  │
│  │  ┌──────────┐  ┌──────────┐           │  │
│  │  │  Nginx   │  │  Celery  │           │  │
│  │  │  :80     │  │  Worker  │           │  │
│  │  └────┬─────┘  └──────────┘           │  │
│  │       │                                │  │
│  │  ┌────▼─────┐  ┌──────────┐           │  │
│  │  │ FastAPI  │  │  Redis   │           │  │
│  │  │  :8000   │  │  :6379   │           │  │
│  │  └──────────┘  └──────────┘           │  │
│  │                                        │  │
│  │  ┌──────────────┐  ┌──────────────┐   │  │
│  │  │ PostgreSQL   │  │   uploads/    │   │  │
│  │  │ +pgvector    │  │  (volume)     │   │  │
│  │  │ :5432        │  │               │   │  │
│  │  └──────────────┘  └──────────────┘   │  │
│  └────────────────────────────────────────┘  │
│                                              │
│  ┌────────────────────────────────────────┐  │
│  │  Docker Volumes (数据持久化)            │  │
│  │  - pgdata/  : PostgreSQL 数据文件      │  │
│  │  - redisdata/: Redis 持久化文件        │  │
│  │  - uploads/  : 用户上传文献文件         │  │
│  └────────────────────────────────────────┘  │
└──────────────────────────────────────────────┘
```

本地 embedding（可选）：docker compose 内含 `ollama` 服务（bge-m3，监听
127.0.0.1:11434），app/celery 经 `http://ollama:11434/v1` 调用向量化；
模型常驻由 `OLLAMA_KEEP_ALIVE` 控制，模型文件持久化在 `ollama-models` 卷。
embedding 指向本地时，rerank 精排需独立配置 `RAG_RERANK_*` 指回外部服务。

**Agent 代码沙箱（sandbox）**：独立容器，只连接 `sandbox-net`（`internal: true`
的桥接网络，无出网网关，物理断网）；app 同时挂 `lab-network` 与 `sandbox-net`，
经 `http://sandbox:8001` 调用。沙箱执行模型：

- 鉴权：`X-Sandbox-Token` 头（`SANDBOX_TOKEN`），为空时 `run_code` 工具安全降级；
- 隔离：容器 `read_only` + tmpfs 工作区（64MB）、`mem_limit 512m`、`cpus 0.5`、
  `pids_limit 64`；子进程另有 RLIMIT_AS(1GB)/RLIMIT_CPU/RLIMIT_FSIZE 二道闸
  （RLIMIT_AS 限制虚拟地址空间，不能压到 400MB —— numpy 导入会被误伤卡死）；
- 执行：每次一个独立工作目录，新进程组，超时 kill 全组；
- 持久工作区（2B）：沙箱挂 `sandbox_workspace:/workspace`，按
  `<user_id>/<conversation_id>` 保留文件（跨轮次可打开旧文件增量修改）；
  只回收本次运行改动的文件；超过 `SANDBOX_WORKSPACE_RETENTION_DAYS`（默认 7 天）
  的文件在启动时与每 6 小时清理一次，活跃会话不受影响；
- 流式：`/execute/stream`、`/shell/stream` 以 NDJSON 逐帧下发 stdout/stderr，
  最后发结束帧（退出码/耗时/产物）；限额、超时杀组与产物规则和一次性接口一致；
- 后台命令（2B）：`/shell/background` 立即返回 job_id（进程写日志文件），
  `/jobs/{id}` 查状态/输出/产物，`DELETE /jobs/{id}` 取消；任务日志保留 1 天；
- 输出：stdout/stderr 各截 32KB；产物 ≤5 个、单个 ≤2MB、扩展名白名单；
- 产物：app 收到 base64 后落盘 `uploads/sandbox/<user_id>/<run_id>/`，
  经 `/agent/artifacts/{user_id}/{run_id}/{filename}` 仅本人可访问；
- 环境：`MPLBACKEND=Agg`、`MPLCONFIGDIR`/`XDG_CACHE_HOME` 指向 tmpfs
  （否则只读根文件系统下 matplotlib 导入被拖慢）；子进程环境剔除
  TOKEN/KEY/SECRET/PASSWORD 类变量（`python -I` 不清除普通环境变量）。

### 7.2 Docker Compose 配置

The deployment stack runs a dedicated `celery-beat` service for configured periodic
tasks. Nginx is the only public listener by default; direct application,
PostgreSQL, Redis, and SearXNG ports bind to localhost for local diagnostics.

A separate `backup` service (same `pgvector/pgvector:pg16` image as `postgres`)
performs the daily `pg_dump`; every long-running service sets
`restart: unless-stopped` so containers come back after a process crash or an
engine restart (details in §7.5 and `docs/OPS-运维手册.md`).

```yaml
# docker-compose.yml
services:
  nginx:
    image: nginx:alpine
    ports:
      - "80:80"
    volumes:
      - ./nginx/nginx.conf:/etc/nginx/nginx.conf:ro
      - ./app/static:/static:ro
    depends_on:
      - app

  app:
    build: .
    env_file:
      - .env
    volumes:
      - uploads:/app/uploads
    depends_on:
      postgres:
        condition: service_healthy
      redis:
        condition: service_started

  celery-worker:
    build: .
    command: celery -A app.tasks.celery_app worker --loglevel=info --concurrency=2
    env_file:
      - .env
    volumes:
      - uploads:/app/uploads
    depends_on:
      postgres:
        condition: service_healthy
      redis:
        condition: service_started

  postgres:
    image: pgvector/pgvector:pg16
    environment:
      POSTGRES_DB: lab_management
      POSTGRES_USER: lab
      POSTGRES_PASSWORD: ${DB_PASSWORD}
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U lab -d lab_management"]
      interval: 5s
      timeout: 5s
      retries: 5

  redis:
    image: redis:7-alpine
    volumes:
      - redisdata:/data

  ollama:
    image: ollama/ollama:latest
    environment:
      - OLLAMA_KEEP_ALIVE=24h
    volumes:
      - ollama-models:/root/.ollama
    ports:
      - "127.0.0.1:11434:11434"

  sandbox:
    build: ./sandbox
    environment:
      SANDBOX_TOKEN: ${SANDBOX_TOKEN}
    read_only: true
    tmpfs:
      - /tmp/sandbox:size=64m,mode=1777
    mem_limit: 512m
    cpus: 0.5
    pids_limit: 64
    networks:
      - sandbox-net        # internal 网络，无出网

networks:
  lab-network:
    driver: bridge
  sandbox-net:
    driver: bridge
    internal: true        # 沙箱物理断网

volumes:
  pgdata:       # PostgreSQL 数据持久化
  redisdata:    # Redis 持久化
  uploads:      # 用户上传文献文件持久化
  ollama-models:  # 本地 embedding 模型文件
```

### 7.3 环境变量

```bash
# .env.example — 复制为 .env 后填写

# ---------- 应用 ----------
APP_NAME=LabManagement
SECRET_KEY=change-me-to-a-random-string-64-chars
DEBUG=true

# ---------- 数据库 ----------
DB_PASSWORD=change-me
DATABASE_URL=postgresql+asyncpg://lab:${DB_PASSWORD}@postgres:5432/lab_management

# ---------- Redis ----------
REDIS_URL=redis://redis:6379/0

# ---------- LLM (OpenAI 或兼容 API) ----------
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=sk-xxx
LLM_MODEL=gpt-4o-mini
EMBEDDING_MODEL=text-embedding-3-small

# ---------- JWT ----------
JWT_SECRET=change-me
JWT_ALGORITHM=HS256
JWT_EXPIRE_MINUTES=1440

# ---------- 上传 ----------
UPLOAD_DIR=./uploads
MAX_UPLOAD_SIZE_MB=50
```

### 7.4 启动步骤

```bash
# 1. 克隆项目
git clone <repo-url> lab-management
cd lab-management

# 2. 配置环境变量
cp .env.example .env
# 编辑 .env，必填项：DB_PASSWORD、LLM_API_KEY、JWT_SECRET、SECRET_KEY

# 3. 启动所有服务
docker compose up -d

# 4. 执行数据库迁移（首次）
docker compose exec app alembic upgrade head

# 5. 浏览器访问
# http://localhost
```

### 7.5 数据库备份与恢复

备份由 compose 的 `backup` 服务承担（2026-11-17 起）：

- **镜像**：与 `postgres` 同用 `pgvector/pgvector:pg16`——`pg_dump`/`pg_restore`
  版本必须与服务器一致，装进 app 镜像反而容易版本不匹配且让镜像再胖一圈。
- **节奏**：容器启动先备份一次，之后每 `BACKUP_INTERVAL_SECONDS`（默认 86400s）一次。
  postgres 官方镜像不带 cron，单实例下用 `scripts/backup_loop.sh` 的循环代替调度器。
- **产物**：宿主机 `./backups/lab_backup_<UTC时间戳>.dump`（`pg_dump -Fc -Z 6`）+
  同名 `.sha256`；保留 `BACKUP_RETENTION_DAYS`（默认 14）天。
- **校验**：写入前先落 `.part` 临时文件，`pg_restore -l` 能读出清单才原子改名，
  避免"文件有了但其实是半截"。
- **恢复**：`scripts/restore.sh` 默认还原到临时库 `lab_restore_check`，对账
  （关键表行数 + `alembic_version` + pgvector 扩展）后删除；生产库真还原的步骤见
  [OPS-运维手册.md](OPS-运维手册.md)。

```bash
make backup                  # 立刻备份（Windows 无 make：bash scripts/backup.sh）
make restore                 # 恢复演练（最新备份 → 临时库 → 对账）
docker compose logs -f backup
```

---

## 9. 错误处理与日志

### 9.1 全局异常处理

在 `app/main.py` 通过 FastAPI 的 `exception_handler` 统一处理：

| 异常类型                   | HTTP 状态码 | 处理方式                                          |
| -------------------------- | ----------- | ------------------------------------------------- |
| `AuthenticationError`    | 401         | 重定向至`/auth/login`                           |
| `PermissionError`        | 403         | 返回 403 页面                                     |
| `HTTPException(404)`     | 404         | 返回 404 页面                                     |
| `RequestValidationError` | 422         | HTMX 请求返回错误片段 HTML，普通请求返回 JSON     |
| 未捕获异常 (`Exception`) | 500         | 记录完整堆栈日志，返回通用 500 页面（不暴露细节） |

### 9.2 日志配置

```python
# app/main.py 生命周期中配置
import logging

logging.basicConfig(
    level=logging.INFO,          # 生产改为 WARNING
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Celery Worker 单独在 celery_app.py 中配置相同格式
```

关键日志点：

- 文档处理任务开始/完成/失败（含 `document_id`）
- LLM API 调用耗时与 Token 用量
- arXiv / Semantic Scholar 请求异常（不中断主流程，记录 WARNING）
- 用户登录失败（记录 IP，防暴力破解排查）

### 7.6 运行时设置：模型档案（管理员）

`app_settings` KV 表（key 主键 + value + updated_by/updated_at）承载运行时可变配置，
首个用途是 `llm_active_profile`——模型档案的生效指针：

- **档案来源**：`.env` 的 `LLM_PROFILE_<名字>_*` 一组一套；`.env` 直配的
  `LLM_*` 三件套恒为 `default` 档案（兼容现状）。key 只进 `.env` 与内存，界面只显示"已配置"（无任何 key 字符），
  不进数据库、不回传前端（`/settings` 只见脱敏形式）。
- **切换**：管理员专用页 `/settings`（`require_admin`）一键切换 + 连通性测试；
  切换落库后把三元组写回 `get_settings()` 单例——全部 LLM 调用点从单例读值，
  86 处引用零改动、免重启生效。
- **跨进程**：Web 进程 lifespan 按 `LLM_PROFILE_SYNC_INTERVAL_S` 轮询同步
  （0=关闭，测试置 0）；Celery 在会触发 LLM 的任务入口（文档处理/知识图谱/
  推荐富化/Wiki 重建）与评测 CLI 的 live 模式入口显式同步。
- **降级**：指针指向的档案被删/改名时回退 default；数据库不可达时沿用当前配置并告警。

---

## 8. 关键设计决策

| 决策项      | 选择                     | 理由                                                            |
| ----------- | ------------------------ | --------------------------------------------------------------- |
| Web 框架    | FastAPI                  | 原生 async、自动 OpenAPI 文档、SSE 支持好                       |
| 模板引擎    | Jinja2                   | FastAPI 内置，性能好，服务端渲染                                |
| 前端交互    | HTMX + Alpine.js         | 无需 SPA 框架，HTMX 做局部刷新/轮询，Alpine.js 处理少量 JS 交互 |
| CSS 框架    | Bootstrap 5              | 组件完善、文档丰富、上手快，CDN 直接引入                        |
| 流式回答    | SSE (Server-Sent Events) | 原生浏览器支持，比 WebSocket 轻量，适合单向流式输出             |
| 向量存储    | pgvector (IVFFlat)       | 和业务数据同库，零额外运维；数据量 < 100 万时 IVFFlat 足够      |
| 向量维度    | 1536                     | text-embedding-3-small 维度，英文文献效果最优                   |
| 文档分块    | 512 tokens + 128 overlap | RAG 标准实践，英文论文语境下检索精度和上下文完整度均衡          |
| PDF 解析    | PyMuPDF (fitz)           | 纯 Python、速度快，同时支持文本提取和元数据读取（标题/作者）    |
| 异步任务    | Celery + Redis           | 文档解析可能耗时数十秒，不可阻塞 HTTP 请求                      |
| 文献搜索    | arXiv + Semantic Scholar | 免费、无需 API Key、覆盖主流英文学术文献                        |
| 富文本编辑  | EasyMDE (Markdown)       | 轻量、Markdown 友好、便于后续检索                               |
| Python 版本 | 3.12                     | 稳定最新版，asyncio 完善                                        |
| 文件存储    | 本地存储                 | Docker volume 挂载，后期可迁移至 S3/MinIO                       |
| 数据库      | PostgreSQL 16 + pgvector | Docker 容器运行，命名 volume 持久化，pg_dump 备份               |
| 部署        | Docker Compose           | 一键启动所有服务，本地开发与后期服务器部署命令一致              |
