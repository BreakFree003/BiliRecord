"""直播中断续录：过滤新编码器流并平移到已有 .part 的 FLV 追加。"""

import pytest

from _shared import flv_bytes
from bilirec import flv, record

VIDEO_FRAME = b"\x27\x01" + b"v" * 8
AUDIO_FRAME = b"\xaf\x01" + b"a" * 8
SCRIPT_BODY = b"\x02\x00\x0aonMetaData" + b"meta"


def _flv(tags, data_offset=9, previous_tag_size=None):
    """(type, ts, body[, stream_id]) 列表 → 完整 FLV，可构造扩展头与坏 PreviousTagSize。"""
    out = bytearray(b"FLV\x01\x05" + data_offset.to_bytes(4, "big"))
    out += b"\x00" * (data_offset - 9) + b"\x00\x00\x00\x00"
    for kind, ts_ms, body, *rest in tags:
        stream_id = rest[0] if rest else b"\x00\x00\x00"
        raw = (
            bytes([kind])
            + len(body).to_bytes(3, "big")
            + (ts_ms & 0xFFFFFF).to_bytes(3, "big")
            + bytes([(ts_ms >> 24) & 0xFF])
            + stream_id
            + body
        )
        size = len(raw) if previous_tag_size is None else previous_tag_size
        out += raw + size.to_bytes(4, "big")
    return bytes(out)


def _read_tags(data):
    """无文件头的过滤输出 → [(raw_header, body, previous_tag_size)]。"""
    out = []
    pos = 0
    while pos < len(data):
        raw = data[pos:pos + flv.TAG_HEADER_LEN]
        assert len(raw) == flv.TAG_HEADER_LEN
        size = int.from_bytes(raw[1:4], "big")
        body_start = pos + flv.TAG_HEADER_LEN
        body_end = body_start + size
        prev = data[body_end:body_end + flv.PREV_TAG_SIZE_LEN]
        assert len(prev) == flv.PREV_TAG_SIZE_LEN
        out.append((raw, data[body_start:body_end], int.from_bytes(prev, "big")))
        pos = body_end + flv.PREV_TAG_SIZE_LEN
    assert pos == len(data)
    return out


def _split(data, widths):
    chunks = []
    pos = 0
    index = 0
    while pos < len(data):
        width = widths[index % len(widths)]
        chunks.append(data[pos:pos + width])
        pos += width
        index += 1
    return chunks


def _run_filter(stream, chunks, offset):
    f = flv.FLVAppendFilter(offset)
    pieces = [f.feed(chunk) for chunk in chunks]
    pieces.append(f.finish())
    return b"".join(pieces)


# ---- 已有 .part 的末端时间戳 ----


def test_last_timestamp_ms_takes_max_track_timestamp_and_ignores_script(tmp_path):
    path = tmp_path / "x.flv"
    path.write_bytes(_flv([
        (flv.TAG_SCRIPT, 0, SCRIPT_BODY),
        (flv.TAG_VIDEO, 5_000, VIDEO_FRAME),
        (flv.TAG_AUDIO, 5_500, AUDIO_FRAME),
        (flv.TAG_VIDEO, 3_000, VIDEO_FRAME),
        (flv.TAG_SCRIPT, 99_999, SCRIPT_BODY),
    ]))
    assert flv.last_timestamp_ms(path) == 5_500


def test_last_timestamp_ms_reads_extended_32bit_timestamp(tmp_path):
    ts = 0x0100_0020
    path = tmp_path / "x.flv"
    path.write_bytes(flv_bytes([0, ts], kind=flv.TAG_VIDEO, body=VIDEO_FRAME))
    assert flv.last_timestamp_ms(path) == ts


def test_last_timestamp_ms_honours_data_offset(tmp_path):
    path = tmp_path / "x.flv"
    path.write_bytes(_flv([(flv.TAG_AUDIO, 1_234, AUDIO_FRAME)], data_offset=13))
    assert flv.last_timestamp_ms(path) == 1_234


def test_last_timestamp_ms_ignores_trailing_partial_tag(tmp_path):
    path = tmp_path / "x.flv"
    data = flv_bytes([0, 800], kind=flv.TAG_VIDEO, body=VIDEO_FRAME)
    path.write_bytes(data + b"\x09\x00\x00\x00\x00")
    assert flv.last_timestamp_ms(path) == 800


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not an flv stream",
        b"FLV\x01\x05",
        b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00",
        b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00\x09\x00\x00",
        flv_bytes([0, 20], kind=flv.TAG_SCRIPT, body=SCRIPT_BODY),
    ],
    ids=[
        "empty-file",
        "not-flv",
        "short-header",
        "header-only",
        "half-tag-header",
        "script-only",
    ],
)
def test_last_timestamp_ms_returns_none_without_track_tag(tmp_path, data):
    path = tmp_path / "x.flv"
    path.write_bytes(data)
    assert flv.last_timestamp_ms(path) is None


def test_last_timestamp_ms_missing_file_returns_none(tmp_path):
    assert flv.last_timestamp_ms(tmp_path / "missing.flv") is None


# ---- 过滤新流：跳过头部 / script，平移音视频，重写 PreviousTagSize ----


def test_feed_shifts_timestamps_and_skips_header():
    stream = flv_bytes([0, 40, 1_000], kind=flv.TAG_VIDEO, body=VIDEO_FRAME)
    f = flv.FLVAppendFilter(5_000)
    out = f.feed(stream)
    assert f.finish() == b""
    tags = _read_tags(out)
    assert [(raw[0] & 0x1F, flv.read_timestamp(raw)) for raw, _, _ in tags] == [
        (flv.TAG_VIDEO, 5_000),
        (flv.TAG_VIDEO, 5_040),
        (flv.TAG_VIDEO, 6_000),
    ]
    assert [body for _, body, _ in tags] == [VIDEO_FRAME] * 3
    assert [prev for _, _, prev in tags] == [
        flv.TAG_HEADER_LEN + len(VIDEO_FRAME)
    ] * 3


def test_feed_skips_script_tags_and_shifts_both_tracks():
    stream = _flv([
        (flv.TAG_SCRIPT, 0, SCRIPT_BODY),
        (flv.TAG_VIDEO, 0, VIDEO_FRAME),
        (flv.TAG_AUDIO, 20, AUDIO_FRAME),
        (flv.TAG_SCRIPT, 99_999, SCRIPT_BODY),
        (flv.TAG_VIDEO, 40, VIDEO_FRAME),
        (flv.TAG_AUDIO, 60, AUDIO_FRAME),
    ])
    f = flv.FLVAppendFilter(10_000)
    out = f.feed(stream) + f.finish()
    tags = _read_tags(out)
    assert [(raw[0] & 0x1F, flv.read_timestamp(raw)) for raw, _, _ in tags] == [
        (flv.TAG_VIDEO, 10_000),
        (flv.TAG_AUDIO, 10_020),
        (flv.TAG_VIDEO, 10_040),
        (flv.TAG_AUDIO, 10_060),
    ]
    assert [body for _, body, _ in tags] == [
        VIDEO_FRAME,
        AUDIO_FRAME,
        VIDEO_FRAME,
        AUDIO_FRAME,
    ]
    assert all(prev == flv.TAG_HEADER_LEN + len(body) for _, body, prev in tags)


def test_feed_preserves_other_tag_header_bytes():
    stream = _flv([(0x29, 0x01020304, VIDEO_FRAME, b"\x00\x00\x07")])
    in_raw = stream[13:13 + flv.TAG_HEADER_LEN]
    f = flv.FLVAppendFilter(0x100)
    out = f.feed(stream) + f.finish()
    (raw, body, prev), = _read_tags(out)
    assert raw == (
        in_raw[:4]
        + flv.timestamp_bytes(0x01020304 + 0x100)
        + in_raw[8:]
    )
    assert raw[0] == 0x29
    assert raw[8:11] == b"\x00\x00\x07"
    assert body == VIDEO_FRAME
    assert prev == flv.TAG_HEADER_LEN + len(VIDEO_FRAME)


def test_feed_skips_extended_data_offset_header():
    stream = _flv(
        [(flv.TAG_AUDIO, 10, AUDIO_FRAME), (flv.TAG_VIDEO, 30, VIDEO_FRAME)],
        data_offset=13,
    )
    assert flv.header_tag_offset(stream[:9]) == 17
    f = flv.FLVAppendFilter(100)
    out = f.feed(stream) + f.finish()
    tags = _read_tags(out)
    assert [(raw[0] & 0x1F, flv.read_timestamp(raw)) for raw, _, _ in tags] == [
        (flv.TAG_AUDIO, 110),
        (flv.TAG_VIDEO, 130),
    ]


def test_feed_rebuilds_previous_tag_size_from_data_size():
    stream = _flv(
        [(flv.TAG_VIDEO, 0, VIDEO_FRAME), (flv.TAG_AUDIO, 40, AUDIO_FRAME)],
        previous_tag_size=0,
    )
    f = flv.FLVAppendFilter(1_000)
    tags = _read_tags(f.feed(stream) + f.finish())
    assert [(raw[0] & 0x1F, flv.read_timestamp(raw)) for raw, _, _ in tags] == [
        (flv.TAG_VIDEO, 1_000),
        (flv.TAG_AUDIO, 1_040),
    ]
    assert [prev for _, _, prev in tags] == [
        flv.TAG_HEADER_LEN + len(VIDEO_FRAME),
        flv.TAG_HEADER_LEN + len(AUDIO_FRAME),
    ]


# ---- 任意分块：跨 header / tag 头 / 正文 / PreviousTagSize ----


def test_feed_buffers_tag_split_across_chunks():
    stream = _flv([
        (flv.TAG_SCRIPT, 0, SCRIPT_BODY),
        (flv.TAG_VIDEO, 0, VIDEO_FRAME),
        (flv.TAG_AUDIO, 20, AUDIO_FRAME),
    ])
    header_end = 13
    script_end = header_end + flv.TAG_HEADER_LEN + len(SCRIPT_BODY) + 4
    video_end = script_end + flv.TAG_HEADER_LEN + len(VIDEO_FRAME) + 4
    audio_end = video_end + flv.TAG_HEADER_LEN + len(AUDIO_FRAME) + 4
    assert audio_end == len(stream)
    cuts = [
        6,
        header_end,
        header_end + 5,
        script_end,
        script_end + 4,
        video_end - 2,
        video_end,
        audio_end - 1,
        audio_end,
    ]
    f = flv.FLVAppendFilter(2_000)
    results = [
        f.feed(stream[a:b])
        for a, b in zip([0, *cuts[:-1]], cuts, strict=True)
    ]
    assert f.finish() == b""
    assert [bool(chunk) for chunk in results] == [
        False,
        False,
        False,
        False,
        False,
        False,
        True,
        False,
        True,
    ]
    tags = _read_tags(b"".join(results))
    assert [(raw[0] & 0x1F, flv.read_timestamp(raw)) for raw, _, _ in tags] == [
        (flv.TAG_VIDEO, 2_000),
        (flv.TAG_AUDIO, 2_020),
    ]
    assert [body for _, body, _ in tags] == [VIDEO_FRAME, AUDIO_FRAME]


def test_feed_result_independent_of_chunking():
    stream = _flv(
        [
            (flv.TAG_SCRIPT, 0, SCRIPT_BODY),
            (flv.TAG_AUDIO, 0, AUDIO_FRAME),
            (flv.TAG_VIDEO, 0x01020304, VIDEO_FRAME),
            (flv.TAG_AUDIO, 40, AUDIO_FRAME),
            (flv.TAG_SCRIPT, 50, SCRIPT_BODY),
            (flv.TAG_VIDEO, 0x01020350, VIDEO_FRAME),
        ],
        data_offset=13,
        previous_tag_size=0,
    )
    one_shot = _run_filter(stream, [stream], 0x10000)
    bytewise = _run_filter(stream, [bytes([b]) for b in stream], 0x10000)
    mixed_chunks = [b""] + _split(stream, [1, 2, 3, 5, 7, 11, 13]) + [b""]
    mixed = _run_filter(stream, mixed_chunks, 0x10000)
    assert one_shot == bytewise == mixed
    tags = _read_tags(one_shot)
    assert [(raw[0] & 0x1F, flv.read_timestamp(raw)) for raw, _, _ in tags] == [
        (flv.TAG_AUDIO, 0x10000),
        (flv.TAG_VIDEO, 0x01030304),
        (flv.TAG_AUDIO, 0x10028),
        (flv.TAG_VIDEO, 0x01030350),
    ]
    assert all(prev == flv.TAG_HEADER_LEN + len(body) for _, body, prev in tags)


# ---- finish：半截数据报错，正常收尾与重复调用 ----


@pytest.mark.parametrize(
    "prefix",
    [
        b"FLV\x01",
        b"FLV\x01\x05\x00\x00\x00\x09",
        b"FLV\x01\x05\x00\x00\x00\x0d" + b"\x00" * 4,
        flv_bytes([0], kind=flv.TAG_VIDEO, body=VIDEO_FRAME)[:13 + 6],
        flv_bytes([0], kind=flv.TAG_VIDEO, body=VIDEO_FRAME)[:13 + 11 + 4],
        flv_bytes([0], kind=flv.TAG_VIDEO, body=VIDEO_FRAME)[
            :13 + flv.TAG_HEADER_LEN + len(VIDEO_FRAME) + 2
        ],
    ],
    ids=[
        "half-flv-header",
        "missing-previous-tag-size0",
        "half-extended-header",
        "half-tag-header",
        "half-tag-body",
        "half-previous-tag-size",
    ],
)
def test_finish_rejects_truncated_stream(prefix):
    f = flv.FLVAppendFilter(0)
    assert f.feed(prefix) == b""
    with pytest.raises(ValueError):
        f.finish()


def test_finish_rejects_half_tag_after_complete_output():
    stream = flv_bytes([0, 40], kind=flv.TAG_VIDEO, body=VIDEO_FRAME)
    first_end = 13 + flv.TAG_HEADER_LEN + len(VIDEO_FRAME) + 4
    f = flv.FLVAppendFilter(100)
    out = f.feed(stream[:first_end + 5])
    assert len(_read_tags(out)) == 1
    with pytest.raises(ValueError):
        f.finish()


def test_finish_is_idempotent_after_success():
    stream = flv_bytes([0], kind=flv.TAG_VIDEO, body=VIDEO_FRAME)
    f = flv.FLVAppendFilter(0)
    out = f.feed(stream)
    assert f.finish() == b""
    assert f.finish() == b""
    assert len(_read_tags(out)) == 1


def test_finish_keeps_reporting_truncated_stream():
    f = flv.FLVAppendFilter(0)
    f.feed(flv_bytes([0], kind=flv.TAG_VIDEO, body=VIDEO_FRAME)[:13 + 5])
    for _ in range(2):
        with pytest.raises(ValueError):
            f.finish()


def test_feed_after_finish_is_rejected():
    stream = flv_bytes([0], kind=flv.TAG_VIDEO, body=VIDEO_FRAME)
    f = flv.FLVAppendFilter(0)
    f.feed(stream)
    f.finish()
    with pytest.raises(ValueError):
        f.feed(stream)


def test_finish_without_input_is_empty():
    assert flv.FLVAppendFilter(0).finish() == b""


def test_finish_after_header_only_is_empty():
    f = flv.FLVAppendFilter(0)
    assert f.feed(flv_bytes([])) == b""
    assert f.finish() == b""


def test_feed_rejects_non_flv_header():
    bad_headers = [
        b"not an flv stream",
        b"FLV\x01\x05\x00\x00\x00\x08\x00\x00\x00\x00",
        b"FLV\x01\x05\x00\x00\x00\x00\x00\x00\x00\x00",
    ]
    for bad in bad_headers:
        f = flv.FLVAppendFilter(0)
        with pytest.raises(ValueError):
            f.feed(bad)


# ---- offset 校验与时间戳溢出 ----


@pytest.mark.parametrize(
    "offset",
    [-1, flv.FLV_TS_MAX_MS + 1, 1.5, "100", None, True, False],
)
def test_offset_must_be_int_in_range(offset):
    with pytest.raises(ValueError):
        flv.FLVAppendFilter(offset)


@pytest.mark.parametrize(
    "offset, expected",
    [(0, 0), (flv.FLV_TS_MAX_MS, flv.FLV_TS_MAX_MS)],
    ids=["zero", "max"],
)
def test_offset_accepts_field_boundaries(offset, expected):
    stream = flv_bytes([0], kind=flv.TAG_VIDEO, body=VIDEO_FRAME)
    f = flv.FLVAppendFilter(offset)
    out = f.feed(stream) + f.finish()
    (raw, _, _), = _read_tags(out)
    assert flv.read_timestamp(raw) == expected


def test_feed_rejects_shifted_timestamp_overflow():
    stream = flv_bytes(
        [flv.FLV_TS_MAX_MS - 10], kind=flv.TAG_VIDEO, body=VIDEO_FRAME
    )
    f = flv.FLVAppendFilter(11)
    with pytest.raises(ValueError):
        f.feed(stream)


def test_feed_accepts_shifted_timestamp_at_field_max():
    stream = flv_bytes(
        [flv.FLV_TS_MAX_MS - 10], kind=flv.TAG_AUDIO, body=AUDIO_FRAME
    )
    f = flv.FLVAppendFilter(10)
    out = f.feed(stream) + f.finish()
    (raw, _, _), = _read_tags(out)
    assert flv.read_timestamp(raw) == flv.FLV_TS_MAX_MS


# ---- 接在已有 .part 后面的完整链路 ----


def test_filtered_stream_appends_to_existing_part(tmp_path):
    part = tmp_path / "live.flv.part"
    existing = flv_bytes([0, 1_000], kind=flv.TAG_VIDEO, body=VIDEO_FRAME)
    part.write_bytes(existing)
    offset = flv.last_timestamp_ms(part) + 40
    assert offset == 1_040
    tail = _flv([
        (flv.TAG_SCRIPT, 0, SCRIPT_BODY),
        (flv.TAG_AUDIO, 0, AUDIO_FRAME),
        (flv.TAG_AUDIO, 250, AUDIO_FRAME),
    ])
    f = flv.FLVAppendFilter(offset)
    appended = f.feed(tail) + f.finish()
    with open(part, "ab") as fh:
        fh.write(appended)

    full = part.read_bytes()
    assert full[:13] == existing[:13]
    for _, body, prev in _read_tags(full[13:]):
        assert prev == flv.TAG_HEADER_LEN + len(body)
    with open(part, "rb") as fh:
        heads = [(head.kind, head.timestamp) for head in flv.iter_headers(fh)]
    assert heads == [
        (flv.TAG_VIDEO, 0),
        (flv.TAG_VIDEO, 1_000),
        (flv.TAG_AUDIO, 1_040),
        (flv.TAG_AUDIO, 1_290),
    ]
    assert flv.last_timestamp_ms(part) == 1_290
    assert record.media_duration(part) == 1.29
