#!/usr/bin/env bash
# 一条命令构建 native/flv_probe 的 zc_pipe 与 zc_flv（产物不进 git）。
# 用法：tools/build_native.sh [--clean]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROBE="$ROOT/native/flv_probe"
CLEAN=0

usage() {
    cat <<'EOF'
用法：tools/build_native.sh [--clean]

  --clean     先删除旧产物（flv_io.o、zc_pipe、zc_flv）再重新构建
  -h, --help  显示本帮助

产物：native/flv_probe/zc_pipe、native/flv_probe/zc_flv
依赖：macOS + Xcode Command Line Tools（cc/swiftc）、pkg-config 与 ffmpeg
      （pkg-config 能查到 libavformat/libavcodec/libavutil）、Python av 模块。
退出码：0 成功；2 依赖或环境缺失；1 构建失败。
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --clean) CLEAN=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "未知参数：$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

fail_dep() {
    echo "依赖缺失：$*" >&2
    exit 2
}

[ "$(uname -s)" = "Darwin" ] || fail_dep "需要在 macOS 上构建（依赖 VideoToolbox/CoreMedia/CoreVideo/Metal 框架）"
command -v cc >/dev/null 2>&1 || fail_dep "找不到 cc：请安装 Xcode Command Line Tools（xcode-select --install）"
command -v swiftc >/dev/null 2>&1 || fail_dep "找不到 swiftc：请安装 Xcode Command Line Tools（xcode-select --install）"
command -v pkg-config >/dev/null 2>&1 || fail_dep "找不到 pkg-config：请先 brew install pkg-config ffmpeg"
command -v ffmpeg >/dev/null 2>&1 || fail_dep "找不到 ffmpeg：请先 brew install ffmpeg"
if ! pkg-config --exists libavformat libavcodec libavutil 2>/dev/null; then
    fail_dep "pkg-config 找不到 libavformat/libavcodec/libavutil：请先 brew install ffmpeg，并确认 PKG_CONFIG_PATH"
fi

PY="$ROOT/.venv/bin/python"
if [ ! -x "$PY" ]; then
    PY="$(command -v python3 || true)"
fi
[ -n "$PY" ] || fail_dep "找不到 python3：请准备仓库 .venv（.venv/bin/python -m pip install -r requirements.txt）"
"$PY" -c "import av" >/dev/null 2>&1 || fail_dep "Python 缺少 av 模块（PyAV）：请运行 $PY -m pip install -r requirements.txt"

echo "== 工具链 =="
echo "macOS $(sw_vers -productVersion) ($(uname -m))"
echo "$(swiftc --version 2>&1 | sed -n '1p')"
echo "$(ffmpeg -version 2>&1 | sed -n '1p')"
echo "pkg-config $(pkg-config --version) (libavformat $(pkg-config --modversion libavformat), libavcodec $(pkg-config --modversion libavcodec), libavutil $(pkg-config --modversion libavutil))"
echo "$(cc --version 2>&1 | sed -n '1p')"
"$PY" -c 'import sys, av; print(f"python {sys.version.split()[0]} ({sys.executable}), av {av.__version__}")'

if [ "$CLEAN" = 1 ]; then
    echo "== 清理旧产物 =="
    rm -f "$PROBE/flv_io.o" "$PROBE/zc_pipe" "$PROBE/zc_flv"
    echo "已删除 native/flv_probe/{flv_io.o,zc_pipe,zc_flv}"
fi

cd "$PROBE"
TMP_PREFIX="$PROBE/.build-tmp.$$"
trap 'rm -f "${TMP_PREFIX}".*' EXIT

PKG_CFLAGS="$(pkg-config --cflags libavformat libavcodec libavutil)"
PKG_LIBS="$(pkg-config --libs libavformat libavcodec libavutil)"
FRAMEWORKS="-framework VideoToolbox -framework CoreMedia -framework CoreVideo -framework Metal"

echo "== 构建 =="
echo "cc -O2 -c flv_io.c -o flv_io.o"
if ! cc -O2 -c flv_io.c -o "${TMP_PREFIX}.flv_io.o" $PKG_CFLAGS; then
    echo "构建失败：cc 编译 flv_io.c 失败" >&2
    exit 1
fi

echo "swiftc -swift-version 5 -O ... -o zc_pipe"
if ! swiftc -swift-version 5 -O -import-objc-header flv_io.h \
    zc_pipe.swift "${TMP_PREFIX}.flv_io.o" \
    $PKG_LIBS $FRAMEWORKS \
    -o "${TMP_PREFIX}.zc_pipe"; then
    echo "构建失败：swiftc 构建 zc_pipe 失败" >&2
    exit 1
fi

echo "swiftc -swift-version 5 -O ... -o zc_flv"
if ! swiftc -swift-version 5 -O -import-objc-header flv_io.h \
    zc_flv.swift "${TMP_PREFIX}.flv_io.o" \
    $PKG_LIBS $FRAMEWORKS \
    -o "${TMP_PREFIX}.zc_flv"; then
    echo "构建失败：swiftc 构建 zc_flv 失败" >&2
    exit 1
fi

mv -f "${TMP_PREFIX}.flv_io.o" "$PROBE/flv_io.o"
mv -f "${TMP_PREFIX}.zc_pipe" "$PROBE/zc_pipe"
mv -f "${TMP_PREFIX}.zc_flv" "$PROBE/zc_flv"

for bin in zc_pipe zc_flv; do
    [ -x "$PROBE/$bin" ] || { echo "构建失败：未生成可执行文件 $PROBE/$bin" >&2; exit 1; }
done

echo "构建完成："
ls -lh "$PROBE/zc_pipe" "$PROBE/zc_flv" | sed 's/^/  /'
