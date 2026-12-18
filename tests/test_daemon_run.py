"""Daemon.run() 主循环：起 worker / 扫描线程、退出与离线重拉、duration 到期、钩子收尾。

单步记账（退避、磁盘低水位、卡死判定、stop 幂等）已有 test_daemon.py 与
test_daemon_recovery.py 覆盖；这里从 run() 入口走完整循环，用假房间和可控事件，
不真睡长觉、不访问网络，收尾后检查没有残留线程。
"""

import threading
import time

import pytest

from bilirec import bili, record
from bilirec import config as config_mod
from bilirec import daemon as dm


class BlockingRoom:
    """假 NativeRoom：run() 等到 stop() 才返回，stop/取消/磁盘接口都记账。"""

    def __init__(self, room_id, out, duration, **kwargs):
        self.room_id = room_id
        self.out = out
        self.duration = duration
        self.kwargs = kwargs
        self.run_entered = threading.Event()
        self.stop_event = threading.Event()
        self.stop_calls = 0
        self.cancel_calls = 0
        self.ended_by_offline = False

    def run(self):
        self.run_entered.set()
        self.stop_event.wait(5.0)

    def stop(self):
        self.stop_calls += 1
        self.stop_event.set()

    def request_cancel(self):
        self.cancel_calls += 1

    def health(self):
        return {"recording": False, "tick_age": None, "frames": 0,
                "reconnecting": False}

    def disk_full(self):
        return False

    def finish_session(self, reason="ended"):
        pass

    def block_sessions(self):
        pass

    def unblock_sessions(self):
        pass


def _cfg(tmp_path, post_enabled=False, post_config=""):
    cfg = config_mod.Config(
        record_dir=str(tmp_path / "rec"),
        post_enabled=post_enabled,
        post_config=post_config,
        notify=False,
    )
    cfg.room_list = [config_mod.Room(10001, "测试主播")]
    return cfg


def _start_run(daemon):
    errors = []

    def body():
        try:
            daemon.run()
        except BaseException as exc:  # noqa: BLE001 - 线程里的异常要带回测试线程
            errors.append(exc)

    thread = threading.Thread(target=body, name="test-daemon-run", daemon=True)
    thread.start()
    return thread, errors


def _wait_until(predicate, timeout=2.0, message="等待条件超时"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    pytest.fail(message)


def _assert_threads_gone(*names):
    names = set(names)

    def alive():
        return [t.name for t in threading.enumerate()
                if t.is_alive() and t.name in names]

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not alive():
            return
        time.sleep(0.01)
    pytest.fail(f"Daemon.run 收尾后仍有残留线程：{alive()}")


def test_run_stops_workers_and_scanner_when_duration_expires(
    tmp_path, monkeypatch
):
    """--duration 到期要自己收尾：停 worker、停扫描线程、等钩子，不留下线程。"""
    from bilirec.post import scanner as post_scanner
    from bilirec.post import workflow

    cfg = _cfg(tmp_path, post_enabled=True)
    monkeypatch.setattr(record, "_hooks", [])
    logs = []
    monkeypatch.setattr(dm, "log", lambda msg, level="INFO": logs.append((msg, level)))
    scanned = []
    monkeypatch.setattr(
        workflow,
        "load_config",
        lambda *a, **k: {"scan_enabled": True, "scan_interval_seconds": 60},
    )
    monkeypatch.setattr(
        post_scanner,
        "run_scan",
        lambda *a, **k: scanned.append(a) or {"done": [], "failed": []},
    )

    class Room(BlockingRoom):
        instances = []

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            type(self).instances.append(self)

    monkeypatch.setattr("bilirec.native_room.NativeRoom", Room)

    d = dm.Daemon(cfg, duration=0.05)
    run_thread, errors = _start_run(d)
    try:
        run_thread.join(3.0)
        if run_thread.is_alive():
            pytest.fail("到达 --duration 后 Daemon.run 没有退出")
    finally:
        if run_thread.is_alive():
            d.stop()
            run_thread.join(2.0)
        scanner = getattr(d, "scanner", None)
        if scanner is not None:
            scanner.stop()

    assert errors == [], f"Daemon.run 抛了异常：{errors!r}"
    assert any("到达 --duration" in msg for msg, _ in logs), "没走 duration 到期分支"
    assert len(Room.instances) == 1
    room = Room.instances[0]
    assert room.run_entered.is_set(), "worker 没被启动"
    assert room.stop_calls == 1, f"duration 到期应停 worker 一次，实际 {room.stop_calls}"
    assert room.stop_event.is_set()

    scanner = getattr(d, "scanner", None)
    assert scanner is not None, "post_enabled=true 时 run() 应启动扫描线程"
    _wait_until(lambda: not scanner.is_alive(), message="duration 到期后扫描线程没停")
    assert scanned, "扫描线程没执行过 run_scan"
    assert record.active_hooks() == [], "收尾后钩子表里还有活着的线程"
    _assert_threads_gone("room-10001", "post-scanner", "recover-all")


def test_run_registers_recovery_hook_and_stop_is_idempotent(
    tmp_path, monkeypatch
):
    """signals 路径可能连调两次 stop()：run() 退出后 worker 只停一次、恢复钩子被 drain。"""
    cfg = _cfg(tmp_path, post_enabled=False)
    monkeypatch.setattr(record, "_hooks", [])
    logs = []
    monkeypatch.setattr(dm, "log", lambda msg, level="INFO": logs.append((msg, level)))

    recover_entered = threading.Event()
    release_recover = threading.Event()

    class Room(BlockingRoom):
        instances = []

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            type(self).instances.append(self)

    monkeypatch.setattr("bilirec.native_room.NativeRoom", Room)

    d = dm.Daemon(cfg)

    def recover_all():
        recover_entered.set()
        assert release_recover.wait(3.0)
        return ([], set())

    monkeypatch.setattr(d, "_recover_all", recover_all)
    run_thread, errors = _start_run(d)
    try:
        assert recover_entered.wait(2.0), "启动恢复线程没跑起来"
        # start() 先 thread.start() 再 register_hook_thread：恢复线程可能先跑到
        # recover_entered，登记晚一瞬，这里等它落表。
        _wait_until(
            lambda: any(t.name == "recover-all" for t in record._hooks),
            message="启动恢复线程没登记成钩子，收尾时不会等它",
        )
        assert "recover-all" in record.active_hooks()
        assert Room.instances[0].run_entered.wait(2.0), "worker 没被启动"
        release_recover.set()
        _wait_until(
            lambda: "recover-all" not in record.active_hooks(),
            message="恢复线程结束后钩子仍是活跃状态",
        )

        d.stop()
        d.stop()
        run_thread.join(3.0)
        assert not run_thread.is_alive(), "外部 stop() 没有让主循环退出"
    finally:
        release_recover.set()
        d.stop()
        run_thread.join(2.0)

    assert errors == [], f"Daemon.run 抛了异常：{errors!r}"
    assert Room.instances[0].stop_calls == 1, (
        f"重复 stop 把 worker 停了 {Room.instances[0].stop_calls} 次"
    )
    assert sum("收到停止信号，收尾中" in msg for msg, _ in logs) == 1, (
        "重复 stop 又跑了一遍收尾"
    )
    assert getattr(d, "scanner", None) is None, "post_enabled=false 不应启动扫描线程"
    assert record.active_hooks() == []
    _assert_threads_gone("room-10001", "recover-all", "post-scanner")


def test_run_respawns_dead_worker_and_cancels_previous_session(
    tmp_path, monkeypatch
):
    """worker 非下播退出：主循环立刻重拉，重拉前取消上一场后处理，新 worker 真启动。"""
    cfg = _cfg(tmp_path, post_enabled=False)
    monkeypatch.setattr(record, "_hooks", [])
    logs = []
    monkeypatch.setattr(dm, "log", lambda msg, level="INFO": logs.append((msg, level)))

    class CrashThenBlock(BlockingRoom):
        instances = []

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.index = len(type(self).instances)
            type(self).instances.append(self)

        def run(self):
            self.run_entered.set()
            if self.index == 0:
                return
            self.stop_event.wait(5.0)

    monkeypatch.setattr("bilirec.native_room.NativeRoom", CrashThenBlock)

    d = dm.Daemon(cfg)
    run_thread, errors = _start_run(d)
    try:
        _wait_until(
            lambda: len(CrashThenBlock.instances) >= 2
            and CrashThenBlock.instances[1].run_entered.is_set(),
            message="worker 退出后没有被重拉",
        )
        assert any("worker 已退出，立刻重拉" in msg for msg, _ in logs)
        first = CrashThenBlock.instances[0]
        second = CrashThenBlock.instances[1]
        assert first.cancel_calls == 1, "重拉前必须让上一场的后处理收手"
        assert second.stop_calls == 0 and not second.stop_event.is_set()
        assert d.workers[0].pipeline is second, "slot 没换成新重拉的 worker"
    finally:
        d.stop()
        run_thread.join(3.0)

    assert not run_thread.is_alive(), "停止后主循环没退出"
    assert errors == [], f"Daemon.run 抛了异常：{errors!r}"
    assert second.stop_calls == 1, "收尾时新 worker 没被停"
    assert record.active_hooks() == []
    _assert_threads_gone("room-10001", "recover-all")


def test_run_waits_for_offline_room_to_go_live_before_respawning(
    tmp_path, monkeypatch
):
    """正常下播不算崩溃：离线期间不重拉，复播探测到在播才开下一场。"""
    cfg = _cfg(tmp_path, post_enabled=False)
    monkeypatch.setattr(record, "_hooks", [])
    logs = []
    monkeypatch.setattr(dm, "log", lambda msg, level="INFO": logs.append((msg, level)))
    # 缩短离线重探间隔和缓存窗口，让复播判定在测试里毫秒级完成。缓存不能设为
    # 0：过期缓存按未知处理，要等后台重探回来（探针完成会叫醒主循环）。
    monkeypatch.setattr(dm, "OFFLINE_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(dm, "LIVE_CACHE_SECONDS", 0.2)

    live = {"value": False}
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(
        bili, "live_status", lambda session, room_id, timeout=10: live["value"]
    )
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: True)

    class OfflineThenBlock(BlockingRoom):
        instances = []

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.index = len(type(self).instances)
            type(self).instances.append(self)
            if self.index == 0:
                self.ended_by_offline = True

        def run(self):
            self.run_entered.set()
            if self.index == 0:
                return
            self.stop_event.wait(5.0)

    monkeypatch.setattr("bilirec.native_room.NativeRoom", OfflineThenBlock)

    d = dm.Daemon(cfg)
    # 先让后台探测记下一次「下播」结果，主循环第一次判定就有新鲜缓存可用。
    d._kick_live_probe(10001)
    _wait_until(
        lambda: 10001 not in d._live_pending and 10001 in d._live_cache,
        message="初始直播状态探测没完成",
    )
    assert d._room_live(10001) is False

    run_thread, errors = _start_run(d)
    try:
        _wait_until(
            lambda: any("已下播" in msg for msg, _ in logs),
            message="worker 下播后没进入等复播分支",
        )
        assert len(OfflineThenBlock.instances) == 1, "下播后立刻又开了一场空录音"
        time.sleep(0.2)
        assert len(OfflineThenBlock.instances) == 1, "直播状态仍为 False 就重拉了"

        live["value"] = True
        _wait_until(
            lambda: len(OfflineThenBlock.instances) >= 2
            and OfflineThenBlock.instances[1].run_entered.is_set(),
            message="复播后没有重新开录",
        )
        assert any("复播了，重新开录" in msg for msg, _ in logs)
        first = OfflineThenBlock.instances[0]
        second = OfflineThenBlock.instances[1]
        assert first.ended_by_offline is True
        assert first.cancel_calls == 1, "复播重拉前没取消旧场次后处理"
        assert second.run_entered.is_set()
    finally:
        d.stop()
        run_thread.join(3.0)

    assert not run_thread.is_alive()
    assert errors == [], f"Daemon.run 抛了异常：{errors!r}"
    assert OfflineThenBlock.instances[1].stop_calls == 1
    assert record.active_hooks() == []
    _assert_threads_gone("room-10001", "recover-all", "live-probe-10001")
