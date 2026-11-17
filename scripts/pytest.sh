#!/bin/bash
# pytest 统一入口：优先复用运行中的 app 容器，栈没起时临时起一次性容器。
# 用法：bash scripts/pytest.sh -q tests/test_chat.py
set -euo pipefail
cd "$(dirname "$0")/.."

if docker compose ps --status running --services 2> /dev/null | grep -qx app; then
    exec docker compose exec -T app python -m pytest "$@"
fi

echo "[pytest] app 容器未运行，改用一次性容器" >&2
exec docker compose run --rm --no-deps -T app python -m pytest "$@"
