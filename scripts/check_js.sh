#!/bin/bash
# 前端 JS 语法检查：node --check（没装 node 时跳过并提示，不算失败）。
set -euo pipefail
cd "$(dirname "$0")/.."

if ! command -v node > /dev/null 2>&1; then
    echo "[js-check] 未安装 node，跳过前端语法检查"
    exit 0
fi

FILES="$(find app/static/js -name '*.js' -not -path '*/vendor/*' | sort)"
if [ -z "$FILES" ]; then
    echo "[js-check] 没有找到待检查的 JS"
    exit 0
fi

FAILED=0
COUNT=0
while IFS= read -r f; do
    COUNT=$((COUNT + 1))
    if node --check "$f" > /dev/null 2>&1; then
        echo "  ok   $f"
    else
        echo "  FAIL $f" >&2
        node --check "$f" || true
        FAILED=1
    fi
done <<< "$FILES"

if [ "$FAILED" != "0" ]; then
    echo "[js-check] 存在语法错误" >&2
    exit 1
fi
echo "[js-check] 通过（${COUNT} 个文件）"
