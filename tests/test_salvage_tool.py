"""tools/salvage.py 要处理当前顶层的 .flv.broken。"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _flv(timestamps):
    body = b"V" * 7
    out = bytearray(b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00")
    for ts in timestamps:
        out += (bytes([9]) + len(body).to_bytes(3, "big")
                + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts >> 24) & 0xFF])
                + b"\x00\x00\x00" + body
                + (11 + len(body)).to_bytes(4, "big"))
    return bytes(out)


def test_salvage_tool_finds_nested_broken_file(tmp_path):
    nested = tmp_path / "old" / "captures"
    nested.mkdir(parents=True)
    broken = nested / "测试主播_10001_2026-12-15T20_00_00.flv.broken"
    broken.write_bytes(_flv([0, 1000, 2000]))
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "salvage.py"), str(tmp_path)],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "测试主播_10001_2026-12-15T20_00_00.flv").exists()
