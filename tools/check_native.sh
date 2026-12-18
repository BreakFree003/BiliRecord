#!/usr/bin/env bash
# 构建原生二进制并跑原生协议/端到端测试；--tsan 追加 ThreadSanitizer 验收。
# 用法：tools/check_native.sh [--tsan]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WITH_TSAN=0
TSAN_LOG=""

usage() {
    cat <<'EOF'
用法：tools/check_native.sh [--tsan]

  --tsan      测试通过后再跑 tools/build_zc_pipe_tsan.sh，确认无 ThreadSanitizer 报告
  -h, --help  显示本帮助

步骤：tools/build_native.sh -> pytest tests/test_native_protocol.py tests/test_native_e2e.py
      ->（--tsan）tools/build_zc_pipe_tsan.sh
退出码：0 全部通过；1 构建失败；2 依赖或环境缺失；3 pytest 失败；4 TSan 验收失败。
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --tsan) WITH_TSAN=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "未知参数：$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

cleanup() {
    if [ -n "$TSAN_LOG" ]; then
        rm -f "$TSAN_LOG"
    fi
}
trap cleanup EXIT

PY="$ROOT/.venv/bin/python"
if [ ! -x "$PY" ]; then
    PY="$(command -v python3 || true)"
fi
[ -n "$PY" ] || { echo "依赖缺失：找不到 python3：请准备仓库 .venv" >&2; exit 2; }
for mod in pytest av numpy; do
    if ! "$PY" -c "import $mod" >/dev/null 2>&1; then
        echo "依赖缺失：$PY 缺少 $mod 模块（在仓库根目录运行 .venv/bin/python -m pip install -r requirements.txt，并安装 pytest）" >&2
        exit 2
    fi
done

echo "== 1/3 构建原生二进制 =="
rc=0
"$ROOT/tools/build_native.sh" || rc=$?
if [ "$rc" != 0 ]; then
    echo "check_native 失败：构建原生二进制失败（build_native.sh rc=${rc}）" >&2
    exit "$rc"
fi

echo "== 2/3 原生测试 =="
cd "$ROOT"
rc=0
"$PY" -m pytest tests/test_native_protocol.py tests/test_native_e2e.py -q || rc=$?
if [ "$rc" != 0 ]; then
    echo "check_native 失败：原生测试未通过（pytest rc=${rc}）" >&2
    exit 3
fi

if [ "$WITH_TSAN" = 1 ]; then
    echo "== 3/3 ThreadSanitizer 验收 =="
    TSAN_LOG="$(mktemp "${TMPDIR:-/tmp}/bilirec-native-tsan.XXXXXX")"
    set +e
    "$ROOT/tools/build_zc_pipe_tsan.sh" 2>&1 | tee "$TSAN_LOG"
    rc=${PIPESTATUS[0]}
    set -e
    if [ "$rc" != 0 ]; then
        echo "check_native 失败：TSan 验收失败（build_zc_pipe_tsan.sh rc=${rc}）" >&2
        exit 4
    fi
    if grep -q "ThreadSanitizer" "$TSAN_LOG"; then
        echo "check_native 失败：TSan 输出出现 ThreadSanitizer 报告" >&2
        grep -n "ThreadSanitizer" "$TSAN_LOG" | sed -n '1,20p' >&2
        exit 4
    fi
    if ! grep -q "TSan 无报告" "$TSAN_LOG"; then
        echo "check_native 失败：build_zc_pipe_tsan.sh 未给出「TSan 无报告」确认" >&2
        exit 4
    fi
    echo "ThreadSanitizer 无报告"
fi

if [ "$WITH_TSAN" = 1 ]; then
    echo "check_native 通过：构建 + 原生测试 + TSan 验收"
else
    echo "check_native 通过：构建 + 原生测试"
fi
