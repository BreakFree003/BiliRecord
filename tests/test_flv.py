"""FLV 字节布局与时间线：flv.py 是唯一实现，其它路径必须 delegating 到这里。"""

import pytest

from bilirec import flv, record
from tests.post import _flv_bytes as samples
from tests.post._flv_bytes import (
    AUDIO_STEP,
    CLEAN,
    ROLLED_BACK,
    TAG_AUDIO,
    TAG_VIDEO,
    tag,
)


def make_flv(tags, data_offset=9):
    out = bytearray(b"FLV\x01\x05" + data_offset.to_bytes(4, "big"))
    out += b"\x00" * (data_offset - 9) + b"\x00\x00\x00\x00"
    for kind, ts, body in tags:
        item = (bytes([kind]) + len(body).to_bytes(3, "big")
                + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts >> 24) & 0xFF])
                + b"\x00\x00\x00" + body)
        out += item + len(item).to_bytes(4, "big")
    return bytes(out)


# ---- 文件头 / tag 遍历 ----


def test_first_tag_offset_honours_data_offset(tmp_path):
    path = tmp_path / "x.flv"
    path.write_bytes(make_flv([], data_offset=13))
    with open(path, "rb") as fh:
        assert flv.first_tag_offset(fh) == 17


def test_first_tag_offset_rejects_non_flv(tmp_path):
    path = tmp_path / "x.bin"
    path.write_bytes(b"hello world")
    with open(path, "rb") as fh:
        assert flv.first_tag_offset(fh) is None


def test_first_tag_offset_rejects_data_offset_past_eof(tmp_path):
    """头里 dataOffset 指到文件外是坏头：两条路径必须都拒绝，不能算出垃圾偏移。"""
    path = tmp_path / "bad.flv"
    path.write_bytes(b"FLV\x01\x05" + (1004).to_bytes(4, "big") + b"\x00" * 40)
    with open(path, "rb") as fh:
        assert flv.first_tag_offset(fh) is None


def test_iter_headers_reads_kind_and_timestamp(tmp_path):
    path = tmp_path / "x.flv"
    path.write_bytes(make_flv([(9, 0, b"v"), (8, 40, b"a"), (18, 0, b"m")]))
    with open(path, "rb") as fh:
        got = [(tag.kind, tag.timestamp) for tag in flv.iter_headers(fh)]
    assert got == [(9, 0), (8, 40), (18, 0)]


def test_iter_headers_stops_at_half_tag(tmp_path):
    path = tmp_path / "x.flv"
    path.write_bytes(make_flv([(9, 0, b"v")]) + b"\x09\x00\x01")
    with open(path, "rb") as fh:
        assert len(list(flv.iter_headers(fh))) == 1


def test_iter_headers_stops_at_padding_tag(tmp_path):
    """全零的占位/结束 tag 之后不再产出。"""
    padding = b"\x00" * 11 + b"\x00\x00\x00\x00"
    path = tmp_path / "x.flv"
    path.write_bytes(make_flv([(9, 0, b"v")]) + padding + make_flv([(9, 100, b"v")])[13:])
    with open(path, "rb") as fh:
        assert [tag.kind for tag in flv.iter_headers(fh)] == [9]


# ---- 时间戳写回：越界必须抛错，不能静默回绕 ----


def test_shift_timestamp_rejects_overflow():
    with pytest.raises(ValueError):
        flv.shift_timestamp(tag(TAG_VIDEO, 0, b""), 0x1_0000_0000)
    with pytest.raises(ValueError):
        flv.shift_timestamp(tag(TAG_VIDEO, 0, b""), -1)


def test_shift_timestamp_accepts_field_boundary():
    shifted = flv.shift_timestamp(tag(TAG_VIDEO, 0, b""), flv.FLV_TS_MAX_MS)
    assert flv.read_timestamp(shifted) == flv.FLV_TS_MAX_MS


def test_write_timestamp_rejects_overflow(tmp_path):
    path = tmp_path / "x.flv"
    path.write_bytes(make_flv([(TAG_VIDEO, 0, b"v")]))
    off = 13  # 9 字节头 + PreviousTagSize0
    with open(path, "r+b") as fh:
        with pytest.raises(ValueError):
            flv.write_timestamp(fh, off, 0x1_0000_0000)
        flv.write_timestamp(fh, off, flv.FLV_TS_MAX_MS)
    with open(path, "rb") as fh:
        fh.seek(off)
        assert flv.read_timestamp(fh.read(11)) == flv.FLV_TS_MAX_MS


# ---- 内容跨度：唯一口径 ----


def _write(tmp_path, name, tags):
    path = tmp_path / name
    path.write_bytes(samples.flv(tags))
    return path


def test_content_span_ms_clean(tmp_path):
    assert flv.content_span_ms(_write(tmp_path, "clean.flv", CLEAN)) == 11_126_620


def test_content_span_ms_rolled_back(tmp_path):
    """回退件按归一化后的时间轴算跨度（尾部 2s 内容被接回末尾）。"""
    assert flv.content_span_ms(_write(tmp_path, "bad.flv", ROLLED_BACK)) == 11_128_621


def test_content_span_ms_audio_step(tmp_path):
    """单轨独自前跳的件：拉回后内容跨度只有 160ms。"""
    assert flv.content_span_ms(_write(tmp_path, "step.flv", AUDIO_STEP)) == 160


def test_content_span_ms_ignores_codec_config_tags(tmp_path):
    """codec config 不是帧，不能当起点（否则跨度变成会话绝对时间）。"""
    tags = [
        (TAG_VIDEO, 0, b"\x17\x00" + b"\x00" * 8),
        (TAG_AUDIO, 0, b"\xaf\x00\x11\x90"),
        (TAG_VIDEO, 1_000_000, b"\x27\x01" + b"v" * 8),
        (TAG_AUDIO, 1_000_010, b"\xaf\x01" + b"a" * 8),
        (TAG_VIDEO, 1_100_000, b"\x27\x01" + b"v" * 8),
        (TAG_AUDIO, 1_100_000, b"\xaf\x01" + b"a" * 8),
    ]
    assert flv.content_span_ms(_write(tmp_path, "hevc.flv", tags)) == 100_000


def test_content_span_ms_returns_none_when_unreadable(tmp_path):
    empty = tmp_path / "empty.flv"
    empty.write_bytes(b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00")
    assert flv.content_span_ms(empty) is None
    assert flv.content_span_ms(tmp_path / "missing.flv") is None
    not_flv = tmp_path / "x.bin"
    not_flv.write_bytes(b"not a flv")
    assert flv.content_span_ms(not_flv) is None


def test_content_span_ms_falls_back_to_audio_without_video(tmp_path):
    tags = [(TAG_AUDIO, 0, b"a" * 8), (TAG_AUDIO, 2_500, b"a" * 8)]
    assert flv.content_span_ms(_write(tmp_path, "audio.flv", tags)) == 2_500


def test_duration_has_one_source_across_hook_and_scanner(tmp_path):
    """同一文件：封口钩子（record）与扫描/恢复（scanner）必须同一个值。"""
    cases = {"clean": CLEAN, "rolled": ROLLED_BACK, "step": AUDIO_STEP}
    for name, tags in cases.items():
        path = _write(tmp_path, f"{name}.flv", tags)
        span = flv.content_span_ms(path)
        hook = record.media_duration(path)
        assert span is not None
        assert hook == round(span / 1000.0, 3)
        assert int(hook) == span // 1000, name


def test_content_span_ms_falls_back_to_first_tag_without_content_frames(tmp_path):
    """退化文件（整条轨都是 config 形状的 tag）按首条 tag 算跨度，不判成测不出。"""
    tags = [(TAG_VIDEO, ts, b"\x17\x00" + b"\x00" * 4)
            for ts in (0, 80_000, 160_000)]
    path = _write(tmp_path, "cfg_only.flv", tags)
    assert flv.content_span_ms(path) == 160_000
    assert record.media_duration(path) == 160.0
