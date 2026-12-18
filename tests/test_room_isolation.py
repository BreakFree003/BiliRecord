"""跨房间故障隔离：一个房间的异常不能拖垮或跳过其他房间。"""

import threading
import time
from pathlib import Path

from bilirec import config as config_mod
from bilirec import daemon as dm
from bilirec import record


def _daemon(tmp_path):
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = []
    return dm.Daemon(cfg)


class _Worker:
    def __init__(self, room, remark, port, health=None):
        self.room = room
        self.remark = remark
        self.port = port
        self.ended_by_offline = False
        self.started = False
        self.stopped = False
        self.pipeline = self
        self._health = health
        self.finished = None
        self.blocked = False
        self.cleared = False

    def is_alive(self):
        return True

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def health(self):
        if isinstance(self._health, Exception):
            raise self._health
        return self._health or {
            "recording": False, "tick_age": None, "frames": 0,
            "reconnecting": False,
        }

    def finish_session(self, reason="ended"):
        self.finished = reason

    def block_sessions(self):
        self.blocked = True

    def clear_disk_full(self):
        self.cleared = True

    def disk_full(self):
        return False

    def unblock_sessions(self):
        self.blocked = False


class _DeadWorker(_Worker):
    def __init__(self, room, remark, port):
        super().__init__(room, remark, port)
        self.started = False

    def is_alive(self):
        return False


def test_watchdog_error_in_one_room_does_not_skip_other_rooms(tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    broken = _Worker(10001, "坏了", 19170, health=RuntimeError("health boom"))
    stuck = _Worker(8888, "卡住", 19172, health={
        "recording": True, "tick_age": 999.0, "frames": 3,
        "reconnecting": False,
    })
    daemon.slots = [dm._Slot(broken), dm._Slot(stuck)]
    logs = []
    monkeypatch.setattr(dm, "log", lambda m, level="INFO": logs.append((m, level)))
    daemon._check_workers(time.monotonic())
    assert stuck.stopped, "前一个房间 health 抛错后，后面的卡死房间没被检查"
    assert any("health boom" in m and lv == "WARN" for m, lv in logs)


def test_spawn_failure_in_one_room_does_not_block_other_room_restart(
    tmp_path, monkeypatch
):
    daemon = _daemon(tmp_path)
    dead_a = _DeadWorker(10001, "甲", 19170)
    dead_b = _DeadWorker(8888, "乙", 19172)
    daemon.slots = [dm._Slot(dead_a), dm._Slot(dead_b)]
    spawned = []

    def fake_spawn(room, remark, port):
        if room == 10001:
            raise OSError("spawn boom")
        worker = _Worker(room, remark, port)
        spawned.append(room)
        return worker

    monkeypatch.setattr(daemon, "_spawn", fake_spawn)
    logs = []
    monkeypatch.setattr(dm, "log", lambda m, level="INFO": logs.append((m, level)))
    now = time.monotonic()
    daemon._restart_dead(now)
    assert spawned == [8888], "一个房间启动失败后，另一个房间也没被重拉"
    assert daemon.slots[1].worker is not dead_b
    assert daemon.slots[0].worker is dead_a
    assert daemon.slots[0].retry_at > now, "失败房间要排重试，不能每轮空转"
    assert any("spawn boom" in m for m, _lv in logs)


def test_disk_block_attempts_every_room_when_one_finish_raises(tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    bad = _Worker(10001, "甲", 19170)
    good = _Worker(8888, "乙", 19172)

    def fail_finish(reason="ended"):
        raise RuntimeError("finish boom")

    bad.finish_session = fail_finish
    daemon.slots = [dm._Slot(bad), dm._Slot(good)]
    logs = []
    monkeypatch.setattr(dm, "log", lambda m, level="INFO": logs.append((m, level)))
    daemon._block_on_disk(daemon.workers, "磁盘满")
    assert daemon._disk_low
    assert good.finished == "disk" and good.blocked and good.cleared
    assert any("finish boom" in m for m, _lv in logs)


def test_disk_signal_error_in_one_room_does_not_crash_check(tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    bad = _Worker(10001, "甲", 19170)
    good = _Worker(8888, "乙", 19172)
    bad.disk_full = lambda: (_ for _ in ()).throw(RuntimeError("disk boom"))
    daemon.slots = [dm._Slot(bad), dm._Slot(good)]
    logs = []
    monkeypatch.setattr(dm, "log", lambda m, level="INFO": logs.append((m, level)))
    daemon._check_disk(now=time.monotonic())
    assert any("disk boom" in m for m, _lv in logs)


def test_stop_continues_other_workers_when_one_stop_raises(tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    bad = _Worker(10001, "甲", 19170)
    good = _Worker(8888, "乙", 19172)

    def fail_stop():
        raise RuntimeError("stop boom")

    bad.stop = fail_stop
    daemon.slots = [dm._Slot(bad), dm._Slot(good)]
    drained = []
    monkeypatch.setattr(daemon, "_drain_post",
                        lambda timeout=None: drained.append(timeout))
    monkeypatch.setattr(dm, "log", lambda m, level="INFO": None)
    daemon.stop()
    assert good.stopped, "一个 worker 停止抛错后，后面的 worker 没被停"
    assert drained, "停止阶段异常后没有继续收尾后处理"


def test_wait_hooks_ignores_unstarted_thread():
    thread = threading.Thread(target=lambda: None)
    record.register_hook_thread(thread)
    try:
        assert record.wait_hooks(timeout=0.05) == []
    finally:
        record.unregister_hook_thread(thread)


def test_one_recovered_product_failure_does_not_skip_others(tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    seen = []

    def process(room, remark, path):
        seen.append(path)
        if path == "a.flv":
            raise RuntimeError("recover boom")

    monkeypatch.setattr(daemon, "_process_recovered", process)
    monkeypatch.setattr(dm, "log", lambda m, level="INFO": None)
    daemon._dispatch_recovered(
        [("10001", "主播", "a.flv"), ("8888", "主播", "b.flv")],
        {(10001, "主播"), (8888, "主播")})
    assert seen == ["a.flv", "b.flv"]


def test_single_file_oserror_does_not_pause_other_rooms(tmp_path, monkeypatch):
    """文件名过长/权限/FD 耗尽这类单文件 OSError 只收本房间，不能当整盘满。"""
    import errno

    from bilirec import native_room as nr
    from bilirec.native_room import NativeRoom

    class _Stdout:
        def read(self, _n):
            return b"x" * 64

    class _Enc:
        dead = threading.Event()
        stdout = _Stdout()

        def stderr_text(self):
            return ""

    room_a = NativeRoom(10001, str(tmp_path / "a.flv"), url="http://test/live.flv")
    room_a._started = time.monotonic()
    room_a._part = str(tmp_path / "a.flv.part")
    room_a.enc = _Enc()
    real_open = open

    def broken_open(path, mode="r", *a, **kw):
        if "wb" in mode:
            raise OSError(errno.ENAMETOOLONG, "File name too long")
        return real_open(path, mode, *a, **kw)

    monkeypatch.setattr(nr, "open", broken_open, raising=False)
    room_a._pump()
    assert room_a.disk_full() is False, "单文件 OSError 被误报成整盘满"
    assert room_a._fatal, "这一场本身仍应失败"

    daemon = _daemon(tmp_path)
    bad = _Worker(10001, "甲", 19170)
    bad.pipeline = room_a
    good = _Worker(8888, "乙", 19172)
    daemon.slots = [dm._Slot(bad), dm._Slot(good)]
    monkeypatch.setattr(dm, "log", lambda m, level="INFO": None)
    daemon._check_disk(now=time.monotonic())
    assert daemon._disk_low is False
    assert good.finished is None and not good.blocked


def test_bad_post_config_does_not_block_room_worker(tmp_path, monkeypatch):
    from bilirec.post import workflow

    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=True)
    cfg.room_list = []
    daemon = dm.Daemon(cfg)

    def boom(*a, **k):
        raise FileNotFoundError("post.toml 不存在")

    monkeypatch.setattr(workflow, "load_config", boom)
    monkeypatch.setattr(dm, "log", lambda m, level="INFO": None)
    worker = daemon._spawn(10001, "甲", 19170)
    assert worker.room == 10001
    assert worker.pipeline.on_sealed is None, "后处理配置坏了应只关掉本房间后处理，不能拖垮录制"


def test_meta_update_lock_is_per_video(tmp_path, monkeypatch):
    """A 视频等跨进程 meta 锁时，B 视频的 meta 更新不能被进程级锁堵住。"""
    from contextlib import contextmanager

    from bilirec.post import meta as post_meta

    started = threading.Event()
    release = threading.Event()
    video_a = tmp_path / "a.flv"
    video_b = tmp_path / "b.flv"

    @contextmanager
    def fake_cross_lock(video, timeout=5.0):
        if video == video_a:
            started.set()
            release.wait(2.0)
        yield

    monkeypatch.setattr(post_meta, "_cross_process_update_lock", fake_cross_lock)
    worker = threading.Thread(
        target=lambda: post_meta.update_meta(video_a, stage="pending"))
    worker.start()
    try:
        assert started.wait(1.0)
        began = time.monotonic()
        post_meta.update_meta(video_b, stage="pending")
        assert time.monotonic() - began < 0.5, "B 视频被 A 视频的 meta 锁堵住了"
        assert post_meta.load_meta(video_b)["stage"] == "pending"
    finally:
        release.set()
        worker.join(2.0)


def test_hook_releases_remark_lock_when_video_lock_unopenable(tmp_path,
                                                               monkeypatch):
    from bilirec.post import meta as post_meta
    from bilirec.post import workflow

    monkeypatch.setattr(post_meta, "CACHE_DIR", tmp_path / "cache")
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=True)
    cfg.room_list = []
    daemon = dm.Daemon(cfg)
    video = tmp_path / "测试主播_10001_2026-12-16T10_00_00.flv"
    video.write_bytes(b"FLV")
    Path(str(video) + ".meta.lock").mkdir()
    monkeypatch.setattr(workflow, "load_config", lambda *a, **k: {})
    monkeypatch.setattr(dm, "log", lambda m, level="INFO": None)

    daemon._post_runner(10001, "测试主播")({
        "file": str(video), "room": "10001",
        "started": "2026-12-16T10:00:00", "duration": "1",
    })

    lock = post_meta.try_remark_lock("测试主播")
    try:
        assert lock is not None, "video 锁打不开时 remark 锁泄漏，会永久挡住这个主播"
    finally:
        if lock is not None:
            post_meta.release_remark_lock(lock)


def test_hook_releases_remark_lock_when_video_lock_raises(tmp_path, monkeypatch):
    from bilirec.post import meta as post_meta
    from bilirec.post import workflow

    monkeypatch.setattr(post_meta, "CACHE_DIR", tmp_path / "cache")
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=True)
    cfg.room_list = []
    daemon = dm.Daemon(cfg)
    video = tmp_path / "测试主播_10001_2026-12-16T10_00_00.flv"
    video.write_bytes(b"FLV")
    monkeypatch.setattr(workflow, "load_config", lambda *a, **k: {})
    monkeypatch.setattr(dm, "log", lambda m, level="INFO": None)
    monkeypatch.setattr(post_meta, "try_lock",
                        lambda path: (_ for _ in ()).throw(OSError("lock boom")))

    try:
        daemon._post_runner(10001, "测试主播")({
            "file": str(video), "room": "10001",
            "started": "2026-12-16T10:00:00", "duration": "1",
        })
    except OSError:
        pass
    lock = post_meta.try_remark_lock("测试主播")
    try:
        assert lock is not None, "try_lock 抛异常时 remark 锁也要释放"
    finally:
        if lock is not None:
            post_meta.release_remark_lock(lock)


def test_daemon_scanner_only_scans_configured_rooms(tmp_path, monkeypatch):
    from bilirec.post import scanner

    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=True)
    cfg.room_list = [config_mod.Room(1234, "甲")]
    post_scanner = dm.PostScanner(cfg)
    seen = {}

    def fake_run_scan(record_dir, config, log, **kwargs):
        seen.update(kwargs)
        post_scanner.stop()
        return {"done": [], "failed": []}

    monkeypatch.setattr(scanner, "run_scan", fake_run_scan)
    monkeypatch.setattr(
        "bilirec.post.workflow.load_config",
        lambda *a, **k: {"scan_enabled": True, "scan_interval_seconds": 30},
    )
    monkeypatch.setattr(dm, "log", lambda m, level="INFO": None)

    post_scanner._scan_loop()

    assert seen.get("allowed_pairs") == {("1234", "甲")}
