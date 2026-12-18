"""测试用的 FLV 字节构造器（供 `test_flv.py` 使用）。

只写 tag 头 + 占位 body，不产生可解码的流。放在独立的非 `test_*` 模块里，避免各
测试模块各自维护一份会漂移的构造逻辑。
"""

TAG_AUDIO, TAG_VIDEO, TAG_SCRIPT = 8, 9, 18


def tag(tag_type, ts_ms, body=b""):
    """单条 FLV tag：11B 头 + body + PreviousTagSize(4B)。"""
    return (
        bytes([tag_type])
        + len(body).to_bytes(3, "big")
        + (ts_ms & 0xFFFFFF).to_bytes(3, "big")
        + bytes([(ts_ms >> 24) & 0xFF])
        + b"\x00\x00\x00"
        + body
        + (11 + len(body)).to_bytes(4, "big")
    )


def flv(tags):
    """`tags` = [(type, ts_ms, body), ...] → 完整 FLV 字节。"""
    out = bytearray(b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00")
    for t, ts, body in tags:
        out += tag(t, ts, body)
    return bytes(out)


# 正常流：时间戳单调不减
CLEAN = [
    (TAG_SCRIPT, 0, b"onMetaData"),
    (TAG_VIDEO, 0, b"v" * 40),
    (TAG_AUDIO, 20, b"a" * 8),
    (TAG_VIDEO, 40, b"v" * 30),
    (TAG_AUDIO, 60, b"a" * 8),
    (TAG_VIDEO, 5_000, b"v" * 50),
    (TAG_AUDIO, 5_020, b"a" * 8),
    (TAG_VIDEO, 11_126_608, b"v" * 60),  # 真实断流：两轨一起前跳到同量级
    (TAG_AUDIO, 11_126_620, b"a" * 8),
]

# 坏件：CDN 重开会话被追加进同一文件 → 尾部时间戳从 0 重来（2026-09-23 实测形态）。
# 两条轨都从 0 重来，所以每条轨各自有一处回退；中段那条 script tag 不进时间线。
ROLLED_BACK = CLEAN + [
    (TAG_SCRIPT, 0, b"onMetaData2"),
    (TAG_AUDIO, 0, b"a" * 9),
    (TAG_VIDEO, 33, b"v" * 44),
    (TAG_AUDIO, 2_000, b"a" * 9),
]

# 坏件（2026-11-25 E17 实测形态的缩小版）：音频轨时间戳基被换掉，**独自**前跳
# 2_013s，视频轨照常走；音频只有 4 条 tag，与视频 4 条等长 —— 内容没丢。
AUDIO_STEP = [
    (TAG_SCRIPT, 0, b"onMetaData"),
    (TAG_VIDEO, 0, b"v" * 40),
    (TAG_AUDIO, 0, b"a" * 8),
    (TAG_VIDEO, 40, b"v" * 30),
    (TAG_AUDIO, 40, b"a" * 8),
    (TAG_VIDEO, 80, b"v" * 30),
    (TAG_AUDIO, 80, b"a" * 8),
    (TAG_VIDEO, 120, b"v" * 30),
    (TAG_AUDIO, 2_013_120, b"a" * 8),
    (TAG_VIDEO, 160, b"v" * 30),
    (TAG_AUDIO, 2_013_140, b"a" * 8),
]
