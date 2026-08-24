# ---------- Build Stage ----------
FROM python:3.12-slim AS builder

WORKDIR /app

RUN sed -i 's|deb.debian.org/debian|mirrors.aliyun.com/debian|g; s|security.debian.org/debian-security|mirrors.aliyun.com/debian-security|g' /etc/apt/sources.list.d/debian.sources

# Install system dependencies needed by compiled Python packages.
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies.
COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir --user -i https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com -r requirements.txt -r requirements-dev.txt

# ---------- Runtime Stage ----------
FROM python:3.12-slim

WORKDIR /app

RUN sed -i 's|deb.debian.org/debian|mirrors.aliyun.com/debian|g; s|security.debian.org/debian-security|mirrors.aliyun.com/debian-security|g' /etc/apt/sources.list.d/debian.sources

# Install runtime system libraries.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy installed Python packages from the builder stage.
COPY --from=builder /root/.local /root/.local
ENV PATH=/root/.local/bin:$PATH

# Playwright is an optional academic-search enrichment source. Install only
# Chromium and its runtime dependencies; application code soft-degrades if it
# is disabled or unavailable.
# 国内网络下 playwright 官方 CDN 不可达，走 npmmirror 镜像（与 apt/pip 阿里云镜像一致）
ENV PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright
RUN playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/*

# Copy application code.
COPY . .

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
