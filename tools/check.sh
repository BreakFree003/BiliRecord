#!/usr/bin/env bash
# 本地验收入口：compileall + ruff + pytest，可选严格状态机与原生检查。
# 用法：tools/check.sh [--fast] [--strict] [--native]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
FAST=0
STRICT=0
NATIVE=0

usage() {
    cat <<'EOF'
用法：tools/check.sh [--fast] [--strict] [--native]

  （无参数）   compileall + ruff check + 全量 pytest tests -q
  --fast       只跑 compileall + ruff check，不跑 pytest
  --strict     本次验收再追加 BILIREC_STATE_STRICT=1 的状态机/工作流测试
  --native     本次验收再调用 tools/check_native.sh 做原生构建与测试
  -h, --help   显示本帮助

  --fast 与 --strict/--native 可组合：--fast 只跳过默认的全量 pytest。
  退出码：0 全部通过（--native 脚本不存在时中文提示并跳过）；非 0 为对应步骤失败。
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --fast) FAST=1 ;;
        --strict) STRICT=1 ;;
        --native) NATIVE=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "未知参数：$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

PY="$ROOT/.venv/bin/python"
RUFF="$ROOT/.venv/bin/ruff"
if [ ! -x "$PY" ]; then
    echo "缺少虚拟环境：$PY 不存在，请先创建 .venv 并安装 requirements-dev.txt" >&2
    exit 2
fi
if [ ! -x "$RUFF" ]; then
    echo "缺少 ruff：$RUFF 不存在，请运行 $PY -m pip install -r requirements-dev.txt" >&2
    exit 2
fi

cd "$ROOT"

echo "== compileall =="
"$PY" -m compileall -q bilirec tests tools

echo "== ruff =="
"$RUFF" check bilirec tests tools

if [ "$FAST" = 0 ]; then
    echo "== pytest =="
    "$PY" -m pytest tests -q
fi

if [ "$STRICT" = 1 ]; then
    echo "== strict =="
    BILIREC_STATE_STRICT=1 "$PY" -m pytest \
        tests/test_scan_e2e.py \
        tests/test_workflow.py \
        tests/test_workflow_publish.py \
        tests/test_workflow_resume.py \
        tests/post/test_state.py \
        tests/post/test_publish.py -q
fi

if [ "$NATIVE" = 1 ]; then
    echo "== native =="
    if [ -f "$ROOT/tools/check_native.sh" ]; then
        bash "$ROOT/tools/check_native.sh"
    else
        echo "未找到 tools/check_native.sh，跳过原生检查"
    fi
fi
