# Docker 镜像打包与 ACR 部署方案

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将 Docker 镜像构建从服务器本地 build 改为本地构建 + 推送阿里云 ACR + 服务器拉取运行，实现构建与运行分离。

**Architecture:**
- **镜像仓库**：阿里云 ACR 个人版（免费），命名空间 `lab420`，仓库名 `lab-management`
- **构建**：本地 Windows Docker 构建 app 镜像（2.59GB），打 `latest` 和 `git-commit` 双标签
- **部署**：服务器 `docker compose pull` 拉取镜像后启动，无需本地 build
- **三个服务 (app/celery-worker/celery-beat) 共用同一镜像**，通过不同 `command` 区分

**Tech Stack:** Docker CLI, Alibaba Cloud ACR, docker-compose

## Global Constraints

- ACR 仓库名 `lab-management`，命名空间 `lab420`（需用户在阿里云控制台手动创建）
- 镜像标签：`latest`（当前版本）+ `git-<short-hash>`（可回滚）
- `docker-compose.production.yml` 中 app/celery-worker/celery-beat 改为 `image:` 拉取，移除 `build: .`
- 构建脚本为 PowerShell `.ps1`，兼容本地 Windows 环境
- 不修改开发环境 `docker-compose.yml`

---

### Task 1: 创建 ACR 命名空间和仓库（手动操作）

**Files:**
- 无代码变更（阿里云控制台操作）

**操作步骤（用户在浏览器完成）：**

- [ ] **Step 1: 登录阿里云容器镜像服务控制台**

打开 https://cr.console.aliyun.com/ → 选择个人版 → 输入密码开通服务

- [ ] **Step 2: 创建命名空间**

左侧菜单 → 命名空间 → 创建命名空间 → 名称填 `lab420` → 自动创建仓库设为 false → 确定

- [ ] **Step 3: 创建镜像仓库**

左侧菜单 → 镜像仓库 → 创建镜像仓库 → 命名空间选 `lab420` → 仓库名填 `lab-management` → 仓库类型选「私有」→ 代码源选「本地仓库」→ 创建

- [ ] **Step 4: 获取 Docker 登录密码**

左侧菜单 → 实例列表 → 个人版 → 查看「设置固定密码」→ 设置一个密码并记录下来

- [ ] **Step 5: 确认仓库地址**

仓库地址格式为：`registry.cn-hangzhou.aliyuncs.com/lab420/lab-management`
（如果你的 ACR 实例在别的区域，地址会不同，以控制台显示的为准）

---

### Task 2: 创建本地构建脚本

**Files:**
- Create: `scripts/build.ps1`

**Interfaces:**
- Consumes: 无
- Produces: `scripts/build.ps1` — 在本地构建 Docker 镜像并打标签

- [ ] **Step 1: 编写构建脚本**

```powershell
# scripts/build.ps1
# 本地构建实验室管理系统 Docker 镜像
# 用法: .\scripts\build.ps1

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..

$REGISTRY = "registry.cn-hangzhou.aliyuncs.com"
$NAMESPACE = "lab420"
$REPO     = "lab-management"
$TAG      = git rev-parse --short HEAD

$IMAGE = "${REGISTRY}/${NAMESPACE}/${REPO}"

Write-Host "=== 构建镜像: ${IMAGE} ===" -ForegroundColor Cyan

docker build -t "${IMAGE}:latest" -t "${IMAGE}:git-${TAG}" .

Write-Host "=== 构建完成 ===" -ForegroundColor Green
docker images "${IMAGE}" --format "table {{.Repository}}\t{{.Tag}}\t{{.Size}}"
```

- [ ] **Step 2: 验证脚本语法**

Run: `powershell -NoProfile -Command "Get-Content scripts/build.ps1"`
Expected: 脚本内容无语法错误（无需实际构建）

---

### Task 3: 创建本地推送脚本

**Files:**
- Create: `scripts/push.ps1`

**Interfaces:**
- Consumes: `scripts/build.ps1` 构建出的镜像
- Produces: `scripts/push.ps1` — 登录 ACR 并推送镜像

- [ ] **Step 1: 编写推送脚本**

```powershell
# scripts/push.ps1
# 推送镜像到阿里云 ACR
# 用法: .\scripts\push.ps1
# 首次使用需设置环境变量: $env:ACR_PASSWORD = "你的密码"

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..

$REGISTRY = "registry.cn-hangzhou.aliyuncs.com"
$NAMESPACE = "lab420"
$REPO     = "lab-management"
$TAG      = git rev-parse --short HEAD

$IMAGE = "${REGISTRY}/${NAMESPACE}/${REPO}"

if (-not $env:ACR_PASSWORD) {
    Write-Host "错误: 请先设置环境变量 ACR_PASSWORD" -ForegroundColor Red
    Write-Host "  `$env:ACR_PASSWORD = '你的ACR固定密码'" -ForegroundColor Yellow
    exit 1
}

Write-Host "=== 登录 ACR ===" -ForegroundColor Cyan
echo $env:ACR_PASSWORD | docker login --username=lab420@aliyun.com --password-stdin "${REGISTRY}"

Write-Host "=== 推送镜像 ===" -ForegroundColor Cyan
docker push "${IMAGE}:latest"
docker push "${IMAGE}:git-${TAG}"

Write-Host "=== 推送完成 ===" -ForegroundColor Green
Write-Host "  ${IMAGE}:latest" -ForegroundColor White
Write-Host "  ${IMAGE}:git-${TAG}" -ForegroundColor White
```

- [ ] **Step 2: 验证脚本语法**

Run: `powershell -NoProfile -Command "Get-Content scripts/push.ps1"`
Expected: 脚本内容无语法错误

---

### Task 4: 修改 docker-compose.production.yml 为拉取镜像模式

**Files:**
- Modify: `docker-compose.production.yml`

**Interfaces:**
- Consumes: ACR 镜像仓库 `registry.cn-hangzhou.aliyuncs.com/lab420/lab-management`
- Produces: 更新后的 compose 文件，移除 `build:` 改为 `image:`

- [ ] **Step 1: 修改 docker-compose.production.yml**

将 app、celery-worker、celery-beat 三个服务的 `build: .` 改为 `image:` 拉取：

```yaml
services:
  caddy:
    image: caddy:2-alpine
    container_name: lab-caddy
    # ... 其余不变 ...

  app:
    image: ${IMAGE_REGISTRY:-registry.cn-hangzhou.aliyuncs.com}/lab420/lab-management:latest
    container_name: lab-app
    # ... env_file, volumes, depends_on, networks, restart 不变 ...
    command: ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
    # 移除 build: . 

  celery-worker:
    image: ${IMAGE_REGISTRY:-registry.cn-hangzhou.aliyuncs.com}/lab420/lab-management:latest
    container_name: lab-celery
    # ... env_file, volumes, depends_on, networks, restart 不变 ...
    command: ["celery", "-A", "app.tasks.celery_app", "worker", "--loglevel=info", "--concurrency=1"]
    # 移除 build: .

  celery-beat:
    image: ${IMAGE_REGISTRY:-registry.cn-hangzhou.aliyuncs.com}/lab420/lab-management:latest
    container_name: lab-celery-beat
    # ... env_file, volumes, depends_on, networks, restart 不变 ...
    command: ["celery", "-A", "app.tasks.celery_app", "beat", "--loglevel=info"]
    # 移除 build: .

  # postgres / redis / searxng 不变
```

实际修改要点：
- `app` 服务：删掉 `build: .`，加 `image: ${IMAGE_REGISTRY:-registry.cn-hangzhou.aliyuncs.com}/lab420/lab-management:latest`
- `celery-worker` 服务：删掉 `build: .`，加 `image: ${IMAGE_REGISTRY:-registry.cn-hangzhou.aliyuncs.com}/lab420/lab-management:latest`
- `celery-beat` 服务：删掉 `build: .`，加 `image: ${IMAGE_REGISTRY:-registry.cn-hangzhou.aliyuncs.com}/lab420/lab-management:latest`

- [ ] **Step 2: 检查 YAML 语法**

Run: `docker compose -f docker-compose.production.yml config --no-interpolate 2>&1 || true`
Expected: 能正常解析（但会因本地无 .env 而警告，可忽略）

---

### Task 5: 更新 .env.production.example 添加镜像仓库配置

**Files:**
- Modify: `.env.production.example`

- [ ] **Step 1: 添加镜像仓库变量**

在 `DOMAIN` 行后添加：

```bash
# ---------- 镜像仓库 ----------
# 阿里云 ACR 地址，可根据实际区域修改
IMAGE_REGISTRY=registry.cn-hangzhou.aliyuncs.com
```

- [ ] **Step 2: 验证文件格式**

Run: `powershell -NoProfile -Command "Get-Content .env.production.example | Select-String IMAGE_REGISTRY"`
Expected: 显示新增行

---

### Task 6: 创建服务器端部署脚本

**Files:**
- Create: `scripts/deploy.sh`

**Interfaces:**
- Consumes: ACR 镜像仓库、`docker-compose.production.yml`
- Produces: `scripts/deploy.sh` — 服务器上执行的一键部署脚本

- [ ] **Step 1: 编写部署脚本**

```bash
#!/bin/bash
# scripts/deploy.sh
# 服务器端部署脚本 — 拉取最新镜像并重启服务
# 用法: bash scripts/deploy.sh [版本标签，默认 latest]
set -euo pipefail

cd /opt/lab-management
TAG="${1:-latest}"

echo "=== 拉取镜像 ${TAG} ==="
docker compose -f docker-compose.production.yml pull

echo "=== 重启服务 ==="
docker compose -f docker-compose.production.yml up -d --remove-orphans

echo "=== 清理旧镜像 ==="
docker image prune -f

echo "=== 执行数据库迁移 ==="
docker compose -f docker-compose.production.yml exec app alembic upgrade head

echo "=== 部署完成 ==="
docker compose -f docker-compose.production.yml ps
```

- [ ] **Step 2: 确保脚本可执行**

注意：部署脚本运行在 Linux 服务器上，推送到服务器后需 `chmod +x`。

---

### Task 7: 本地试构建验证

**Files:**
- 无新文件

- [ ] **Step 1: 本地构建镜像**

Run: `powershell -NoProfile -Command ".\scripts\build.ps1"`
Expected: 构建成功，输出 `registry.cn-hangzhou.aliyuncs.com/lab420/lab-management:latest` 和 `git-xxxxxxx` 两个标签

- [ ] **Step 2: 确认镜像大小**

Run: `docker images registry.cn-hangzhou.aliyuncs.com/lab420/lab-management`
Expected: 显示镜像，大小约 2.6 GB

---

### Task 8: 推送镜像并服务器部署验证

**Files:**
- 无新文件

- [ ] **Step 1: 推送镜像到 ACR**

先设置密码环境变量：
```powershell
$env:ACR_PASSWORD = '<第1步获取的ACR固定密码>'
.\scripts\push.ps1
```

- [ ] **Step 2: 在服务器上配置 ACR 登录**

SSH 到服务器执行：
```bash
docker login --username=lab420@aliyun.com -p '<ACR密码>' registry.cn-hangzhou.aliyuncs.com
```

- [ ] **Step 3: 更新服务器上的 compose 文件和脚本**

先本地提交代码并推送到 GitHub，然后服务器 `git pull`（如果配了），或 scp 上传：
```powershell
scp -i "$env:USERPROFILE\.ssh\aliyun_420_ed25519" docker-compose.production.yml scripts/deploy.sh root@47.121.192.204:/opt/lab-management/
```

- [ ] **Step 4: 服务器拉取并启动**

SSH 到服务器执行：
```bash
chmod +x /opt/lab-management/scripts/deploy.sh
bash /opt/lab-management/scripts/deploy.sh
```

- [ ] **Step 5: 验证服务正常**

Run: `ssh aliyun-420 "docker compose -f /opt/lab-management/docker-compose.production.yml ps"`
Expected: 所有 7 个容器 Up 且 healthy

- [ ] **Step 6: 验证数据库正常**

Run: `ssh aliyun-420 "docker compose -f /opt/lab-management/docker-compose.production.yml exec app alembic current"`
Expected: `c6d8e0f2a4b6 (head)`

- [ ] **Step 7: 验证网站可访问**

Run: `curl -s -o /dev/null -w '%{http_code}' https://313070.xyz`
Expected: `200`

---

## 完成后的日常流程

每次发布新版本只需要：

```powershell
# 在本地（你的电脑）
.\scripts\build.ps1         # 构建镜像
.\scripts\push.ps1          # 推送到 ACR

# 在服务器
bash /opt/lab-management/scripts/deploy.sh   # 拉取 + 重启
```

不再需要在 1.6G 内存的小服务器上编译 2.6GB 的镜像。
