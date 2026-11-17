#!/bin/bash
# 单次数据库备份：custom 格式 + sha256 校验 + 保留期清理。
#
# 两种用法：
#   宿主机：bash scripts/backup.sh              （自动转进 backup 容器执行）
#   容器内：由 scripts/backup_loop.sh 调用      （PGHOST 等由 compose 注入）
#
# 环境变量：BACKUP_DIR（默认 /backups）、BACKUP_RETENTION_DAYS（默认 14）
set -euo pipefail

# 宿主机直跑时转进容器：pg_dump 版本必须与服务器一致，宿主机不一定装了客户端
if [ -z "${PGHOST:-}" ] && command -v docker > /dev/null 2>&1; then
    # Git Bash 会把容器内绝对路径改写成 Windows 路径，必须关掉转换
    export MSYS_NO_PATHCONV=1
    exec docker compose run --rm -T backup /bin/bash /scripts/backup.sh
fi

BACKUP_DIR="${BACKUP_DIR:-/backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
mkdir -p "$BACKUP_DIR"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$BACKUP_DIR/lab_backup_${TS}.dump"
TMP="${OUT}.part"
trap 'rm -f "$TMP"' EXIT

echo "[backup] 开始 $(date -u +%Y-%m-%dT%H:%M:%SZ) 库=${PGDATABASE:-lab_management}"
# -Fc：custom 格式，可用 pg_restore -l 校验清单、可选择性还原；-Z 6 兼顾体积与速度
pg_dump -Fc -Z 6 -f "$TMP"
# 能读出清单才算可用备份，避免"文件有了但其实是半截"
pg_restore -l "$TMP" > /dev/null
mv "$TMP" "$OUT"

(cd "$BACKUP_DIR" && sha256sum "$(basename "$OUT")" > "$(basename "$OUT").sha256")

# 保留期清理：.dump 与对应 .sha256 一起删
find "$BACKUP_DIR" -type f -name 'lab_backup_*.dump' -mtime +"$RETENTION_DAYS" -print -delete
find "$BACKUP_DIR" -type f -name 'lab_backup_*.dump.sha256' -mtime +"$RETENTION_DAYS" -print -delete

echo "[backup] 完成 $OUT ($(du -h "$OUT" | cut -f1))，保留 ${RETENTION_DAYS} 天"
