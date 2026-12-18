"""场次生命周期：泵线程收尾、断流记账、优雅 EOF、开录前恢复。"""

import json
import threading
import time
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

import bilirec.native_room as nr
from _shared import flv_bytes
from bilirec import record, registry
from bilirec.native_room import NativeRoom


class FakeStdout:
    def __init__(self, chunks=()):
        self._chunks = list(chunks)
        self.reads = 0

    def read(self, _n):
        self.reads += 1
        return self._chunks.pop(0) if self._chunks else b""


class FakeTime:
    """只替换 native_room 命名空间里的 time；sleep/strftime 仍走标准库。"""

    def __init__(self, start=1000.0):
        import time as real

        self._real = real
        self.t = start

    def monotonic(self):
        return self.t

    def time(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds

    def __getattr__(self, name):
        return getattr(self._real, name)


class FakeEncoder:
    def __init__(self, width, height, fps=30, bitrate=0, stdout=None):
        self.width = width
        self.height = height
        self.dead = threading.Event()
        self.proc = None
        self.stdout = stdout or FakeStdout()
        self.closed = threading.Event()
        self.writes = []

    def start(self, **kwargs):
        pass

    def configure(self, *args, **kwargs):
        return True

    def reconfigure(self, *args, **kwargs):
        self.reconfigures = getattr(self, "reconfigures", [])
        self.reconfigures.append((args, kwargs))
        return True

    def note_output(self, *args):
        pass

    def write_video(self, *args):
        self.writes.append(args)
        return True

    def write_audio(self, *args):
        return True

    def stderr_text(self):
        return ""

    def close(self):
        self.closed.set()


class EncoderFactory:
    def __init__(self, stdout=None):
        self.instances = []
        self._stdout = stdout

    def __call__(self, *args, **kwargs):
        enc = FakeEncoder(*args, **kwargs)
        if self._stdout is not None:
            enc.stdout = self._stdout
        self.instances.append(enc)
        return enc


class StatsEncoder(FakeEncoder):
    """收尾 stderr 带 zc_pipe stats 的假编码器。"""

    def __init__(self, width, height, text="", exit_code=0):
        super().__init__(width, height)
        self.text = text
        self.exit_code = exit_code

    def stderr_text(self):
        return self.text


class FakeCodec:
    width = 1280
    height = 720
    extradata = b"\x01\x02"
    sample_rate = 48000
    frame_size = 1024


class FakeStream:
    type = "video"
    average_rate = 30
    guessed_rate = 30

    def __init__(self):
        self.codec_context = FakeCodec()


class FakePacket:
    def __init__(self, stream):
        self.dts = 0
        self.pts = 0
        self.time_base = Fraction(1, 1000)
        self.stream = stream
        self.is_keyframe = True

    def __bytes__(self):
        return b"\x17\x00"


class FakeContainer:
    """假的 av 容器：_open_stream 要的字段 + 可迭代 demux。"""

    def __init__(self, packets=0, after=None):
        self._stream = FakeStream()
        self.streams = SimpleNamespace(video=[self._stream], audio=[])
        self._packets = [FakePacket(self._stream) for _ in range(packets)]
        self._after = after
        self.entered = False

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc):
        return False

    def demux(self):
        yield from self._packets
        if self._after is not None:
            self._after()


class FlakyContainer(FakeContainer):
    """吐完包后抛断流异常，模拟同一场里的多次断开。"""

    def __init__(self, packets=1, after=None, fail_after=True):
        super().__init__(packets=packets, after=after)
        self._fail_after = fail_after

    def demux(self):
        yield from self._packets
        if self._after is not None:
            self._after()
        if self._fail_after:
            raise OSError("connection reset")


def _room(tmp_path, url="http://test/live.flv", **kwargs):
    out = str(tmp_path / "测试主播_10001_2026-12-14T10_00_00.flv")
    room = NativeRoom(10001, out, url=url, remark="测试主播", **kwargs)
    room._part = out + ".part"
    return room


def _stub_source(room, payload=None, packets=2):
    def fake_source():
        room._packets = packets
        room._last_packet_at = time.monotonic()
        if payload is not None:
            Path(room._part).write_bytes(payload)

    return fake_source


def _run_room(tmp_path, monkeypatch, payload=None, packets=2, **kwargs):
    calls = {"recover": []}
    monkeypatch.setattr(record, "recover",
                        lambda record_dir, log, room=None: calls["recover"].append(
                            (record_dir, room)) or [])
    room = _room(tmp_path, **kwargs)
    monkeypatch.setattr(room, "_resolve_danmaku_room", lambda: None)
    monkeypatch.setattr(room, "_source", _stub_source(room, payload, packets))
    room.run()
    return room, calls


def test_run_recovers_previous_part_once_before_recording(tmp_path, monkeypatch):
    room, calls = _run_room(tmp_path, monkeypatch, payload=flv_bytes([0, 1000]))
    assert Path(room.out).exists()
    assert calls["recover"] == [(str(tmp_path), 10001)], calls["recover"]


def test_recover_failure_only_warns_and_recording_goes_on(tmp_path, monkeypatch):
    def boom(record_dir, log, room=None):
        raise RuntimeError("recover 挂了")

    monkeypatch.setattr(record, "recover", boom)
    room = _room(tmp_path)
    monkeypatch.setattr(room, "_resolve_danmaku_room", lambda: None)
    monkeypatch.setattr(room, "_source",
                        _stub_source(room, flv_bytes([0, 1000])))
    room.run()
    assert Path(room.out).exists(), "开录前恢复失败不能挡住这一场"


def test_session_without_product_records_abort(tmp_path, monkeypatch):
    room, _calls = _run_room(tmp_path, monkeypatch, payload=None, packets=0)
    events = registry.read_events(str(tmp_path))
    assert not Path(room.out).exists()
    assert any(e["ev"] == registry.EV_ABORT for e in events), events
    assert registry.reconcile(events).unsealed == [], "0 文件场次不能留孤儿 open"
    assert not Path(room.out + ".broken").exists()


def test_preview_start_failure_does_not_break_recording(tmp_path, monkeypatch):
    room = _room(tmp_path, preview=True)
    monkeypatch.setattr(record, "recover", lambda *a, **k: [])
    monkeypatch.setattr(room, "_resolve_danmaku_room", lambda: None)

    def boom():
        raise OSError("address already in use")

    monkeypatch.setattr(room, "_start_preview", boom)
    monkeypatch.setattr(room, "_source",
                        _stub_source(room, flv_bytes([0, 1000])))
    room.run()
    assert Path(room.out).exists(), "preview 起不来不该打掉主录"
    assert room.server is None and room.source is None


def test_preview_feed_failure_is_not_a_pump_failure(tmp_path):
    payload = flv_bytes([0, 1000])
    room = _room(tmp_path)
    room.enc = FakeEncoder(1280, 720, stdout=FakeStdout([payload]))

    class BrokenSource:
        def feed(self, data):
            raise ValueError("预览解析炸了")

    room.source = BrokenSource()
    room._pump()
    assert room._pump_error is None, room._pump_error
    assert not room._fatal
    assert not room._stop.is_set()
    assert Path(room._part).read_bytes() == payload


class _BlockingStdout:
    """第一次 read 卡住，等测试在 close 之后放行一个 chunk。"""

    def __init__(self, chunk):
        self._chunk = chunk
        self.release = threading.Event()
        self._first = True

    def read(self, _n):
        if self._first:
            self._first = False
            self.release.wait(5.0)
            return self._chunk
        return b""


def test_pump_finishing_after_encoder_closed_does_not_taint_session(tmp_path,
                                                                   monkeypatch):
    monkeypatch.setattr(record, "recover", lambda *a, **k: [])
    stdout = _BlockingStdout(flv_bytes([0, 1000]))
    room = _room(tmp_path)
    monkeypatch.setattr(room, "_resolve_danmaku_room", lambda: None)
    room.enc = FakeEncoder(1280, 720, stdout=stdout)
    room._pump_thread = threading.Thread(target=room._pump, name="native-pump",
                                         daemon=True)
    room._pump_thread.start()

    seen = []
    room.on_sealed = seen.append
    monkeypatch.setattr(room, "_source", _stub_source(room, payload=None, packets=1))

    worker = threading.Thread(target=room.run, name="native-run", daemon=True)
    worker.start()
    assert room.enc.closed.wait(5.0), "run 没有走到编码器收尾"
    stdout.release.set()
    worker.join(10.0)
    assert not worker.is_alive()
    room._pump_thread.join(5.0)
    assert room._pump_error is None, f"泵线程晚退出被当成写盘失败：{room._pump_error}"
    assert Path(room.out).exists(), "好场次被封成了 .broken"
    assert not Path(room.out + ".broken").exists()
    assert seen and Path(room.out).exists()


def test_reconnect_clears_flag_and_closes_outage(tmp_path, monkeypatch):
    fake = FakeTime()
    monkeypatch.setattr(nr, "time", fake)
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    monkeypatch.setattr(nr, "NativeEncoder", EncoderFactory())
    room = _room(tmp_path)
    room._started = fake.t
    room._started_wall = fake.t
    room._pause = lambda seconds: fake.advance(seconds)
    offline = []
    monkeypatch.setattr(room, "_offline_confirmed",
                        lambda: (offline.append(1), False)[1])

    snapshot = {}

    def after():
        snapshot["reconnecting"] = room._reconnecting
        snapshot["health"] = room.health()
        snapshot["outages"] = list(room._outages)
        room._stop.set()

    container = FakeContainer(packets=1, after=after)
    opened = []

    def fake_open(url):
        opened.append(url)
        if len(opened) == 1:
            raise OSError("connection reset")
        return container

    monkeypatch.setattr(room, "_open", fake_open)
    room._source()

    assert room._reconnects == 1
    assert offline, "断流后要查一次下播状态"
    assert snapshot["reconnecting"] is False, "源恢复后 _reconnecting 没有复位"
    assert snapshot["health"]["reconnecting"] is False
    assert snapshot["outages"], "断流空档没有记账"
    assert snapshot["outages"][0]["seconds"] >= 1

    room._pump_thread.join(5.0)
    Path(room._part).write_bytes(flv_bytes([0, 1000]))
    room._completed = True
    room._seal()
    meta = json.loads(Path(room.out + ".meta.json").read_text(encoding="utf-8"))
    assert meta["outage_seconds"] >= 1, meta
    assert meta["outages"], meta


def test_resolution_change_keeps_single_file_and_reconfigures_decoder(tmp_path, monkeypatch):
    """源中途换分辨率：沿用输出画布，只换解码器，不结束这一场、不另起文件。"""
    fake = FakeTime()
    monkeypatch.setattr(nr, "time", fake)
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    factory = EncoderFactory()
    monkeypatch.setattr(nr, "NativeEncoder", factory)
    room = _room(tmp_path, output_width=1920, output_height=1080, output_fps=30)
    room._started = fake.t
    room._started_wall = fake.t
    room._pause = lambda seconds: fake.advance(seconds)
    monkeypatch.setattr(room, "_offline_confirmed", lambda: False)

    snapshot = {}

    def after():
        snapshot["params"] = room._params
        snapshot["canvas"] = room._canvas
        snapshot["completed"] = room._completed
        room._stop.set()

    c1 = FakeContainer(packets=1)
    c2 = FakeContainer(packets=2, after=after)
    seq = [(c1, 1280, 720, 30, b"avc720", b""),
           (c2, 1920, 1080, 30, b"avc1080", b"")]
    monkeypatch.setattr(room, "_open_stream", lambda: seq.pop(0))

    room._source()

    enc = factory.instances[0]
    assert len(factory.instances) == 1, "换分辨率不该另起编码器"
    assert (enc.width, enc.height) == (1920, 1080)
    assert (room.layer.width, room.layer.height) == (1920, 1080)
    assert enc.reconfigures == [((b"avc1080", 1920, 1080), {})], enc.reconfigures
    assert snapshot["params"] == (1920, 1080, b"avc1080")
    assert snapshot["canvas"] == (1920, 1080, 30)
    assert snapshot["completed"] is False, "换分辨率不该结束这一场"
    assert not room._fatal
    room._pump_thread.join(5.0)


def test_graceful_eof_on_live_stream_counts_as_reconnect(tmp_path, monkeypatch):
    fake = FakeTime()
    monkeypatch.setattr(nr, "time", fake)
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    monkeypatch.setattr(nr, "NativeEncoder", EncoderFactory())
    room = _room(tmp_path, url=None)
    room._started = fake.t
    room.duration = 0.4
    room._pause = lambda seconds: fake.advance(seconds)
    room._candidates = [
        {"url": "http://old/live.flv", "host": "old", "expires": 0, "qn": 400},
        {"url": "http://fresh/live.flv", "host": "fresh", "expires": 0, "qn": 400},
    ]
    room._candidate_index = 0
    room.url = "http://old/live.flv"
    offline = []
    monkeypatch.setattr(room, "_offline_confirmed",
                        lambda: (offline.append(1), False)[1])
    container = FakeContainer(packets=1)
    opened = []
    monkeypatch.setattr(room, "_open", lambda url: (opened.append(url), container)[1])

    room._source()

    assert room._reconnects == 1, "CDN 优雅 EOF 没算一次重连"
    assert room._reconnecting is True
    assert room._outage_started is None, "收尾要把当前断流空档关掉"
    assert room._outages and room._outages[-1]["seconds"] >= 0.4, room._outages
    assert opened == ["http://old/live.flv"]
    assert room.url == "http://fresh/live.flv", "优雅 EOF 后应换下一个候选"
    assert offline, "优雅 EOF 也要按直播状态判下播"
    assert room._completed is True
    room.stop()


def test_local_playback_eof_is_a_normal_end(tmp_path, monkeypatch):
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    monkeypatch.setattr(nr, "NativeEncoder", EncoderFactory())
    room = _room(tmp_path)
    room._started = time.monotonic()
    room._paced = False
    probes = []
    monkeypatch.setattr(room, "_offline_confirmed",
                        lambda: (probes.append(1), False)[1])
    container = FakeContainer(packets=0)
    monkeypatch.setattr(room, "_open_stream",
                        lambda: (container, 1280, 720, 30, b"\x01\x02", b""))

    worker = threading.Thread(target=room._source, name="native-source", daemon=True)
    worker.start()
    worker.join(2.0)
    try:
        assert not worker.is_alive(), "本地回放 EOF 后 _source 没有正常返回"
        assert room._completed is True, "本地回放结束要按正常结束"
        assert probes == [], "本地回放不该去查直播状态"
        assert room._reconnects == 0
    finally:
        room.stop()
        worker.join(2.0)


def test_encoder_nonzero_exit_marks_session_fatal(tmp_path):
    """zc_pipe 非 0 退出（2 协议错 / 3 全帧解码失败 / -15 被杀）不能封成成功产物。"""
    room = _room(tmp_path)
    enc = SimpleNamespace(exit_code=3, dead=threading.Event())
    room._note_enc_exit(enc)
    assert "exit=3" in room._fatal
    room._fatal = ""
    enc.exit_code = 0
    room._note_enc_exit(enc)
    assert room._fatal == ""
    enc.exit_code = None
    room._note_enc_exit(enc)
    assert room._fatal == ""
    room._fatal = "已有原因"
    enc.exit_code = -15
    room._note_enc_exit(enc)
    assert room._fatal == "已有原因", "不覆盖已有的 fatal 原因"


def test_end_log_reports_patch_counters(tmp_path, monkeypatch):
    """收尾日志要带 patch_sends/patch_mb，daemon 才看得到重复发送的规模。"""
    import bilirec.native_room as nr

    logged = []
    monkeypatch.setattr(nr, "log", lambda msg, level="INFO": logged.append(msg))
    monkeypatch.setattr(record, "recover", lambda *a, **k: [])
    room = _room(tmp_path)
    monkeypatch.setattr(room, "_resolve_danmaku_room", lambda: None)
    monkeypatch.setattr(room, "_source",
                        _stub_source(room, flv_bytes([0, 1000]), packets=1))
    room._patch_sends = 3
    room._patch_bytes = 2 * 1024 * 1024
    room.run()
    end = [line for line in logged if line.startswith("[10001] native: 结束")]
    assert end and "patch_sends=3" in end[-1] and "patch_mb=2.0" in end[-1], logged
    assert "packets=1" in end[-1], logged


def test_end_log_reports_danmaku_drop_breakdown(tmp_path, monkeypatch):
    """收尾日志和状态接口都要给出弹幕丢弃原因，才能验证轨道容量改造的效果。"""
    from bilirec.render import DanmakuLayer

    logged = []
    monkeypatch.setattr(nr, "log", lambda msg, level="INFO": logged.append(msg))
    monkeypatch.setattr(record, "recover", lambda *a, **k: [])
    room = _room(tmp_path)
    monkeypatch.setattr(room, "_resolve_danmaku_room", lambda: None)
    monkeypatch.setattr(room, "_source",
                        _stub_source(room, flv_bytes([0, 1000]), packets=1))
    layer = DanmakuLayer(1280, 720, max_active=2)
    layer.dropped, layer.dropped_lane = 6, 3
    layer.dropped_cap, layer.dropped_fixed = 2, 1
    room._layer = layer
    room.run()
    end = [line for line in logged if line.startswith("[10001] native: 结束")]
    assert end and (
        "dm_dropped=6 dm_drop_lane=3 dm_drop_cap=2 dm_drop_fixed=1" in end[-1]
    ), logged
    extra = room.status_extra()
    assert extra["danmaku_dropped"] == 6
    assert extra["danmaku_dropped_lane"] == 3
    assert extra["danmaku_dropped_cap"] == 2
    assert extra["danmaku_dropped_fixed"] == 1


def test_end_log_reads_stats_after_encoder_close(tmp_path, monkeypatch):
    """收尾 stats 在 close() 之后才可读：先读 stderr 会拿到空串，daemon 看不到计数。"""
    import bilirec.native_room as nr

    logged = []
    monkeypatch.setattr(nr, "log", lambda msg, level="INFO": logged.append(msg))
    monkeypatch.setattr(record, "recover", lambda *a, **k: [])
    room = _room(tmp_path)
    monkeypatch.setattr(room, "_resolve_danmaku_room", lambda: None)
    monkeypatch.setattr(room, "_source",
                        _stub_source(room, flv_bytes([0, 1000]), packets=1))

    class AfterCloseEnc(FakeEncoder):
        text = ""

        def close(self):
            super().close()
            self.text = "frames=1 patch_drop=0 patch_miss=0"

        def stderr_text(self):
            return self.text

    room.enc = AfterCloseEnc(1280, 720)
    room.run()
    stderr_lines = [line for line in logged if line.startswith("[10001] native: stderr")]
    assert stderr_lines and "patch_miss=0" in stderr_lines[-1], logged
    end = [line for line in logged if line.startswith("[10001] native: 结束")]
    assert end and "patch_sends=0 patch_mb=0.0" in end[-1], logged


def test_sporadic_decode_failure_is_recorded_not_fatal(tmp_path, monkeypatch):
    """偶发坏帧不能误杀健康录制：照常封口，但失败计数要进 meta/health/日志。"""
    logged = []
    monkeypatch.setattr(nr, "log", lambda msg, level="INFO": logged.append(msg))
    monkeypatch.setattr(record, "recover", lambda *a, **k: [])
    room = _room(tmp_path)
    monkeypatch.setattr(room, "_resolve_danmaku_room", lambda: None)
    monkeypatch.setattr(room, "_source",
                        _stub_source(room, flv_bytes([0, 1000]), packets=2))
    room.enc = StatsEncoder(
        1280, 720, "frames=2 encoded=2 decode_fail=1 encode_fail=0 write_fail=0 "
                   "received=3 patch_drop=0 uv_drop=0 patch_limit=256 uv_limit=64 "
                   "patch_miss=0 uv_miss=0 patch_alloc_fail=0")
    room.run()

    assert not room._fatal
    assert Path(room.out).exists() and not Path(room.out + ".broken").exists()
    meta = json.loads(Path(room.out + ".meta.json").read_text(encoding="utf-8"))
    assert meta["decode_fail"] == 1, meta
    assert meta["received"] == 3 and meta["encoded"] == 2, meta
    assert meta.get("fatal_reason") is None and not meta.get("salvaged")
    assert room.health()["decode_fail"] == 1
    assert room.status_extra()["decode_fail"] == 1
    assert any("decode_fail=1" in line for line in logged), logged


def test_sustained_partial_decode_failure_is_not_sealed_as_success(tmp_path, monkeypatch):
    """30 好帧 + 90 坏帧：编码器 exit 3 后不能按正常场封口，计数和原因要留痕。"""
    monkeypatch.setattr(record, "recover", lambda *a, **k: [])
    room = _room(tmp_path)
    monkeypatch.setattr(room, "_resolve_danmaku_room", lambda: None)
    monkeypatch.setattr(room, "_source",
                        _stub_source(room, flv_bytes([0, 1000]), packets=2))
    room.enc = StatsEncoder(
        1280, 720, "frames=30 encoded=30 decode_fail=90 encode_fail=0 write_fail=0 "
                   "received=120 patch_drop=0 uv_drop=0 patch_limit=256 uv_limit=64 "
                   "patch_miss=0 uv_miss=0 patch_alloc_fail=0", exit_code=3)
    room.run()

    assert "exit=3" in room._fatal
    meta = json.loads(Path(room.out + ".meta.json").read_text(encoding="utf-8"))
    assert meta["decode_fail"] == 90 and meta["received"] == 120, meta
    assert meta["fatal_reason"] and "exit=3" in meta["fatal_reason"]
    assert meta.get("salvaged") is True
    assert room._salvaged is True, "异常场次只能走截尾抢救，不能伪装成正常封口"


def test_exit_zero_with_majority_decode_failures_is_marked_fatal(tmp_path, monkeypatch):
    """旧二进制 exit 0 但失败帧占多数：Python 侧兜底判 fatal，不能正常封口。"""
    monkeypatch.setattr(record, "recover", lambda *a, **k: [])
    room = _room(tmp_path)
    monkeypatch.setattr(room, "_resolve_danmaku_room", lambda: None)
    monkeypatch.setattr(room, "_source",
                        _stub_source(room, flv_bytes([0, 1000]), packets=2))
    room.enc = StatsEncoder(
        1280, 720, "frames=30 encoded=30 decode_fail=90 encode_fail=0 write_fail=0 "
                   "received=120 patch_drop=0 uv_drop=0 patch_limit=256 uv_limit=64 "
                   "patch_miss=0 uv_miss=0 patch_alloc_fail=0", exit_code=0)
    room.run()

    assert "持续解码失败" in room._fatal
    meta = json.loads(Path(room.out + ".meta.json").read_text(encoding="utf-8"))
    assert meta["fatal_reason"] and "持续解码失败" in meta["fatal_reason"]
    assert meta.get("salvaged") is True


@pytest.mark.parametrize("fail_field", ["encode_fail", "write_fail"])
def test_exit_zero_with_majority_output_failures_is_marked_fatal(
        tmp_path, monkeypatch, fail_field):
    """旧二进制 exit 0 但编码/写出失败占多数：Python 侧兜底判 fatal，不能正常封口。"""
    monkeypatch.setattr(record, "recover", lambda *a, **k: [])
    room = _room(tmp_path)
    monkeypatch.setattr(room, "_resolve_danmaku_room", lambda: None)
    monkeypatch.setattr(room, "_source",
                        _stub_source(room, flv_bytes([0, 1000]), packets=2))
    stats = {
        "frames": 30, "encoded": 0, "decode_fail": 0,
        "encode_fail": 0, "write_fail": 0, "received": 30,
    }
    stats[fail_field] = 30
    text = " ".join(f"{k}={v}" for k, v in stats.items()) + (
        " patch_drop=0 uv_drop=0 patch_limit=256 uv_limit=64 "
        "patch_miss=0 uv_miss=0 patch_alloc_fail=0")
    room.enc = StatsEncoder(1280, 720, text, exit_code=0)
    room.run()

    assert "持续编码/写出失败" in room._fatal
    meta = json.loads(Path(room.out + ".meta.json").read_text(encoding="utf-8"))
    assert meta["fatal_reason"] and "持续编码/写出失败" in meta["fatal_reason"]
    assert meta[fail_field] == 30, meta
    assert meta.get("salvaged") is True


def test_outage_closes_on_first_media_packet_not_on_open(tmp_path, monkeypatch):
    """open 成功但没媒体包不算恢复：空档延续到下一个真正出包的连接，短空档也记。"""
    fake = FakeTime()
    monkeypatch.setattr(nr, "time", fake)
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    monkeypatch.setattr(nr, "NativeEncoder", EncoderFactory())
    room = _room(tmp_path)
    room._started = fake.t
    room._started_wall = fake.t
    room._pause = lambda seconds: fake.advance(seconds)
    monkeypatch.setattr(room, "_offline_confirmed", lambda: False)

    seen = {}

    def after_empty():
        seen["started_after_open"] = room._outage_started is not None
        seen["outages_after_open"] = list(room._outages)

    empty = FakeContainer(packets=0, after=after_empty)

    def after_last():
        seen["outages_after_media"] = list(room._outages)
        seen["started_after_media"] = room._outage_started
        room.stop()

    last = FakeContainer(packets=1, after=after_last)
    seq = [OSError("connect refused"), empty, last]

    def fake_open_stream():
        item = seq.pop(0)
        if isinstance(item, Exception):
            raise item
        return item, 1280, 720, 30, b"\x01\x02", b""

    monkeypatch.setattr(room, "_open_stream", fake_open_stream)

    room._source()

    assert seen["started_after_open"] is True, "open 成功、尚无媒体包就把空档关了"
    assert seen["outages_after_open"] == []
    assert seen["started_after_media"] is None
    assert [o["seconds"] for o in seen["outages_after_media"]] == [1.5], seen
    assert room._reconnects == 2
    assert room._outage_started is None


def test_outage_starts_at_last_written_media_when_source_stalls(tmp_path, monkeypatch):
    """源停包到读超时之间的几秒也是缺口：空档要从最后一包媒体写成时算起。"""
    fake = FakeTime()
    monkeypatch.setattr(nr, "time", fake)
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    monkeypatch.setattr(nr, "NativeEncoder", EncoderFactory())
    room = _room(tmp_path)
    room._started = fake.t
    room._started_wall = fake.t
    room._pause = lambda seconds: fake.advance(seconds)
    monkeypatch.setattr(room, "_offline_confirmed", lambda: False)

    class StallThenDrop(FakeContainer):
        def demux(self):
            yield from self._packets
            fake.advance(3.0)
            raise OSError("read timed out")

    last = FakeContainer(packets=1, after=room.stop)
    seq = [StallThenDrop(packets=1), last]

    def fake_open_stream():
        return seq.pop(0), 1280, 720, 30, b"\x01\x02", b""

    monkeypatch.setattr(room, "_open_stream", fake_open_stream)

    room._source()

    assert room._reconnects == 1
    assert room._outages == [{"from": 1000.0, "seconds": 3.5}], room._outages
    assert room._outage_started is None


def test_offline_during_outage_closes_short_outage(tmp_path, monkeypatch):
    """断流中确认下播：收尾要关掉当前空档，不足 1 秒也要记。"""
    fake = FakeTime()
    monkeypatch.setattr(nr, "time", fake)
    room = _room(tmp_path)
    room._started = fake.t
    room._started_wall = fake.t
    monkeypatch.setattr(room, "_open_stream", lambda: (_ for _ in ()).throw(
        OSError("offline")))

    def confirm_offline():
        fake.advance(0.4)
        return True

    monkeypatch.setattr(room, "_offline_confirmed", confirm_offline)

    room._source()

    assert room.ended_by_offline is True and room._completed is True
    assert room._outage_started is None
    assert [o["seconds"] for o in room._outages] == [0.4], room._outages


def test_stop_during_outage_closes_short_outage(tmp_path, monkeypatch):
    """断流中 stop：不能把最后一段空档漏记。"""
    fake = FakeTime()
    monkeypatch.setattr(nr, "time", fake)
    room = _room(tmp_path)
    room._started = fake.t
    room._started_wall = fake.t
    monkeypatch.setattr(room, "_open_stream", lambda: (_ for _ in ()).throw(
        OSError("connect refused")))
    monkeypatch.setattr(room, "_offline_confirmed", lambda: False)

    def pause(_seconds):
        fake.advance(0.3)
        room.stop()

    room._pause = pause
    room._source()

    assert room._outage_started is None
    assert [o["seconds"] for o in room._outages] == [0.3], room._outages


def test_fail_session_closes_open_outage(tmp_path):
    room = _room(tmp_path)
    room._mark_outage()
    room._outage_started -= 0.5
    room._fail_session("boom")

    assert room._outage_started is None
    assert [o["seconds"] for o in room._outages] == [0.5], room._outages
    assert room._fatal and room._stop.is_set()


def test_repeated_outages_are_each_recorded_on_recovery(tmp_path, monkeypatch):
    """连续多次断开/恢复：每段空档各自记账、时长准确，reconnects 与 outages 一致。"""
    fake = FakeTime()
    monkeypatch.setattr(nr, "time", fake)
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    monkeypatch.setattr(nr, "NativeEncoder", EncoderFactory())
    room = _room(tmp_path)
    room._started = fake.t
    room._started_wall = fake.t
    pauses = iter([0.5, 0.3, 0.7])
    room._pause = lambda _seconds: fake.advance(next(pauses))
    monkeypatch.setattr(room, "_offline_confirmed", lambda: False)

    flaky = [FlakyContainer(packets=1) for _ in range(3)]
    last = FakeContainer(packets=1, after=room.stop)
    seq = list(flaky) + [last]

    def fake_open_stream():
        return seq.pop(0), 1280, 720, 30, b"\x01\x02", b""

    monkeypatch.setattr(room, "_open_stream", fake_open_stream)

    room._source()

    assert room._reconnects == 3
    assert [o["seconds"] for o in room._outages] == [0.5, 0.3, 0.7], room._outages
    assert sum(o["seconds"] for o in room._outages) == 1.5
    assert room._outage_started is None
    assert room._packets == 4
    assert room._reconnecting is False


def test_reconnect_with_resolution_change_keeps_outage_and_reconfigure(
        tmp_path, monkeypatch):
    """断流重连恰好遇到换分辨率：RECONFIG 继续生效，空档仍按首个媒体包收口。"""
    fake = FakeTime()
    monkeypatch.setattr(nr, "time", fake)
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    factory = EncoderFactory()
    monkeypatch.setattr(nr, "NativeEncoder", factory)
    room = _room(tmp_path, output_width=1920, output_height=1080, output_fps=30)
    room._started = fake.t
    room._started_wall = fake.t
    room._pause = lambda seconds: fake.advance(seconds)
    monkeypatch.setattr(room, "_offline_confirmed", lambda: False)

    c1 = FlakyContainer(packets=1)
    c2 = FakeContainer(packets=2, after=room.stop)
    seq = [(c1, 1280, 720, 30, b"avc720", b""),
           (c2, 1920, 1080, 30, b"avc1080", b"")]

    def fake_open_stream():
        return seq.pop(0)

    monkeypatch.setattr(room, "_open_stream", fake_open_stream)

    room._source()

    enc = factory.instances[0]
    assert enc.reconfigures == [((b"avc1080", 1920, 1080), {})]
    assert room._outages and room._outages[0]["seconds"] == 0.5, room._outages
    assert room._outage_started is None
    assert not room._fatal
    room._pump_thread.join(5.0)


def test_empty_eof_connections_do_not_cancel_offline_probe(tmp_path, monkeypatch):
    """下播后源还接受连接但只回 FLV 前缀就 EOF：每次 open 成功不能作废探活。"""
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    monkeypatch.setattr(nr, "NativeEncoder", EncoderFactory())
    room = _room(tmp_path)
    room._new_layer = lambda width, height, scale: SimpleNamespace(
        width=width, height=height
    )
    room._live_state = lambda: False
    room._advance_candidate = lambda: None
    room._pause = lambda seconds: time.sleep(0.01)
    attempts = []

    def empty_connection():
        attempts.append(1)
        return FakeContainer(packets=0), 1280, 720, 30, b"\x01\x02", b""

    monkeypatch.setattr(room, "_open_stream", empty_connection)
    worker = threading.Thread(target=room._source, name="native-source", daemon=True)
    worker.start()
    worker.join(3.0)
    try:
        assert not worker.is_alive(), "空 EOF 重连让下播探活永远确认不了"
        assert room.ended_by_offline is True
    finally:
        room.stop()
        worker.join(2.0)


def test_reconnect_resets_offline_probe_state(tmp_path, monkeypatch):
    """源重新连上要清掉上一轮下播判定并作废旧 probe。"""
    fake = FakeTime()
    monkeypatch.setattr(nr, "time", fake)
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    monkeypatch.setattr(nr, "NativeEncoder", EncoderFactory())
    room = _room(tmp_path)
    room._started = fake.t
    room._started_wall = fake.t
    room._offline_hits = 1
    room._probe_generation = 7
    room._probing = True
    container = FakeContainer(packets=1, after=room.stop)

    def fake_open_stream():
        return container, 1280, 720, 30, b"\x01\x02", b""

    monkeypatch.setattr(room, "_open_stream", fake_open_stream)

    room._source()

    assert room._offline_hits == 0
    assert room._probe_generation == 8
    assert room._probing is False


def test_status_metrics_log_includes_room(tmp_path, monkeypatch):
    """多房间并行时 status 指标必须带 room，否则无法按房间归属性能数据。"""
    room = _room(tmp_path)
    room.enc = SimpleNamespace(proc=SimpleNamespace(pid=4242))
    room._packets = 12
    room._bytes = 3456

    class _Stop:
        def __init__(self):
            self.calls = 0

        def wait(self, _timeout):
            self.calls += 1
            return self.calls > 1

    room._stop = _Stop()

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(
            stdout="1024 00:00:10" if "rss=,time=" in cmd else "2048")

    monkeypatch.setattr(nr.subprocess, "run", fake_run)
    logs = []
    monkeypatch.setattr(nr, "log", lambda m, level="INFO": logs.append(m))
    room._status()
    assert any(
        m.startswith("[10001] native: status rss=1MB cpu=")
        and "packets=12" in m and "bytes=3456" in m
        for m in logs), logs


def test_heavy_live_modules_are_not_imported_until_live():
    """空闲 daemon 不应为 PyAV/渲染/弹幕常驻几十 MB 依赖。"""
    import subprocess
    import sys

    code = (
        "import sys; from bilirec.native_room import NativeRoom; "
        "NativeRoom(10001, '/tmp/x.flv', remark='x'); "
        "print(*(name in sys.modules for name in "
        "('av', 'bilirec.render', 'bilirec.danmaku', 'numpy', 'PIL')))"
    )
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run([sys.executable, "-c", code], cwd=root,
                         capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False False False False False", out.stdout


def test_danmaku_import_failure_only_disables_danmaku(tmp_path, monkeypatch):
    import sys

    room = _room(tmp_path)
    monkeypatch.delenv("BILIREC_TEST_NO_DANMAKU", raising=False)
    monkeypatch.setitem(sys.modules, "bilirec.danmaku", None)
    logs = []
    monkeypatch.setattr(nr, "log", lambda m, level="INFO": logs.append(m))
    room._start_danmaku()
    assert room.dm is None
    assert any("弹幕没起来" in m for m in logs), logs


def test_start_danmaku_uses_lazily_loaded_module(tmp_path, monkeypatch):
    import sys
    import types

    calls = []

    class _Client:
        def __init__(self, room, on_event, **kwargs):
            calls.append((room, kwargs))
            self.started = False

        def start(self):
            self.started = True

        def stop(self):
            pass

    fake = types.ModuleType("bilirec.danmaku")
    fake.DanmakuClient = _Client
    fake.DanmakuRuntime = lambda name: name
    monkeypatch.setitem(sys.modules, "bilirec.danmaku", fake)
    monkeypatch.delenv("BILIREC_TEST_NO_DANMAKU", raising=False)
    room = _room(tmp_path)
    room._danmaku_room = 10001
    room._start_danmaku()
    assert room.dm is not None and room.dm.started is True
    assert calls and calls[0][0] == 10001
