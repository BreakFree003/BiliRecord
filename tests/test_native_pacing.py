"""直播发送不再丢压缩视频包，按墙钟丢补帧在原生解码之后。

两层各测一段：NativeRoom._source 对所有视频包原样送编码器、音频时钟跟媒体墙钟；
zc_pipe 在 BILIREC_NATIVE_PACING=1 下时钟跑完 12 秒，重复包和视频断档都不拉长或缩短成片。
"""

import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from fractions import Fraction
from types import SimpleNamespace

import pytest

from bilirec import native_room as nr
from bilirec.native_room import NativeRoom

av = pytest.importorskip("av")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ZC = os.path.join(ROOT, "native", "flv_probe", "zc_pipe")


class FakeClock:
    def __init__(self, start=1000.0):
        self.t = start

    def monotonic(self):
        return self.t

    def time(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds

    def __getattr__(self, name):
        import time as real
        return getattr(real, name)


class FakeStdout:
    def read(self, _n):
        return b""


class FakeEncoder:
    instances = []

    def __init__(self, *args, **kwargs):
        self.writes = []
        self.proc = None
        self.dead = threading.Event()
        self.stdout = FakeStdout()
        self.start_kwargs = None
        self.closed = threading.Event()
        FakeEncoder.instances.append(self)

    def start(self, **kwargs):
        self.start_kwargs = kwargs

    def configure(self, *args, **kwargs):
        return True

    def write_video(self, data, pts, key):
        self.writes.append(("video", pts, key))
        return True

    def write_audio(self, data, pts):
        self.writes.append(("audio", pts))
        return True

    def note_output(self, n):
        pass

    def stderr_text(self):
        return ""

    def close(self):
        self.closed.set()


class Packet:
    def __init__(self, stream, pts, key=True):
        self.dts = pts
        self.pts = pts
        self.time_base = Fraction(1, 1000)
        self.stream = stream
        self.is_keyframe = key

    def __bytes__(self):
        return b"\x17\x00" + b"\x00" * 8


class VideoStream:
    type = "video"
    average_rate = 30
    guessed_rate = 30

    def __init__(self):
        self.codec_context = SimpleNamespace(
            width=1280, height=720, extradata=b"\x01\x02",
            sample_rate=None, frame_size=None)


class AudioStream:
    type = "audio"

    def __init__(self):
        self.codec_context = SimpleNamespace(
            width=0, height=0, extradata=b"", sample_rate=48000,
            frame_size=1024)


class Source:
    """按给定到达时刻吐出视频/音频包；时间戳只是源 pts，与到达节奏无关。"""

    def __init__(self, events):
        vs, as_ = VideoStream(), AudioStream()
        self.streams = SimpleNamespace(video=[vs], audio=[as_])
        self.events = [(at, Packet(vs if typ == "video" else as_, pts, key))
                       for at, typ, pts, key in events]
        self.clock = None
        self.base = 0.0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def demux(self):
        for at, packet in self.events:
            if getattr(self, "gap_from", None) is not None and at < 3.0:
                at = min(at, self.gap_from)
            self.clock.t = self.base + at
            yield packet


def _drive(tmp_path, monkeypatch, events, *, paced=True, duration=None,
           force_gap=False, max_danmaku=0):
    FakeEncoder.instances.clear()
    clock = FakeClock()
    monkeypatch.setattr(nr, "time", clock)
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    monkeypatch.setattr(nr, "NativeEncoder", FakeEncoder)
    source = Source(events)
    if force_gap:
        source.gap_from = list(events)[70][0]
    source.clock = clock
    out = tmp_path / "a.flv"
    if duration is None:
        duration = events[-1][0] + 0.001
    room = NativeRoom(10001, str(out), url="http://test/live.flv", duration=duration,
                      max_danmaku=max_danmaku)
    room._started = clock.t
    room._started_wall = clock.t
    room._paced = paced
    room._part = str(out) + ".part"
    source.base = room._started

    def fake_open_stream():
        clock.t = room._started + events[-1][0] + 0.5
        return source, 1280, 720, 30, b"\x01\x02", b""

    room._open_stream = fake_open_stream
    room._offline_confirmed = lambda: False

    def fake_pause(_seconds):
        clock.advance(0.5)

    room._pause = fake_pause
    room._source()
    room._pump_thread.join(5.0) if room._pump_thread is not None else None
    return room, FakeEncoder.instances[0]


def test_paced_source_sends_every_video_packet_even_in_bursts(tmp_path, monkeypatch):
    """B 站一秒 40 包的突发里，旧代码会按墙钟配额丢包；修复后全量送原生解码。"""
    events = []
    for i in range(80):
        events.append((0.0 + i * 0.001, "video", i * 33, i % 30 == 0))
    room, enc = _drive(tmp_path, monkeypatch, events)
    assert len([w for w in enc.writes if w[0] == "video"]) == 80
    assert enc.start_kwargs == {"pacing": True}


def test_first_frame_layer_keeps_configured_max_danmaku(tmp_path, monkeypatch):
    """首帧建弹幕层时要带上 --max-danmaku：显式上限用原值，0 走内部安全上限。"""
    events = [(0.0, "video", 0, True), (0.033, "video", 33, False)]
    room, _ = _drive(tmp_path, monkeypatch, events, max_danmaku=7)
    assert room.layer.max_active == 7
    room, _ = _drive(tmp_path, monkeypatch, events)
    assert room.layer.max_active == 200


def test_paced_audio_follows_media_clock_and_drops_lead(tmp_path, monkeypatch):
    """音频时钟跟媒体墙上时钟走，不以视频源 pts 为准；领先 >500ms 的音频丢掉。"""
    events = [(0.0, "video", 0, True)]
    # 每 21.33ms 一包音频，真实节奏到达，共 2 秒
    for j in range(1, 95):
        events.append((j * 21.333 / 1000.0, "audio", j * 21, True))
    events.append((2.0, "video", 60000, True))
    room, enc = _drive(tmp_path, monkeypatch, events)
    audio = [w for w in enc.writes if w[0] == "audio"]
    assert len(audio) >= 90, f"音频被视频输出时钟限速，只送了 {len(audio)}/{94} 包"
    base = room._global_base
    last_pts = audio[-1][1] - base
    assert abs(last_pts - (len(audio) - 1) * 21.333) < 40, last_pts


def test_paced_audio_resumes_after_long_gap(tmp_path, monkeypatch):
    """1.5 秒断流后回来，音频要跟着恢复发送，不能拿断流前的音频时钟一直丢。"""
    events = [(0.0, "video", 0, True)]
    for j in range(1, 71):
        events.append((j * 0.020, "audio", j * 20, True))
    events.append((3.0, "video", 9999, True))
    for j in range(71, 111):
        events.append((3.0 + (j - 70) * 0.020, "audio", j * 20, True))
    room, enc = _drive(tmp_path, monkeypatch, events, force_gap=True)
    audio = [w for w in enc.writes if w[0] == "audio"]
    assert len(audio) >= 105, f"断流后音频没恢复：只送了 {len(audio)}/110 包"
    base = room._global_base
    jumped = [w[1] - base for w in audio]
    assert max(jumped) < 2500, jumped[-5:]
    assert jumped[-1] - jumped[-2] < 30, jumped[-3:]


def test_media_clock_counts_cdn_burst_gap_as_elapsed_time(monkeypatch):
    """CDN 攒包会让到达间隔超过 1 秒；这属于正常直播突发，要计入输出时间轴。"""
    clock = FakeClock(1000.0)
    monkeypatch.setattr(nr, "time", clock)
    room = NativeRoom(10001, "a.flv", url="http://test/live.flv")
    room._media_last = clock.t
    room._media_clock = 100.0
    room._audio_clock = 120.0
    clock.advance(2.0)
    room._tick_media_clock()
    assert room._media_clock == pytest.approx(2100.0)
    assert room._audio_clock == pytest.approx(120.0)
    clock.advance(11.0)
    room._tick_media_clock()
    assert room._media_clock == pytest.approx(2100.0)
    assert room._audio_clock is None


def test_unpaced_source_keeps_legacy_audio_clock_and_disables_native_pacing(
        tmp_path, monkeypatch):
    """本地回放（BILIREC_TEST_NO_PACING）路径行为不变，原生 paced 关闭。"""
    events = [(0.0, "video", 0, True), (0.033, "video", 33, False),
              (0.066, "audio", 0, True)]
    room, enc = _drive(tmp_path, monkeypatch, events, paced=False)
    assert enc.start_kwargs == {"pacing": False}
    audio = [w for w in enc.writes if w[0] == "audio"]
    assert audio and audio[0][1] == room._global_base + 33
    assert room._video_out_ms == 33


def test_native_pacing_off_by_default_keeps_old_timeline():
    if not os.path.exists(ZC) or not av:
        pytest.skip("需要 zc_pipe 与 PyAV")
    pkt = _first_video_packet()
    env = {k: v for k, v in os.environ.items() if k != "BILIREC_NATIVE_PACING"}
    out = _run_pipe(env, pkt, duplicate=True)
    dur = _duration(out)
    assert dur > 15.0, f"非 pacing 应保留原行为（540 帧/30fps≈18s），实际 {dur:.2f}s"


def test_native_pacing_drops_duplicate_frames_by_wall_clock():
    if not os.path.exists(ZC) or not av:
        pytest.skip("需要 zc_pipe 与 PyAV")
    pkt = _first_video_packet()
    env = {**os.environ, "BILIREC_NATIVE_PACING": "1"}
    out = _run_pipe(env, pkt, duplicate=True)
    dur = _duration(out)
    assert 11.5 <= dur <= 12.5, f"1.5 倍重复源按墙钟丢帧后应约 12s，实际 {dur:.2f}s"
    frames = _decoded_count(out)
    assert abs(frames - dur * 30) <= 2, f"成片 {dur:.2f}s 却有 {frames} 帧"


def test_native_pacing_fills_video_gap_instead_of_shortening():
    if not os.path.exists(ZC) or not av:
        pytest.skip("需要 zc_pipe 与 PyAV")
    pkt = _first_video_packet()
    env = {**os.environ, "BILIREC_NATIVE_PACING": "1"}
    out = _run_pipe(env, pkt, duplicate=False, gap=(6000, 7500))
    dur = _duration(out)
    assert 11.5 <= dur <= 12.5, f"1.5 秒视频断档应补帧保持时间轴，实际 {dur:.2f}s"
    frames = _decoded_count(out)
    assert abs(frames - dur * 30) <= 2, f"补帧后 {dur:.2f}s 成片只有 {frames} 帧"


def test_native_pacing_counts_cdn_burst_gap_as_elapsed_time():
    """源把 1.5 秒的包攒成突发再发：这段墙钟时间不能被重置掉。"""
    if not os.path.exists(ZC) or not av:
        pytest.skip("需要 zc_pipe 与 PyAV")
    pkt = _first_video_packet()
    env = {**os.environ, "BILIREC_NATIVE_PACING": "1"}
    out = _run_pipe(env, pkt, burst_at=5.0, burst_for=1.5)
    dur = _duration(out)
    assert 11.5 <= dur <= 12.5, f"1.5 秒突发间隔后成片应仍约 12s，实际 {dur:.2f}s"
    frames = _decoded_count(out)
    assert abs(frames - dur * 30) <= 2, f"成片 {dur:.2f}s 却有 {frames} 帧"


def _first_video_packet():
    sample = _sample()
    with av.open(str(sample)) as container:
        vs = container.streams.video[0]
        as_ = container.streams.audio[0]
        packets = []
        for p in container.demux():
            if p.dts is None or p.pts is None:
                continue
            packets.append(("video" if p.stream.type == "video" else "audio",
                            bytes(p), int(p.pts * p.time_base * 1000),
                            bool(p.is_keyframe)))
        return (bytes(vs.codec_context.extradata),
                bytes(as_.codec_context.extradata), packets)


def _sample():
    path = os.path.join(tempfile.gettempdir(), "pacing_test_src.flv")
    if not os.path.exists(path) or os.path.getsize(path) < 100_000:
        if not shutil.which("ffmpeg"):
            pytest.skip("需要 ffmpeg")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
             "testsrc2=size=320x240:rate=30", "-f", "lavfi", "-i",
             "sine=frequency=440:sample_rate=48000", "-t", "12",
             "-c:v", "libx264", "-preset", "ultrafast", "-bf", "2", "-g", "30",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-f", "flv",
             "-y", path], check=True)
    return path


def _run_pipe(env, header, *, duplicate=False, gap=None, burst_at=None, burst_for=0.0):
    vex, aex, packets = header
    base = packets[0][2]
    config = bytes([1]) + struct.pack(
        "<IIIIIII", 320, 240, 30, 500000, len(vex), len(aex), 30) + vex + aex
    proc = subprocess.Popen([ZC], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, bufsize=0, env=env)
    out = []

    def drain():
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            out.append(chunk)

    reader = threading.Thread(target=drain)
    reader.start()
    t0 = time.monotonic()
    lock = threading.Lock()

    def send(data):
        with lock:
            proc.stdin.write(data)

    proc.stdin.write(config)
    vpkts = [p for p in packets if p[0] == "video"]
    apkts = [p for p in packets if p[0] == "audio"]

    def arrival_for(pts):
        target = t0 + pts / 1000.0
        if burst_at is not None and burst_for and pts >= burst_at * 1000.0:
            target = max(target, t0 + burst_at + burst_for)
        return target

    def video_feed():
        for i, (_typ, data, pts, key) in enumerate(vpkts):
            if gap and gap[0] <= pts < gap[1]:
                continue
            target = arrival_for(pts)
            if target > time.monotonic():
                time.sleep(target - time.monotonic())
            reps = range(2 if (duplicate and i % 2 == 0) else 1)
            for _ in reps:
                send(bytes([2]) + struct.pack("<qII", pts - base, len(data),
                                              1 if key else 0) + data)

    def audio_feed():
        for _typ, data, pts, _key in apkts:
            target = arrival_for(pts)
            if target > time.monotonic():
                time.sleep(target - time.monotonic())
            send(bytes([3]) + struct.pack("<qI", pts - base, len(data)) + data)

    tv = threading.Thread(target=video_feed)
    ta = threading.Thread(target=audio_feed)
    tv.start()
    ta.start()
    tv.join()
    ta.join()
    send(bytes([6]))
    proc.stdin.close()
    stderr = proc.stderr.read()
    proc.wait(timeout=60)
    reader.join(10)
    stats = stderr.decode("utf-8", "replace").strip().splitlines()[-1]
    assert "decode_fail=0" in stats, stats
    sent = sum(1 for p in vpkts if not (gap and gap[0] <= p[2] < gap[1]))
    sent += sum(1 for i, p in enumerate(vpkts)
                if duplicate and i % 2 == 0 and not (gap and gap[0] <= p[2] < gap[1]))
    assert "received=" + str(sent) in stats, stats
    return b"".join(out)


def _write_tmp(data):
    fd, path = tempfile.mkstemp(suffix=".flv")
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return path


def _duration(data):
    path = _write_tmp(data)
    try:
        with av.open(path) as container:
            return container.duration / 1_000_000 if container.duration else 0.0
    finally:
        os.unlink(path)


def _decoded_count(data):
    path = _write_tmp(data)
    try:
        with av.open(path) as container:
            return len(list(container.decode(video=0)))
    finally:
        os.unlink(path)
