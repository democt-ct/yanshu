#!/bin/bash
# 备份守护：容器启动先备份一次，之后每 BACKUP_INTERVAL_SECONDS 备份一次（默认 24h）。
#
# 为什么不用 cron：postgres 官方镜像不带 cron，而自定义镜像只为定时任务不值当；
# 这个循环没有额外依赖，单实例下足够。间隔从启动时刻算起，不追求整点对齐。
set -uo pipefail

INTERVAL="${BACKUP_INTERVAL_SECONDS:-86400}"
RETENTION="${BACKUP_RETENTION_DAYS:-14}"

echo "[backup] 守护启动：间隔 ${INTERVAL}s，保留 ${RETENTION} 天，目录 ${BACKUP_DIR:-/backups}"

while true; do
    if /bin/bash /scripts/backup.sh; then
        NEXT="$(date -u -d "+${INTERVAL} seconds" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo "${INTERVAL}s 后")"
        echo "[backup] 本轮成功，下次约 ${NEXT}"
    else
        echo "[backup] 本轮失败，${INTERVAL}s 后重试" >&2
    fi
    sleep "$INTERVAL"
done
