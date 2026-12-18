#!/usr/bin/env bash
# 构建带 ThreadSanitizer 的 zc_pipe（native/flv_probe/zc_pipe_tsan），
# 再用一段 60fps 源跑一遍端到端，断言 stderr 里没有 TSan 报告。
#
# 为什么要有这条：inFlight 在 VideoToolbox 编码回调线程 remove、主线程 append，
# 这类竞争 Python 测试摸不到，只能靠 TSan 在真实 60fps 负载下看。构建产物
# zc_pipe_tsan 和 flv_io_tsan.o 都在 native/flv_probe/.gitignore 里，不进 git。
#
# 用法：tools/build_zc_pipe_tsan.sh [--keep]
#   --keep  保留临时目录（里面有 60fps 源和 tsan.log）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROBE="$ROOT/native/flv_probe"
KEEP=0
if [ "${1:-}" = "--keep" ]; then
    KEEP=1
fi

PY="$ROOT/.venv/bin/python"
if [ ! -x "$PY" ]; then
    PY="$(command -v python3 || true)"
fi
[ -n "$PY" ] || { echo "找不到 python3" >&2; exit 2; }
command -v ffmpeg >/dev/null 2>&1 || { echo "需要 ffmpeg（brew install ffmpeg）" >&2; exit 2; }
command -v swiftc >/dev/null 2>&1 || { echo "需要 swiftc（Xcode Command Line Tools）" >&2; exit 2; }
pkg-config --exists libavformat libavcodec libavutil 2>/dev/null || {
    echo "需要 pkg-config 能找到 libavformat/libavcodec/libavutil（brew install ffmpeg）" >&2
    exit 2
}
"$PY" -c "import av" >/dev/null 2>&1 || { echo "需要 python av 模块（PyAV，见 requirements.txt）" >&2; exit 2; }

TMP="$(mktemp -d "${TMPDIR:-/tmp}/zc-tsan.XXXXXX")"
cleanup() {
    if [ "$KEEP" = "1" ]; then
        echo "保留临时目录：$TMP"
    else
        rm -rf "$TMP"
    fi
}
trap cleanup EXIT

cd "$PROBE"
echo "构建 $PROBE/zc_pipe_tsan"
cc -O1 -g -c flv_io.c -o flv_io_tsan.o $(pkg-config --cflags libavformat libavcodec libavutil)
swiftc -swift-version 5 -O -sanitize=thread -import-objc-header flv_io.h \
    zc_pipe.swift flv_io_tsan.o \
    $(pkg-config --libs libavformat libavcodec libavutil) \
    -framework VideoToolbox -framework CoreMedia -framework CoreVideo -framework Metal \
    -o zc_pipe_tsan

echo "生成 60fps 源：$TMP/src60.flv"
ffmpeg -v error -f lavfi -i "testsrc2=size=320x240:rate=60" -t 10 \
    -c:v libx264 -preset ultrafast -bf 2 -g 60 -pix_fmt yuv420p \
    -f flv -y "$TMP/src60.flv"

cat > "$TMP/drive.py" <<'PY'
"""把一段 FLV 按 zc_pipe 的 stdin 协议喂进去，只留 stderr 供 TSan 检查。"""
import os
import struct
import subprocess
import sys
import threading

binary, source, log_path = sys.argv[1:4]

import av

packets = []
with av.open(source) as container:
    stream = container.streams.video[0]
    vex = bytes(stream.codec_context.extradata)
    for packet in container.demux(stream):
        if packet.dts is None or packet.pts is None:
            continue
        packets.append((bytes(packet), int(packet.pts * packet.time_base * 1000),
                        bool(packet.is_keyframe)))

config = bytes([1]) + struct.pack("<IIIIIII", 320, 240, 60, 500_000,
                                  len(vex), 0, 60) + vex
base = packets[0][1]
chunks = [config]
for data, pts, key in packets:
    chunks.append(bytes([2]) + struct.pack("<qII", pts - base, len(data),
                                           1 if key else 0) + data)
chunks.append(bytes([6]))

env = dict(os.environ)
env.setdefault("TSAN_OPTIONS", "halt_on_error=0 report_thread_leaks=0")
proc = subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE, bufsize=0, env=env)


def feed():
    try:
        for chunk in chunks:
            proc.stdin.write(chunk)
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        pass


thread = threading.Thread(target=feed, daemon=True)
thread.start()
err = proc.stderr.read()
proc.wait(timeout=240)
thread.join(10)
with open(log_path, "wb") as handle:
    handle.write(err)

stderr = err.decode("utf-8", "replace")
print(stderr.strip().splitlines()[-1] if stderr.strip() else "(stderr 为空)")
if proc.returncode != 0:
    print(f"zc_pipe_tsan 退出码 {proc.returncode}（期望 0）", file=sys.stderr)
    sys.exit(1)
if "ThreadSanitizer" in stderr:
    sys.exit(2)
PY

echo "跑 60fps 源（600 帧）"
rc=0
TSAN_OPTIONS="${TSAN_OPTIONS:-halt_on_error=0 report_thread_leaks=0}" \
    "$PY" "$TMP/drive.py" "$PROBE/zc_pipe_tsan" "$TMP/src60.flv" "$TMP/tsan.log" || rc=$?

if [ "$rc" = "2" ] || grep -q "ThreadSanitizer" "$TMP/tsan.log" 2>/dev/null; then
    echo "发现 TSan 报告：" >&2
    sed -n '1,120p' "$TMP/tsan.log" >&2
    exit 1
fi
if [ "$rc" != "0" ]; then
    echo "zc_pipe_tsan 运行失败（rc=$rc），日志：$TMP/tsan.log" >&2
    sed -n '1,120p' "$TMP/tsan.log" >&2 2>/dev/null || true
    exit 1
fi
echo "TSan 无报告：$PROBE/zc_pipe_tsan"
