from bilirec import record


def _tag(tag_type, data):
    head = bytes([tag_type, (len(data) >> 16) & 0xFF, (len(data) >> 8) & 0xFF, len(data) & 0xFF, 0, 0, 0, 0, 0, 0, 0])
    return head + data + (4 + len(data)).to_bytes(4, "big")


def _flv(tags):
    return b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00" + b"".join(tags)


def test_scan_tags_points_at_last_video_and_truncate_cuts_the_audio_tail(tmp_path):
    """收尾只截「最后一个视频 tag 之后」的音频：scan_tags 给位置，truncate_at 动手。"""
    path = tmp_path / "x.flv"
    video = _tag(9, b"V" * 40)
    audio1 = _tag(8, b"A" * 10)
    audio2 = _tag(8, b"B" * 10)
    path.write_bytes(_flv([video, audio1, audio2]))

    _complete, _end, last_video_end, size = record.scan_tags(str(path))
    removed = record.truncate_at(str(path), last_video_end)

    assert last_video_end == len(_flv([video]))
    assert removed == size - last_video_end
    assert path.read_bytes() == _flv([video])


def test_scan_tags_keeps_interleaved_audio(tmp_path):
    path = tmp_path / "y.flv"
    a = _tag(8, b"A" * 8)
    v1 = _tag(9, b"V" * 20)
    a2 = _tag(8, b"C" * 8)
    v2 = _tag(9, b"W" * 20)
    path.write_bytes(_flv([a, v1, a2, v2]))
    _complete, _end, last_video_end, size = record.scan_tags(str(path))
    assert last_video_end == size
