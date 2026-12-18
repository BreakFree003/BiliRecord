"""核对 tests/_live_media.py 生成的样片贴近真实 B 站直播 FLV。

基准是真实抓包 recordings/livecap_sample.flv 的实测值，
测试只读生成样本，不依赖抓包或网络；缺 ffmpeg/ffprobe 或 PyAV 时 skip。
"""

import json
import shutil
import struct
import subprocess
from collections import Counter
from itertools import pairwise

import pytest
from _live_media import make_live_flv

av = pytest.importorskip("av")

SECONDS = 6
FPS = 30
VIDEO_FRAMES = SECONDS * FPS
GOP_MS = 2000
# 真实抓包每个 2 秒 GOP 的解码顺序：I B15 P B15 P B15 P B10 P。
REAL_B_RUNS = [15, 15, 15, 10]


@pytest.fixture(scope="module")
def live_flv(tmp_path_factory):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("需要 ffmpeg/ffprobe 生成并探测直播样片")
    path = tmp_path_factory.mktemp("live-media") / "live.flv"
    make_live_flv(path, seconds=SECONDS)
    return path


@pytest.fixture(scope="module")
def probe(live_flv):
    result = subprocess.run(
        ["ffprobe", "-v", "error",
         "-show_entries",
         "format=format_name,duration,bit_rate,size:"
         "stream=codec_type,codec_name,profile,level,width,height,pix_fmt,"
         "r_frame_rate,has_b_frames,sample_rate,channels,channel_layout",
         "-of", "json", str(live_flv)],
        check=True, capture_output=True, text=True)
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def packets(live_flv):
    video, audio = [], []
    with av.open(str(live_flv)) as container:
        for packet in container.demux():
            if packet.size == 0 or packet.pts is None:
                continue
            item = {
                "pts": round(float(packet.pts * packet.time_base) * 1000),
                "dts": (round(float(packet.dts * packet.time_base) * 1000)
                        if packet.dts is not None else None),
                "size": packet.size,
                "key": packet.is_keyframe,
            }
            (video if packet.stream.type == "video" else audio).append(item)
    return {"video": video, "audio": audio}


def _stream(probe, codec_type):
    return next(s for s in probe["streams"] if s["codec_type"] == codec_type)


def _flv_tags(path):
    raw = path.read_bytes()
    assert raw[:3] == b"FLV"
    assert raw[3] == 1
    assert raw[4] == 0x05
    pos = int.from_bytes(raw[5:9], "big") + 4
    tags = []
    while pos + 11 <= len(raw):
        kind = raw[pos] & 0x1F
        size = int.from_bytes(raw[pos + 1:pos + 4], "big")
        ts = int.from_bytes(raw[pos + 4:pos + 7], "big") | (raw[pos + 7] << 24)
        end = pos + 11 + size + 4
        assert end <= len(raw), f"tag 越界：{pos}..{end} > {len(raw)}"
        assert int.from_bytes(raw[end - 4:end], "big") == 11 + size
        tags.append((kind, ts, raw[pos + 11:end - 4]))
        pos = end
    assert pos == len(raw), f"FLV 尾部有 {len(raw) - pos} 字节残渣"
    return tags


def _amf0_value(data, pos):
    kind = data[pos]
    pos += 1
    if kind == 0:
        return struct.unpack(">d", data[pos:pos + 8])[0], pos + 8
    if kind == 1:
        return bool(data[pos]), pos + 1
    if kind == 2:
        length = int.from_bytes(data[pos:pos + 2], "big")
        return data[pos + 2:pos + 2 + length].decode("latin1"), pos + 2 + length
    if kind in (3, 8):
        if kind == 8:
            pos += 4
        obj = {}
        while data[pos:pos + 3] != b"\x00\x00\x09":
            length = int.from_bytes(data[pos:pos + 2], "big")
            key = data[pos + 2:pos + 2 + length].decode("latin1")
            pos += 2 + length
            obj[key], pos = _amf0_value(data, pos)
        return obj, pos + 3
    raise AssertionError(f"未预期的 AMF0 类型 {kind}")


def _script_metadata(body):
    assert body[0] == 2
    assert body[3:13] == b"onMetaData"
    value, _ = _amf0_value(body, 13)
    return value


def test_video_stream_matches_live_capture(probe):
    video = _stream(probe, "video")
    assert video["codec_name"] == "h264"
    assert video["profile"] == "High"
    assert video["level"] == 50
    assert (video["width"], video["height"]) == (1920, 1080)
    assert video["r_frame_rate"] == "30/1"
    assert video["pix_fmt"] == "yuv420p"
    # 真实流的硬件编码器写 max_num_reorder_frames=4；x264 在 SPS 里封顶为 2。
    # 实际生效的深 B 帧金字塔由 test_whole_file_decodes_to_deep_b_frame_pyramid 核对。
    assert video["has_b_frames"] >= 2


def test_audio_stream_matches_live_capture(probe):
    audio = _stream(probe, "audio")
    assert audio["codec_name"] == "aac"
    assert audio["profile"] == "LC"
    assert audio["sample_rate"] == "48000"
    assert audio["channels"] == 2
    assert audio["channel_layout"] == "stereo"


def test_flv_metadata_and_sequence_headers_match_live_capture(live_flv):
    tags = _flv_tags(live_flv)
    assert tags[0][0] == 18
    meta = _script_metadata(tags[0][2])
    assert meta["width"] == 1920
    assert meta["height"] == 1080
    assert meta["framerate"] == 30
    assert meta["videocodecid"] == 7
    assert meta["audiocodecid"] == 10
    assert meta["audiosamplerate"] == 48000
    assert meta["audiosamplesize"] == 16
    assert meta["stereo"] is True
    assert meta["duration"] == pytest.approx(SECONDS, abs=0.2)
    assert meta["videodatarate"] > 0
    assert meta["audiodatarate"] > 0
    assert meta["encoder"]

    video = [(ts, body) for kind, ts, body in tags if kind == 9]
    audio = [(ts, body) for kind, ts, body in tags if kind == 8]

    avc_ts, avc = video[0]
    assert avc_ts == 0
    assert (avc[0] >> 4, avc[0] & 0x0F, avc[1]) == (1, 7, 0)
    assert avc[5:9] == b"\x01\x64\x00\x32"
    aac_ts, aac = audio[0]
    assert aac_ts == 0
    assert (aac[0] >> 4, aac[1]) == (10, 0)
    assert aac[2:4] == b"\x11\x90"

    video_media = [(ts, body) for ts, body in video if body[1] == 1]
    audio_media = [(ts, body) for ts, body in audio if body[1] == 1]
    assert len(video_media) == VIDEO_FRAMES
    assert 280 <= len(audio_media) <= 286
    assert video_media[0][0] == 0
    assert 5900 <= video_media[-1][0] <= 6000
    assert {b[0] - a[0] for a, b in pairwise(video_media)} <= {33, 34}
    assert {b[0] - a[0] for a, b in pairwise(audio_media)} <= {21, 22}
    assert 0 <= audio_media[0][0] <= 60
    assert 5900 <= audio_media[-1][0] - audio_media[0][0] <= 6100


def test_video_timestamps_gop_and_reorder_match_live_capture(packets):
    video = packets["video"]
    assert len(video) == VIDEO_FRAMES
    pts = sorted(p["pts"] for p in video)
    assert {b - a for a, b in pairwise(pts)} <= {33, 34}
    assert sorted(p["dts"] for p in video if p["key"]) == [0, 2000, 4000]
    # 真实抓包显示顺序最多比解码顺序晚 634 ms；这里约 0.6 秒。
    reorder = max(p["pts"] - p["dts"] for p in video)
    assert 500 <= reorder <= 700


def test_whole_file_decodes_to_deep_b_frame_pyramid(live_flv):
    with av.open(str(live_flv)) as container:
        types = []
        for frame in container.decode(video=0):
            types.append({1: "I", 2: "P", 3: "B"}[int(frame.pict_type)])
    assert len(types) == VIDEO_FRAMES
    assert Counter(types) == {"I": 3, "P": 12, "B": 165}
    runs, current = [], 0
    for kind in types:
        if kind == "B":
            current += 1
        elif current:
            runs.append(current)
            current = 0
    if current:
        runs.append(current)
    assert runs == REAL_B_RUNS * (SECONDS // 2)

    with av.open(str(live_flv)) as container:
        audio_frames = 0
        samples = 0
        for frame in container.decode(audio=0):
            audio_frames += 1
            samples += frame.samples
            assert frame.format.name == "fltp"
            assert frame.sample_rate == 48000
            assert frame.layout.name == "stereo"
    assert 280 <= audio_frames <= 286
    assert abs(samples / 48000 - SECONDS) <= 0.1


def test_bitrate_matches_live_capture(live_flv, probe, packets):
    video, audio = packets["video"], packets["audio"]
    video_span = (max(p["pts"] for p in video) - min(p["pts"] for p in video)) / 1000
    audio_span = (max(p["pts"] for p in audio) - min(p["pts"] for p in audio)) / 1000
    video_bps = sum(p["size"] for p in video) * 8 / video_span
    audio_bps = sum(p["size"] for p in audio) * 8 / audio_span
    assert 0.9e6 <= video_bps <= 1.4e6
    assert 200_000 <= audio_bps <= 280_000
    assert probe["format"]["format_name"] == "flv"
    assert float(probe["format"]["duration"]) == pytest.approx(SECONDS, abs=0.2)
    assert 1_200_000 <= int(probe["format"]["bit_rate"]) <= 1_600_000
    assert int(probe["format"]["size"]) == live_flv.stat().st_size


def test_seconds_controls_duration(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("需要 ffmpeg 生成直播样片")
    path = make_live_flv(tmp_path / "short.flv", seconds=2)
    with av.open(str(path)) as container:
        frames = sum(1 for _ in container.decode(video=0))
    assert frames == 2 * FPS
