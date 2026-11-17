#!/bin/bash
# 一键全量检查（等价 CI）：ruff + 前端 JS 语法 + 全量 pytest。
# 提交前的快检查走 pre-commit（只跑 ruff）；这里是要跑几分钟的完整门禁。
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== 1/3 ruff =="
bash scripts/lint.sh check app tests

echo "== 2/3 前端 JS 语法 =="
bash scripts/check_js.sh

echo "== 3/3 pytest 全量 =="
bash scripts/pytest.sh -q

echo "[check] 全部通过"
