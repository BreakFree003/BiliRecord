"""常驻调度的重启记账：worker 死了要按退避重拉，卡住了要停掉重来。

这些状态原来散在六条按下标对齐的平行 list 里，没有任何用例；现在收进 _Slot，
下面两条用例守住「重拉一次就把退避翻倍」和「帧数不动超过 120 秒就停」。
"""

import os
import threading
import time

import pytest

from bilirec import config as config_mod
from bilirec import daemon


class FakePipeline:
    def __init__(self, recording=True, tick_age=None, frames=0, disk_full=False):
        self._health = {"recording": recording, "tick_age": tick_age, "frames": frames}
        self._disk_full = disk_full
        self.stopped = False
        self.finished = []
        self.blocked = False
        self.unblocked = 0

    def health(self):
        return dict(self._health)

    def disk_full(self):
        return self._disk_full

    def clear_disk_full(self):
        self._disk_full = False

    def finish_session(self, reason="ended"):
        self.finished.append(reason)

    def block_sessions(self):
        self.blocked = True

    def unblock_sessions(self):
        self.blocked = False
        self.unblocked += 1

    def stop(self):
        self.stopped = True


class FakeWorker:
    def __init__(self, room=10001, remark="主播", port=19170):
        self.room = room
        self.remark = remark
        self.port = port
        self.alive = True
        self.started = False
        self.pipeline = FakePipeline()

    def is_alive(self):
        return self.alive

    def start(self):
        self.started = True

    def stop(self):
        self.alive = False

    def join(self, timeout=None):
        return None


def make_daemon(worker):
    d = daemon.Daemon.__new__(daemon.Daemon)
    d._stopped = threading.Event()
    d._wake = threading.Event()
    d._disk_low = False
    d._disk_low_warned = False
    d._last_disk_check = 0.0
    d.duration = 0
    d.slots = [daemon._Slot(worker)]
    return d


def test_dead_worker_is_respawned_with_doubling_backoff(monkeypatch):
    worker = FakeWorker()
    worker.alive = False
    d = make_daemon(worker)
    spawned = []

    def spawn(room, remark, port):
        new = FakeWorker(room, remark, port)
        spawned.append(new)
        return new

    monkeypatch.setattr(d, "_spawn", spawn)
    now = time.monotonic()

    d._restart_dead(now)
    assert len(spawned) == 1 and d.slots[0].worker is spawned[0]
    assert spawned[0].started, "新 worker 没被拉起来"
    first_wait = d.slots[0].retry_at - now
    assert 4.0 <= first_wait <= 6.0, f"首次重拉应该在 5 秒附近，实际 {first_wait:.1f}"

    spawned[0].alive = False
    d._restart_dead(d.slots[0].retry_at + 0.01)
    assert len(spawned) == 2
    second_wait = d.slots[0].retry_at - (now + first_wait + 0.01)
    assert second_wait > 7.5, f"第二次重拉没有退避翻倍：{second_wait:.1f}"


def test_restart_is_skipped_while_backoff_has_not_elapsed(monkeypatch):
    worker = FakeWorker()
    worker.alive = False
    d = make_daemon(worker)
    d.slots[0].retry_at = time.monotonic() + 10
    monkeypatch.setattr(d, "_spawn", lambda *a: (_ for _ in ()).throw(AssertionError("不该重拉")))
    d._restart_dead(time.monotonic())


def test_disk_low_blocks_respawn(monkeypatch):
    """磁盘低水位/写盘失败后不能再拉新场次。

    _check_disk 只对当时那个 worker 实例 block_sessions；worker 退出后新实例的
    _blocked 是空的，_restart_dead 不拦就会在满盘上每 60 秒开一场。阻断状态必须
    放在 Daemon 级：只把 retry_at 排到下一次磁盘检查，并且只 WARN 一次。
    """
    worker = FakeWorker()
    worker.alive = False
    d = make_daemon(worker)
    spawned = []

    def spawn(room, remark, port):
        new = FakeWorker(room, remark, port)
        spawned.append(new)
        return new

    monkeypatch.setattr(d, "_spawn", spawn)
    logs = []
    monkeypatch.setattr(daemon, "log",
                        lambda msg, level="INFO": logs.append((msg, level)))
    def warns():
        return [msg for msg, level in logs if level == "WARN"]

    d._disk_low = True
    now = time.monotonic()
    d._restart_dead(now)
    assert spawned == [], "磁盘低水位还重拉了新场次"
    wait = d.slots[0].retry_at - now
    assert 55.0 <= wait <= 65.0, f"retry_at 没排到下一次磁盘检查（{wait:.1f}s）"
    assert len(warns()) == 1, f"应该只 WARN 一次，实际 {len(warns())} 次"

    later = d.slots[0].retry_at + 0.01
    d._restart_dead(later)
    assert spawned == [], "低水位复查前又重拉了"
    assert len(warns()) == 1, "同一个低水位窗口内不应每轮刷屏"
    recheck = d.slots[0].retry_at
    assert 55.0 <= recheck - later <= 65.0, "复查后没把下一次检查继续往后排"

    # 恢复由 _check_disk 的 else 分支落地（下一条用例覆盖那条分支）
    d._disk_low = False
    d._restart_dead(recheck + 0.01)
    assert len(spawned) == 1, "磁盘恢复后应正常重拉"
    assert spawned[0].started


def test_disk_recovery_resets_the_respawn_guard(monkeypatch, tmp_path):
    """_check_disk 恢复分支要清掉 Daemon 级阻断，下一轮才谈得上重拉。"""
    from types import SimpleNamespace

    worker = FakeWorker()
    worker.alive = False
    d = make_daemon(worker)
    d.cfg = SimpleNamespace(record_dir=str(tmp_path), disk_min_gb=1.0)
    d._disk_low = True
    d._disk_low_warned = True
    d._last_disk_check = 0.0
    monkeypatch.setattr(daemon.shutil, "disk_usage",
                        lambda path: SimpleNamespace(total=10 ** 12, used=0,
                                                     free=10 ** 12))
    spawned = []
    monkeypatch.setattr(d, "_spawn",
                        lambda room, remark, port: (spawned.append(room)
                                                    or FakeWorker(room, remark, port)))

    now = time.monotonic()
    d._check_disk(now)
    assert d._disk_low is False
    assert d._disk_low_warned is False, "磁盘恢复后下一轮要能重新告警"
    assert worker.pipeline.unblocked == 1, "恢复后没给现有 worker 解除阻断"

    d._restart_dead(now)
    assert len(spawned) == 1, "磁盘恢复后下一轮应正常重拉"


def test_write_failure_is_latched_until_a_write_probe_succeeds(tmp_path, monkeypatch):
    """非空间写盘失败不能在下一轮被当成恢复：锁存到录播目录写探针成功为止。

    写盘失败 worker 退出后，_check_disk 若因 300 秒间隔跳过，_restart_dead 只看
    _disk_low=False 就会立刻重拉；60 秒后 free 仍高又会被判成恢复。这里把
    「剩余空间很高 + 旧 pipeline 报过 disk_full」放在一起，确认先锁存、探针
    失败不解除、探针成功才放行重拉。
    """
    from types import SimpleNamespace

    record_dir = tmp_path / "rec"
    record_dir.mkdir()
    worker = FakeWorker()
    worker.alive = False
    worker.pipeline = FakePipeline(disk_full=True)
    d = make_daemon(worker)
    d.cfg = SimpleNamespace(record_dir=str(record_dir), disk_min_gb=1.0)
    now = time.monotonic()
    d._last_disk_check = now
    monkeypatch.setattr(daemon.shutil, "disk_usage",
                        lambda path: SimpleNamespace(total=10 ** 12, used=0,
                                                     free=10 ** 12))
    logs = []
    monkeypatch.setattr(daemon, "log",
                        lambda msg, level="INFO": logs.append((msg, level)))
    spawned = []

    def spawn(room, remark, port):
        new = FakeWorker(room, remark, port)
        spawned.append(new)
        return new

    monkeypatch.setattr(d, "_spawn", spawn)

    d._check_disk(now)
    d._restart_dead(now)
    assert spawned == [], "写盘失败持续时又重拉了 worker"
    assert d._disk_low is True, "写盘失败没有在 daemon 级锁存"
    assert worker.pipeline.disk_full() is False, "一次性信号应被消费"
    assert worker.pipeline.blocked is True, "失败场次没有 block_sessions"

    record_dir.chmod(0o555)
    try:
        later = now + daemon.DISK_LOW_RETRY_SECONDS + 1
        d._check_disk(later)
        d._restart_dead(later)
        assert d._disk_low is True, "写探针失败却被判成恢复"
        assert spawned == [], "写探针失败后仍重拉了 worker"
    finally:
        record_dir.chmod(0o755)

    recovered_at = later + daemon.DISK_LOW_RETRY_SECONDS + 1
    d._check_disk(recovered_at)
    assert d._disk_low is False, "写探针成功后没有解除锁存"
    assert worker.pipeline.unblocked >= 1
    d._restart_dead(recovered_at)
    assert len(spawned) == 1 and spawned[0].started
    assert any("恢复录制" in msg for msg, _ in logs)
    assert list(record_dir.iterdir()) == [], "写探针文件没有清掉"


def test_restart_dead_latches_a_write_failure_missed_by_disk_check(
    tmp_path, monkeypatch
):
    """写失败发生在上一轮 _check_disk 之后：重拉前也要看到旧 pipeline 的信号。"""
    from types import SimpleNamespace

    worker = FakeWorker()
    worker.alive = False
    worker.pipeline = FakePipeline(disk_full=True)
    d = make_daemon(worker)
    d.cfg = SimpleNamespace(record_dir=str(tmp_path), disk_min_gb=1.0)
    d._last_disk_check = time.monotonic()
    spawned = []
    monkeypatch.setattr(d, "_spawn",
                        lambda room, remark, port: (spawned.append(room)
                                                    or FakeWorker(room, remark, port)))
    logs = []
    monkeypatch.setattr(daemon, "log",
                        lambda msg, level="INFO": logs.append((msg, level)))

    d._restart_dead(time.monotonic())
    assert spawned == [], "重拉前没看到旧 pipeline 的写盘失败信号"
    assert d._disk_low is True
    assert worker.pipeline.disk_full() is False
    assert any("写盘失败" in msg for msg, _ in logs)


def test_duplicate_room_ids_rejected_before_spawning(tmp_path, monkeypatch):
    """同一 room_id 配两次会算出同一个 .part；直接构造 Daemon 也不能放行。"""
    spawned = []
    monkeypatch.setattr("bilirec.native_room.NativeRoom",
                        lambda *a, **k: spawned.append(a))
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = [config_mod.Room(10001, "甲"), config_mod.Room(10001, "乙")]
    with pytest.raises(config_mod.ConfigError):
        daemon.Daemon(cfg)
    assert spawned == [], "重复房间在拒绝前已经 spawn 了"


def test_stuck_pipeline_is_stopped_after_two_minutes_without_new_frames(monkeypatch):
    worker = FakeWorker()
    d = make_daemon(worker)
    slot = d.slots[0]
    slot.last_frames = 0
    slot.last_frames_at = time.monotonic() - 121
    d._check_workers(time.monotonic())
    assert not worker.alive, "帧数两分钟没动，这一路没被停"


def test_progressing_pipeline_is_left_alone():
    worker = FakeWorker()
    d = make_daemon(worker)
    d._check_workers(time.monotonic())
    assert worker.alive
    assert d.slots[0].last_frames_at > 0


def test_spawn_carries_preview_and_cancel_event(monkeypatch, tmp_path):
    """预览开关和取消事件都要传到 NativeRoom 构造参数里。"""
    from bilirec import config
    from bilirec import daemon as dm

    seen = {}

    class FakeRoom:
        def __init__(self, room, out, duration, **kwargs):
            seen.update(kwargs)
            seen["out"] = out

    monkeypatch.setattr("bilirec.native_room.NativeRoom", FakeRoom)

    cfg = config.Config(preview=True, preview_host="0.0.0.0")
    cfg.record_dir = str(tmp_path)
    cfg.room_list = [config.Room(10001, "10001")]
    dm.Daemon(cfg)

    assert seen["preview"] is True
    assert seen["preview_host"] == "0.0.0.0"
    assert isinstance(seen.get("cancel"), threading.Event)


def test_post_scanner_thread_runs_and_stops(monkeypatch):
    from types import SimpleNamespace

    from bilirec.post import scanner, workflow

    calls = []
    monkeypatch.setattr(workflow, "load_config",
                        lambda *a, **k: {"scan_interval_seconds": 60,
                                         "scan_enabled": True})
    monkeypatch.setattr(scanner, "run_scan",
                        lambda *a, **k: calls.append(1) or {
                            "done": [], "failed": []})
    cfg = SimpleNamespace(record_dir="/tmp/rec", post_config="", notify=False)
    thread = daemon.PostScanner(cfg)
    thread.start()
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    thread.stop()
    thread.join(timeout=2)
    assert calls, "扫描线程启动后应立即扫一轮"
    assert not thread.is_alive()


def test_instance_lock_allows_only_one_holder(tmp_path):
    fd = daemon.acquire_instance_lock(str(tmp_path))
    assert fd is not None
    try:
        assert daemon.acquire_instance_lock(str(tmp_path)) is None
    finally:
        os.close(fd)
    fd2 = daemon.acquire_instance_lock(str(tmp_path))
    assert fd2 is not None, "上一个实例退出后锁应该能重新拿到"
    os.close(fd2)
    assert (tmp_path / daemon.INSTANCE_LOCK_NAME).exists()


def test_instance_lock_reports_unwritable_dir_instead_of_existing_instance(tmp_path):
    """录播目录不可写不能被报成「已有实例在跑」。

    acquire_instance_lock 原本把「锁文件建不出来」和「锁被占用」都返回 None，
    调用方只能笼统说已有实例。录播盘掉线/只读时运维去 ps 找进程，永远找不到。
    """
    target = tmp_path / "file-not-dir"
    target.write_text("x")

    with pytest.raises(daemon.InstanceLockError):
        daemon.acquire_instance_lock(str(target))


def test_post_disabled_means_no_scanner_and_no_postprocess(monkeypatch, tmp_path):
    """post_enabled=false 时只录播：不建后处理 callable、不起扫描线程。

    这一条是「先只对比录播文件」的开关判据：关掉后不能再有 ASR/分析/投稿，
    也不能因为恢复产物弹出后处理失败通知。
    """
    from bilirec import config as config_mod

    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = []

    started = []
    monkeypatch.setattr(daemon, "PostScanner",
                        lambda cfg: started.append(cfg))
    d = daemon.Daemon(cfg)
    assert d._post_runner(10001, "主播") is None
    d.start()
    try:
        assert started == [], "后处理关着还是起了扫描线程"
    finally:
        d.stop()


class CancellablePipeline(FakePipeline):
    def __init__(self):
        super().__init__()
        self.cancel_calls = 0

    def request_cancel(self):
        self.cancel_calls += 1


def test_respawn_cancels_previous_session_before_spawning(monkeypatch):
    """复播开新场前先让上一场后处理收手，避免同一主播两场并发投稿。"""
    worker = FakeWorker()
    worker.pipeline = CancellablePipeline()
    worker.alive = False
    d = make_daemon(worker)
    d._disk_low = False
    spawned = []

    def spawn(room, remark, port):
        spawned.append(worker.pipeline.cancel_calls)
        return FakeWorker(room, remark)

    monkeypatch.setattr(d, "_spawn", spawn)
    d._restart_dead(time.monotonic())
    assert spawned == [1], "重拉前必须对旧场次 request_cancel（且只调一次）"



def test_hook_postprocess_skips_when_remark_is_busy(tmp_path, monkeypatch):
    """封口钩子路径也要拿 remark 锁：同主播另一场在处理时跳过，交给扫描器补跑。"""
    from bilirec.post import job, workflow
    from bilirec.post import meta as post_meta

    d = make_daemon(FakeWorker())
    d.cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=True,
                              notify=False)
    video = tmp_path / "x.flv"
    video.write_bytes(b"FLV")
    calls = []
    monkeypatch.setattr(workflow, "load_config", lambda *a, **k: {})
    monkeypatch.setattr(job, "run_job",
                        lambda *a, **k: calls.append(k) or {"done": True})
    post = d._post_runner(10001, "测试主播")

    busy = post_meta.try_remark_lock("测试主播")
    assert busy is not None
    try:
        post({"file": str(video), "room": "10001"})
        assert calls == [], "同主播已有后处理在跑时必须跳过"
    finally:
        post_meta.release_remark_lock(busy)

    post({"file": str(video), "room": "10001"})
    deadline = time.monotonic() + 2.0
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(calls) == 1, "锁释放后应该正常跑"
