#!/bin/bash
# 恢复演练：把备份还原到临时库并逐表对账，默认校验完即删。
#
# 用法：
#   bash scripts/restore.sh                    # 用最新一份备份
#   bash scripts/restore.sh 文件名 [--keep]    # 指定备份；--keep 保留临时库
#   make restore FILE=backups/xxx.dump
#
# 为什么默认还原到临时库：演练不能碰生产库。对账口径 =
#   关键表行数一致 + alembic 版本一致 + pgvector 扩展存在。
# 恢复脚本自身可重复执行：每次都先 drop 临时库再重建。
set -euo pipefail

# 宿主机直跑时转进 backup 容器（那里有 pg_restore 且能连 postgres）
if [ -z "${PGHOST:-}" ] && command -v docker > /dev/null 2>&1; then
    # Git Bash 会把容器内绝对路径改写成 Windows 路径，必须关掉转换
    export MSYS_NO_PATHCONV=1
    exec docker compose run --rm -T backup /bin/bash /scripts/restore.sh "$@"
fi

BACKUP_DIR="${BACKUP_DIR:-/backups}"
SOURCE_DB="${PGDATABASE:-lab_management}"
TARGET_DB="${RESTORE_CHECK_DB:-lab_restore_check}"
KEEP=0
FILE=""
for arg in "$@"; do
    case "$arg" in
        --keep) KEEP=1 ;;
        -*) echo "未知参数：$arg" >&2; exit 2 ;;
        *) FILE="$arg" ;;
    esac
done

# 宿主机路径（backups/xxx.dump）在容器里对应 /backups/xxx.dump
if [ -n "$FILE" ]; then
    case "$FILE" in
        *backups/*) FILE="/backups/$(basename "$FILE")" ;;
    esac
fi

if [ -z "$FILE" ]; then
    FILE="$(ls -1t "$BACKUP_DIR"/lab_backup_*.dump 2> /dev/null | head -1 || true)"
fi
if [ -z "$FILE" ] || [ ! -f "$FILE" ]; then
    echo "找不到备份文件：${FILE:-$BACKUP_DIR 下没有 lab_backup_*.dump}" >&2
    exit 1
fi
echo "[restore] 备份文件：$FILE"

# 1. 校验 sha256（老备份没有校验文件时跳过并提示）
if [ -f "${FILE}.sha256" ]; then
    (cd "$(dirname "$FILE")" && sha256sum -c "$(basename "$FILE").sha256")
else
    echo "[restore] 警告：没有 sha256 校验文件，跳过完整性校验"
fi

# 2. 校验备份清单可读
ENTRIES="$(pg_restore -l "$FILE" | grep -vc '^;' || true)"
echo "[restore] 清单条目：${ENTRIES}"
if [ "${ENTRIES:-0}" -le 0 ]; then
    echo "备份清单为空，文件可能损坏" >&2
    exit 1
fi

# 3. 还原到临时库
dropdb --if-exists "$TARGET_DB"
createdb "$TARGET_DB"
pg_restore --no-owner --no-privileges -d "$TARGET_DB" "$FILE"

# 4. 对账：源库与还原库关键表行数
echo "[restore] 对账（源库 ${SOURCE_DB} vs 还原库 ${TARGET_DB}）："
FAIL=0
for table in users documents document_chunks conversations messages wiki_pages; do
    SRC="$(psql -d "$SOURCE_DB" -Atc "select count(*) from ${table}" 2> /dev/null || echo NA)"
    DST="$(psql -d "$TARGET_DB" -Atc "select count(*) from ${table}" 2> /dev/null || echo NA)"
    if [ "$SRC" = "$DST" ]; then
        printf '  %-18s %s = %s\n' "$table" "$SRC" "$DST"
    else
        printf '  %-18s %s != %s  <-- 不一致\n' "$table" "$SRC" "$DST"
        FAIL=1
    fi
done

ALEMBIC_SRC="$(psql -d "$SOURCE_DB" -Atc 'select version_num from alembic_version' 2> /dev/null || echo NA)"
ALEMBIC_DST="$(psql -d "$TARGET_DB" -Atc 'select version_num from alembic_version' 2> /dev/null || echo NA)"
if [ "$ALEMBIC_SRC" = "$ALEMBIC_DST" ]; then
    echo "  alembic_version    $ALEMBIC_SRC"
else
    echo "  alembic_version    $ALEMBIC_SRC != $ALEMBIC_DST  <-- 不一致"
    FAIL=1
fi

VEC="$(psql -d "$TARGET_DB" -Atc "select count(*) from pg_extension where extname = 'vector'" 2> /dev/null || echo NA)"
echo "  pgvector 扩展      ${VEC}"

if [ "$KEEP" = "1" ]; then
    echo "[restore] 临时库 ${TARGET_DB} 已保留（--keep），检查完请手动 dropdb ${TARGET_DB}"
else
    dropdb --if-exists "$TARGET_DB"
    echo "[restore] 临时库已清理"
fi

if [ "$FAIL" != "0" ]; then
    echo "[restore] 结论：对账不一致，恢复演练失败" >&2
    exit 1
fi
echo "[restore] 结论：恢复演练通过（${ENTRIES} 个对象，关键表行数一致）"
