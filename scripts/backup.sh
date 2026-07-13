#!/bin/bash
# 数据库备份脚本

set -e

BACKUP_DIR="./backups"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
DB_PASSWORD=$(grep DB_PASSWORD .env | cut -d '=' -f2)

mkdir -p "$BACKUP_DIR"

docker compose exec -T postgres pg_dump -U lab lab_management > "$BACKUP_DIR/lab_backup_$TIMESTAMP.sql"

# 保留最近 7 天的备份
find "$BACKUP_DIR" -name "lab_backup_*.sql" -mtime +7 -delete

echo "Backup saved: $BACKUP_DIR/lab_backup_$TIMESTAMP.sql"
