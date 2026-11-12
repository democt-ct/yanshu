#!/bin/bash
# 自动部署：GitHub main → 服务器（每 5 分钟 cron 触发，幂等）
# 规则：
#   1. 保留服务器本地 Caddyfile 改动（分享路由等）；
#   2. 先跑数据库迁移（一次性容器，用新代码），再重建应用容器；
#   3. 只在依赖/镜像定义变化时重建镜像（否则只重启，几秒完成）；
#   4. 全程写 /var/log/lab_autodeploy.log，失败不阻塞下次尝试。
set -u

cd /opt/lab-management || exit 1
LOG=/var/log/lab_autodeploy.log

# 日志超过 5MB 先截断，避免无限增长
if [ -f "$LOG" ] && [ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -gt 5242880 ]; then
  tail -n 500 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi

git fetch origin main -q 2>>"$LOG" || { echo "$(date '+%F %T') fetch failed" >> "$LOG"; exit 0; }

LOCAL=$(git rev-parse HEAD)
REMOTE=$(git rev-parse origin/main)
if [ "$LOCAL" = "$REMOTE" ]; then
  exit 0
fi

echo "$(date '+%F %T') deploy ${LOCAL:0:7} -> ${REMOTE:0:7}" >> "$LOG"
CHANGED=$(git diff --name-only "$LOCAL" "$REMOTE" 2>/dev/null)

# 1) 保留本地 Caddyfile 改动
cp Caddyfile /tmp/Caddyfile.deploy.bak 2>/dev/null
git reset --hard origin/main >> "$LOG" 2>&1
if [ -f /tmp/Caddyfile.deploy.bak ]; then
  cp /tmp/Caddyfile.deploy.bak Caddyfile
fi

# 2) 依赖/镜像定义变化时才重建（服务器构建慢，能省就省）
if echo "$CHANGED" | grep -qE '^(requirements\.txt|Dockerfile|pyproject\.toml|docker-compose\.yml|docker-compose\.override\.yml)$'; then
  echo "$(date '+%F %T') rebuilding app images" >> "$LOG"
  docker compose build app celery-worker celery-beat >> "$LOG" 2>&1
fi
if echo "$CHANGED" | grep -qE '^(sandbox/|docker-compose\.yml|docker-compose\.override\.yml)'; then
  echo "$(date '+%F %T') rebuilding sandbox image" >> "$LOG"
  docker compose build sandbox >> "$LOG" 2>&1
fi

# 3) 数据库迁移：一次性容器跑新代码，先于应用重启，避免新代码撞旧库结构
docker compose run --rm --no-deps -T app alembic upgrade head >> "$LOG" 2>&1

# 4) 重建应用容器（代码是挂载的，重建即加载新代码；不动 caddy/postgres/redis/searxng）
docker compose up -d --force-recreate --no-deps app celery-worker celery-beat >> "$LOG" 2>&1
docker compose up -d --no-deps sandbox >> "$LOG" 2>&1

echo "$(date '+%F %T') deploy done ${REMOTE:0:7}" >> "$LOG"
