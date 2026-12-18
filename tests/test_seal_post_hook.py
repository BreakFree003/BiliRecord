"""封口后必须真的触发后处理：daemon 建了 postprocess 却不传给 NativeRoom 时，
post_enabled=true 等于没开。"""

import json
import os
from pathlib import Path

from _shared import flv_bytes
from bilirec import config as config_mod
from bilirec import daemon as dm
from bilirec.native_room import NativeRoom


def _room(tmp_path, **kwargs):
    out = str(tmp_path / "测试主播_10001_2026-12-14T10_00_00.flv")
    room = NativeRoom(10001, out, remark="测试主播", **kwargs)
    room._part = out + ".part"
    room._started = 100.0
    room._started_wall = 1_700_000_000.0
    Path(room._part).write_bytes(flv_bytes([0, 40, 80]))
    room._completed = True
    room._fatal = None
    room._pump_error = None
    room._packets = 3
    room._reconnects = 0
    return room, out


def test_sealed_fires_callback_with_contract_info(tmp_path, monkeypatch):
    seen = []
    room, out = _room(tmp_path, on_sealed=seen.append)
    room._seal()
    assert len(seen) == 1, "封口成功后没有回调，post_enabled 等于没开"
    info = seen[0]
    assert info["file"] == os.path.abspath(out)
    assert info["room"] == "10001"
    assert "T" in info["started"]
    assert info["duration"].isdigit()


def test_unrecoverable_seal_does_not_fire_callback(tmp_path):
    """救不回来的坏段不触发后处理；能救回来的场次现在会封口并触发，见
    tests/test_fatal_salvage.py。"""
    seen = []
    room, out = _room(tmp_path, on_sealed=seen.append)
    Path(room._part).write_bytes(b"FLV" + b"\x00" * 20)  # 一条完整 tag 都没有
    room._completed = False
    room._seal()
    assert seen == [], "坏段不该触发后处理"
    assert Path(out + ".broken").exists()


def test_callback_error_does_not_break_sealing(tmp_path):
    def boom(info):
        raise RuntimeError("后处理炸了")

    room, out = _room(tmp_path, on_sealed=boom)
    room._seal()
    assert Path(out).exists(), "回调抛异常不能影响封口结果"


def test_daemon_passes_post_runner_to_native_room(monkeypatch, tmp_path):
    captured = {}

    class FakeRoom:
        def __init__(self, room, out, duration, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("bilirec.native_room.NativeRoom", FakeRoom)
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=True,
                            post_config="")
    cfg.room_list = [config_mod.Room(10001, "测试主播")]
    dm.Daemon(cfg)
    assert callable(captured.get("on_sealed")), \
        "daemon 建了 postprocess 却没传给 NativeRoom，后处理永远不触发"


def test_daemon_no_hook_when_post_disabled(monkeypatch, tmp_path):
    captured = {}

    class FakeRoom:
        def __init__(self, room, out, duration, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("bilirec.native_room.NativeRoom", FakeRoom)
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = [config_mod.Room(10001, "测试主播")]
    dm.Daemon(cfg)
    assert captured.get("on_sealed") is None


def test_post_thread_registered_for_shutdown_wait(monkeypatch, tmp_path):
    """后处理线程要登记进 record 的钩子表，否则进程收尾时会被直接丢掉。"""
    import threading
    import time

    from bilirec import record as record_mod
    from bilirec.post import job

    release = threading.Event()
    started = threading.Event()

    def fake_job(*args, **kwargs):
        started.set()
        release.wait(5)
        return {}

    monkeypatch.setattr(job, "run_job", fake_job)
    monkeypatch.setattr(record_mod, "_hooks", [])
    video = tmp_path / "测试主播_10001_2026-12-14T10_00_00.flv"
    video.write_bytes(flv_bytes([0, 1000]))

    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=True,
                            post_config="")
    cfg.room_list = [config_mod.Room(10001, "测试主播")]
    hook = dm.Daemon(cfg)._post_runner("10001", "测试主播")
    assert hook is not None
    hook({"file": str(video), "room": "10001",
          "started": "2026-12-14T10:00:00", "duration": "1"})
    assert started.wait(2.0)
    active = record_mod.active_hooks()
    assert any(name.startswith("post-") for name in active), "后处理线程没有登记，收尾时不会等它"
    assert record_mod._hooks, "钩子表是空的，线程结束后没处注销"
    release.set()
    deadline = time.monotonic() + 3
    while record_mod._hooks and time.monotonic() < deadline:
        time.sleep(0.01)
    assert record_mod.active_hooks() == []
    assert record_mod._hooks == [], "线程结束后没有注销，钩子表会随场次增长"


def test_wait_hooks_reports_threads_still_running():
    """收尾等不完的后处理必须被报出来，否则「上传传到一半进程没了」查不到。"""
    import threading

    from bilirec import record as record_mod

    release = threading.Event()
    worker = threading.Thread(target=lambda: release.wait(10), name="post-10001",
                              daemon=True)
    record_mod.register_hook_thread(worker)
    worker.start()
    try:
        assert record_mod.wait_hooks(timeout=0.2) == ["post-10001"]
    finally:
        release.set()
        worker.join(5)
    assert record_mod.wait_hooks(timeout=0.2) == [], "线程结束后不该再报"


def test_daemon_drains_post_before_exit(monkeypatch, tmp_path):
    """收尾要等封口触发的后处理跑完，否则正在传的稿件被直接丢掉。"""
    import threading

    from bilirec import daemon as dm
    from bilirec import record as record_mod

    monkeypatch.setattr(dm, "SHUTDOWN_BUDGET", 5.0)
    finished = []
    release = threading.Event()

    def job():
        release.wait(3)
        finished.append("done")

    worker = threading.Thread(target=job, name="post-10001", daemon=True)
    record_mod.register_hook_thread(worker)
    worker.start()

    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = []
    d = dm.Daemon(cfg)
    threading.Timer(0.3, release.set).start()
    d._drain_post()
    assert finished == ["done"], "后处理还没跑完就退出了"


def test_sealed_duration_comes_from_the_file_not_the_clock(tmp_path):
    """封口报的时长按文件算：墙钟会把断流空档算进去，实测差过 150 秒。"""
    import time as time_mod

    out = str(tmp_path / "测试主播_10001_2026-12-14T10_00_00.flv")
    room = NativeRoom(10001, out, remark="测试主播", on_sealed=lambda info: seen.append(info))
    room._part = out + ".part"
    room._started = time_mod.monotonic() - 394.0   # 墙钟说录了 394 秒
    room._started_wall = 1_700_000_000.0
    Path(room._part).write_bytes(flv_bytes([0, 80_000, 160_000]))  # 文件只有 160 秒
    room._completed = True
    room._fatal = None
    room._pump_error = None
    room._packets = 3
    room._reconnects = 0
    seen = []
    room.on_sealed = seen.append
    room._seal()
    assert seen[0]["duration"] == "160", seen[0]["duration"]


def test_duration_unknown_does_not_fall_back_to_wall_clock(tmp_path):
    """文件测不出时长就记 0 + duration_source=unknown，不能悄悄用墙钟。"""
    import time as time_mod

    seen = []
    out = str(tmp_path / "测试主播_10001_2026-12-14T10_00_00.flv")
    room = NativeRoom(10001, out, remark="测试主播")
    room.on_sealed = seen.append
    room._part = out + ".part"
    room._started = time_mod.monotonic() - 394.0   # 墙钟 394 秒，文件读不出时长
    room._started_wall = 1_700_000_000.0
    Path(room._part).write_bytes(b"FLV" + b"\x00" * 32)
    room._completed = True
    room._fatal = None
    room._pump_error = None
    room._packets = 3
    room._reconnects = 0

    room._seal()

    assert Path(out).exists()
    assert seen and seen[0]["duration"] == "0", seen
    meta = json.loads(Path(out + ".meta.json").read_text(encoding="utf-8"))
    assert meta["duration_sec"] == 0
    assert meta["duration_source"] == "unknown"


def test_sealed_info_carries_the_cancel_event(tmp_path):
    """复播取消要能传到后处理：info 里的 cancel 就是这一场的取消事件。"""
    import threading

    ev = threading.Event()
    seen = []
    room, _out = _room(tmp_path, on_sealed=seen.append, cancel=ev)
    room._seal()
    assert seen and seen[0]["cancel"] is ev
    room.request_cancel()
    assert ev.is_set()
