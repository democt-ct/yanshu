# ---------- Build Stage ----------
FROM python:3.12-slim AS builder

WORKDIR /app

# 安装系统依赖（部分 Python 包需要编译）
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# 复制并安装 Python 依赖
COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir --user -r requirements.txt -r requirements-dev.txt

# ---------- Runtime Stage ----------
FROM python:3.12-slim

WORKDIR /app

# 安装运行时必要的系统库
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    curl \
    && rm -rf /var/lib/apt/lists/*

# 从构建阶段复制已安装的 Python 包
COPY --from=builder /root/.local /root/.local
ENV PATH=/root/.local/bin:$PATH

# Playwright is an optional academic-search enrichment source.  Install only
# Chromium and its runtime dependencies; application code soft-degrades if it
# is disabled or unavailable.
RUN playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/*

# 复制应用代码
COPY . .

# 暴露 FastAPI 默认端口
EXPOSE 8000

# 健康检查
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# 默认启动命令（生产使用 uvicorn）
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
