"""根目录测试共用的 FLV 构造器和等待器。

放独立模块而不是 conftest，是因为这些要在多个测试模块里按名字导入；
`tests/post/_flv_bytes.py` 是同一套做法。只放「多个文件真的要用同一份」的东西，
不为共用而共用。
"""

import time


def flv_bytes(times, kind=9, body=b"\x17\x00" + b"\x00" * 4):
    """按 tag 时间戳（毫秒）构造结构合法的 FLV；kind 9=视频、8=音频、18=脚本。"""
    out = bytearray(b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00")
    for ts in times:
        tag = (bytes([kind]) + len(body).to_bytes(3, "big")
               + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts >> 24) & 0xFF])
               + b"\x00\x00\x00" + body)
        out += tag + len(tag).to_bytes(4, "big")
    return bytes(out)


def wait_until(condition, timeout=10.0, interval=0.02):
    """等条件成立；超时返回最后一次结果。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(interval)
    return condition()
