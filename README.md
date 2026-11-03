# 实验室管理系统

> 面向高校实验室的综合管理系统：文献 RAG 问答、联网学术搜索、个人笔记、教师资料推送。
>
> 文献库分「方向共享池」（仅 PDF，按标题+摘要自动审核方向匹配度）与
> 「个人知识库」（支持 PDF/DOCX/TXT、网页导入、图片视觉理解），
> 共享文献可追溯上传者。

---

## 核心能力（多模态解析 + 内容合规 + 可评测 + 安全与可观测）

- **认证安全**：登录/注册图形验证码（SVG，Redis 一次性存储）、防爆破限流
  （登录 10 次/5 分钟、注册 5 次/小时）、写操作同源 Origin 校验（CSRF 纵深防御）。
- **AI 问答**：原子化意图分析（规则 + LLM + 策略校验，指代追问自动解析、
  不明确时先澄清），检索按问题类型分化（实验数字类放宽片段上限），流式回答
  + 引用 + 生成后事实校验 + 错误环节（error_stage）可追溯。
- **深度研究 + Agent 执行层**：深度研究四阶段流水线（规划 → 并行检索 →
  证据压缩 → 流式撰写）；通用 Agent 循环 `POST /agent/run`（6 个白名单工具、
  双预算刹车、完整执行轨迹审计，供评测与界面共用）。
- **多源学术搜索**：OpenAlex/Semantic Scholar/Crossref/DBLP/PubMed 并发 +
  来源级跨请求节流（主动防 429）+ 免登录浏览器换源重搜（X-MOL/百度学术/
  谷歌学术镜像，被反爬如实上报）；来源状态与贡献率全程可观测。
- **质量闭环**：回答 👍/👎 反馈 → qa_runs 落库 → 指标页好评率与出错环节分布；
  意图分流黄金集（28 例）与检索黄金集（真实语料）可重复评测。

对 PDF 与图片做完整多模态管线：版式理解（双栏/标题/表格/图注）→ 图片 VLM 中文描述 →
内容安全双层闸（敏感词 + 图片 VLM 分类 + EXIF 脱敏）→ 块类型入库
（text/table/figure/formula/ref，支持按类型检索）→ DOI→Crossref 元数据回填。
配套三个专项评测 runner（合规/解析质量/多模态检索），指标可复现（真实论文实测：
表格召回 0.85、图注 100%、图块描述 14/14、定向检索 Recall@5=1.00、合规拦截 100%/误杀 0）。

> 详细设计与指标见 [`docs/RESUME_SUMMARY.md`](docs/RESUME_SUMMARY.md)（项目总结/简历要点）、
> [`docs/DESIGN-multimodal-parsing.md`](docs/DESIGN-multimodal-parsing.md)（设计文档）。

---

## 技术栈

- **后端**：FastAPI + SQLAlchemy 2.0 + asyncpg + Pydantic
- **前端**：Jinja2 + HTMX + Alpine.js + Bootstrap 5
- **数据库**：PostgreSQL 16 + pgvector
- **队列**：Redis + Celery
- **部署**：Docker Compose + Nginx

---

## 快速开始

### 1. 环境准备

确保已安装：

- Docker 24.x+
- Docker Compose 2.x+

### 2. 启动服务

```bash
# 复制环境变量模板
cp .env.example .env

# 编辑 .env 填写必填项（DB_PASSWORD、LLM_API_KEY、JWT_SECRET、SECRET_KEY、
# SANDBOX_TOKEN：Agent 代码沙箱鉴权令牌，随机长字符串）

# 启动所有服务（含沙箱执行容器）
docker compose up -d

# 首次执行数据库迁移
docker compose exec app alembic upgrade head

# 访问 http://localhost
```

Agent 代码沙箱（`sandbox` 服务）只连接内部网络 `sandbox-net`，无外网访问；
app 通过 `http://sandbox:8001` 调用。`SANDBOX_TOKEN` 为空时 `run_code` 工具
自动降级为“未配置”错误，不影响其他功能。

### 3. 停止服务

```bash
docker compose down
```

---

## 开发模式

```bash
# 1. 启动数据库和 Redis
docker compose up -d postgres redis

# 2. 创建虚拟环境并安装依赖
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt

# 3. 复制并编辑 .env（使用 localhost 地址）
cp .env.example .env

# 4. 执行迁移
alembic upgrade head

# 5. 启动开发服务器
uvicorn app.main:app --reload
```

### Embedding 接入

默认走外部 OpenAI 兼容 API（`EMBEDDING_BASE_URL` + `EMBEDDING_API_KEY`）。
测试环境可用本地 Ollama：`docker compose up -d ollama` 后
`docker compose exec ollama ollama pull bge-m3`，然后在 `.env` 设置
`EMBEDDING_PROVIDER=openai`、`EMBEDDING_BASE_URL=http://ollama:11434/v1`、
`EMBEDDING_MODEL=bge-m3`、`EMBEDDING_API_KEY=ollama`（占位）。
注意：切换 embedding 模型后需全量重嵌入（`app/management/reprocess_documents.py`）；
rerank 精排若指向外部服务，请单独配置 `RAG_RERANK_BASE_URL` / `RAG_RERANK_API_KEY`。

---

## 文档

- [ARCHITECTURE.md](./docs/ARCHITECTURE.md) - 系统架构与数据库设计
- [DEVELOPMENT.md](./docs/DEVELOPMENT.md) - 开发规范与流程
- [IMPLEMENTATION.md](./docs/IMPLEMENTATION.md) - 分阶段实现计划

---

## 项目结构

```
.
├── app/                  # FastAPI 应用代码
├── alembic/              # 数据库迁移
├── nginx/                # Nginx 配置
├── scripts/              # 工具脚本
├── tests/                # 测试代码
├── docs/                 # 项目文档
├── uploads/              # 上传文件存储
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
└── requirements-dev.txt
```

---

## 许可证

MIT

---

## Deployment safeguards

- Keep `APP_ENV=development` and `COOKIE_SECURE=false` only for local HTTP work.
  Set `APP_ENV=production`, strong `SECRET_KEY` / `JWT_SECRET`, and
  `COOKIE_SECURE=true` before an HTTPS deployment.
- The health endpoints are `/health/live` (process liveness) and
  `/health/ready` (PostgreSQL and Redis readiness). `/health` remains a liveness
  alias for compatibility.
- PostgreSQL, Redis, the direct application port, and SearXNG bind to localhost;
  route external traffic through Nginx. Celery Beat runs alongside the worker to
  execute configured periodic tasks.
